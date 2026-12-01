"""
VS Code Orchestrator for physical BLE HID project scaffolding.

Walks an uploaded project directory tree on the Host PC and drives VS Code on
the Target PC using standard keyboard shortcuts and integrated terminal commands:
1. Opens/focuses VS Code integrated terminal.
2. Creates directory structure (`mkdir -p` for bash/zsh or `New-Item` for PowerShell).
3. Opens each target file in VS Code (`code "<path>"`).
4. Streams sanitized file contents via `HumanTypingHIDDriver` (MarkovTyper).
5. Saves (`Ctrl+S`) and closes (`Ctrl+W`) each editor tab before moving on.
"""

from __future__ import annotations

import logging
import posixpath
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from hid_adapter import HumanTypingHIDDriver, JobAbortedError
from text_sanitizer import merge_text_actions, sanitize_code_for_vscode

logger = logging.getLogger(__name__)

IGNORED_DIRS = {
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".pio",
    ".idea",
    ".vscode",
    "dist",
    "build",
}


@dataclass
class ProjectFile:
    abs_path: Path
    rel_path: str  # POSIX-style relative path
    content: str


@dataclass
class OrchestratorConfig:
    target_os: str = "windows"          # "windows" | "linux" | "macos"
    target_shell: str = "powershell"    # "powershell" | "bash"
    startup_delay_sec: float = 3.0
    shortcut_delay_sec: float = 0.45
    editor_open_delay_sec: float = 1.2
    compensate_autoindent: bool = True
    compensate_autoclose: bool = True
    close_tab_after_save: bool = True
    same_pc_mode: bool = False
    local_workspace_dir: Optional[str] = None


@dataclass
class OrchestratorProgress:
    state: str = "idle"                 # idle | countdown | running | paused | completed | aborted | error
    current_file: str = ""
    file_index: int = 0
    total_files: int = 0
    chars_typed: int = 0
    total_chars: int = 0
    keystrokes_sent: int = 0
    message: str = "Ready"
    errors: list[str] = field(default_factory=list)


def is_likely_text_file(path: Path) -> bool:
    """Heuristic check to skip binary assets before attempting HID typing."""
    try:
        sample = path.read_bytes()[:4096]
    except OSError:
        return False
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def collect_project_files(root_dir: Path) -> list[ProjectFile]:
    """Walk `root_dir` deterministically and return all text source files."""
    files: list[ProjectFile] = []
    for path in sorted(root_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root_dir).parts
        if any(part in IGNORED_DIRS for part in rel_parts):
            continue
        if not is_likely_text_file(path):
            logger.info("Skipping non-text file: %s", path)
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        rel_posix = "/".join(rel_parts)
        files.append(ProjectFile(abs_path=path, rel_path=rel_posix, content=content))
    return files


class VSCodeOrchestrator:
    """Coordinates directory/file creation and human-paced typing in VS Code."""

    def __init__(
        self,
        driver: HumanTypingHIDDriver,
        config: Optional[OrchestratorConfig] = None,
        on_progress: Optional[Callable[[OrchestratorProgress], None]] = None,
    ) -> None:
        self.driver = driver
        self.config = config or OrchestratorConfig()
        self.on_progress = on_progress
        self.progress = OrchestratorProgress()

    def _emit(self) -> None:
        if self.on_progress:
            self.on_progress(self.progress)

    def _mod_key(self) -> str:
        return "GUI" if self.config.target_os == "macos" else "CTRL"

    def _sleep(self, seconds: float) -> None:
        self.driver._interruptible_sleep(seconds)

    def _focus_terminal(self) -> None:
        """Open/focus VS Code integrated terminal via Command Palette."""
        mod = self._mod_key()
        self.driver.bridge.send_chord(f"{mod}+SHIFT+P")
        self._sleep(self.config.shortcut_delay_sec)
        self.driver.type_text("Terminal: Focus Terminal")
        self._sleep(0.25)
        self.driver.bridge.send_key("ENTER")
        self._sleep(0.8)

    def _run_terminal_command(self, cmd: str) -> None:
        self.driver.type_text(cmd)
        self._sleep(0.15)
        self.driver.bridge.send_key("ENTER")
        self._sleep(0.5)

    def _scaffold_directories(self, files: list[ProjectFile]) -> None:
        dirs = sorted(
            {
                posixpath.dirname(f.rel_path)
                for f in files
                if posixpath.dirname(f.rel_path)
            }
        )
        if not dirs:
            return

        self.progress.message = f"Creating {len(dirs)} directories in VS Code terminal..."
        self._emit()

        if self.config.target_shell == "powershell":
            quoted = ", ".join(f'"{d}"' for d in dirs)
            cmd = f"New-Item -ItemType Directory -Force -Path {quoted} | Out-Null"
        else:
            quoted = " ".join(f'"{d}"' for d in dirs)
            cmd = f"mkdir -p {quoted}"

        self._run_terminal_command(cmd)

    def _open_file_in_vscode(self, rel_path: str) -> None:
        # Ensure empty file exists or open directly via `code` CLI
        self._run_terminal_command(f'code "{rel_path}"')
        self._sleep(self.config.editor_open_delay_sec)

    def _save_and_close_editor(self) -> None:
        mod = self._mod_key()
        self.driver.bridge.send_key("ESC")
        self._sleep(0.15)
        self.driver.bridge.send_chord(f"{mod}+S")
        self._sleep(self.config.shortcut_delay_sec)
        if self.config.close_tab_after_save:
            self.driver.bridge.send_chord(f"{mod}+W")
            self._sleep(self.config.shortcut_delay_sec)

    def _launch_local_vscode_if_configured(self) -> None:
        """In Same-PC Mode, optionally launch & focus VS Code on a local workspace."""
        if not self.config.same_pc_mode or not self.config.local_workspace_dir:
            return
        ws_path = Path(self.config.local_workspace_dir).expanduser().resolve()
        ws_path.mkdir(parents=True, exist_ok=True)
        code_bin = shutil.which("code") or shutil.which("code.cmd") or "code"
        try:
            subprocess.Popen([code_bin, str(ws_path)], shell=(self.config.target_os == "windows"))
            self.progress.message = f"Launched local VS Code at {ws_path}; waiting for focus..."
            self._emit()
        except OSError as exc:
            logger.warning("Failed to launch local VS Code automatically: %s", exc)

    def run(self, project_root: Path) -> OrchestratorProgress:
        files = collect_project_files(project_root)
        if not files:
            self.progress.state = "error"
            self.progress.message = "No text files found in uploaded project."
            self._emit()
            return self.progress

        total_chars = sum(len(f.content) for f in files)
        focus_hint = (
            "Same-PC Mode: switch to VS Code now..."
            if self.config.same_pc_mode
            else "focus VS Code on Target PC..."
        )
        self.progress = OrchestratorProgress(
            state="countdown",
            total_files=len(files),
            total_chars=total_chars,
            message=f"Starting in {self.config.startup_delay_sec:.1f}s — {focus_hint}",
        )
        self._emit()

        try:
            self._launch_local_vscode_if_configured()
            self._sleep(self.config.startup_delay_sec)

            self.progress.state = "running"
            self.progress.message = "Focusing VS Code integrated terminal..."
            self._emit()

            self._focus_terminal()
            self._scaffold_directories(files)

            for idx, proj_file in enumerate(files, start=1):
                self.progress.file_index = idx
                self.progress.current_file = proj_file.rel_path
                self.progress.message = f"Opening {proj_file.rel_path} ({idx}/{len(files)})"
                self._emit()

                if idx > 1:
                    self._focus_terminal()

                self._open_file_in_vscode(proj_file.rel_path)

                actions = merge_text_actions(
                    sanitize_code_for_vscode(
                        proj_file.content,
                        compensate_autoindent=self.config.compensate_autoindent,
                        compensate_autoclose=self.config.compensate_autoclose,
                    )
                )

                self.progress.message = f"Typing {proj_file.rel_path}..."
                self._emit()

                for act in actions:
                    self.driver._wait_if_paused_or_aborted()
                    if act.kind == "text":
                        sent = self.driver.type_text(act.value)
                        self.progress.keystrokes_sent += sent
                    elif act.kind == "key":
                        self.driver.bridge.send_key(act.value)
                        self.progress.keystrokes_sent += 1
                    elif act.kind == "chord":
                        self.driver.bridge.send_chord(act.value)
                        self.progress.keystrokes_sent += 1
                    self._emit()

                self.progress.chars_typed += len(proj_file.content)
                self._save_and_close_editor()

            self.progress.state = "completed"
            self.progress.current_file = ""
            self.progress.message = f"Completed {len(files)} files ({self.progress.keystrokes_sent} keystrokes)."
            self._emit()

        except JobAbortedError:
            self.driver.bridge.release_all()
            self.progress.state = "aborted"
            self.progress.message = "Typing job aborted by user."
            self._emit()
        except Exception as exc:
            self.driver.bridge.release_all()
            self.progress.state = "error"
            self.progress.message = str(exc)
            self.progress.errors.append(str(exc))
            self._emit()

        return self.progress
