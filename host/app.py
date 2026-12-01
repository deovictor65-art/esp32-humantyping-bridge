"""
FastAPI Host Server for ESP32-BLE-HID Physical Keystroke Bridge.

Provides:
- Dark-mode web dashboard (`static/index.html`)
- Serial port discovery & ESP32 BLE connection telemetry
- Project folder / ZIP upload endpoints
- Background typing job orchestration with start, pause/resume, abort, and live WPM control
"""

from __future__ import annotations

import logging
import platform
import shutil
import tempfile
import threading
import uuid
import zipfile
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from hid_adapter import (
    ESP32HIDBridge,
    HumanTypingHIDDriver,
    SerialHIDError,
    list_serial_ports,
)
from vscode_orchestrator import (
    OrchestratorConfig,
    OrchestratorProgress,
    VSCodeOrchestrator,
    collect_project_files,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
UPLOAD_ROOT = Path(tempfile.gettempdir()) / "esp32_humantyping_uploads"
UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="ESP32-BLE-HID HumanTyping Bridge", version="1.0.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class BridgeState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.bridge = ESP32HIDBridge()
        self.driver: Optional[HumanTypingHIDDriver] = None
        self.pause_event = threading.Event()
        self.abort_event = threading.Event()
        self.worker: Optional[threading.Thread] = None
        self.progress = OrchestratorProgress()
        self.wpm: float = 65.0
        self.project_dir: Optional[Path] = None
        self.uploaded_files: list[str] = []


STATE = BridgeState()


class SerialConnectRequest(BaseModel):
    port: Optional[str] = None
    dry_run: bool = False


class StartJobRequest(BaseModel):
    wpm: float = Field(default=65.0, ge=10.0, le=220.0)
    target_os: str = "windows"
    target_shell: str = "powershell"
    startup_delay_sec: float = Field(default=3.0, ge=0.0, le=30.0)
    compensate_autoindent: bool = True
    compensate_autoclose: bool = True
    same_pc_mode: bool = False
    local_workspace_dir: Optional[str] = None


class WPMUpdateRequest(BaseModel):
    wpm: float = Field(ge=10.0, le=220.0)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/ports")
def get_ports() -> dict:
    return {"ports": list_serial_ports()}


@app.post("/api/serial/connect")
def serial_connect(req: SerialConnectRequest) -> dict:
    with STATE.lock:
        if STATE.worker and STATE.worker.is_alive():
            raise HTTPException(status_code=409, detail="Cannot change serial port while a job is running.")
        STATE.bridge.close()
        STATE.bridge = ESP32HIDBridge(port=req.port, dry_run=req.dry_run)
        try:
            STATE.bridge.connect(req.port)
            ble_ok = STATE.bridge.is_ble_connected()
        except SerialHIDError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return {
            "serial_open": STATE.bridge.is_serial_open,
            "ble_connected": ble_ok,
            "port": STATE.bridge.port,
            "dry_run": STATE.bridge.dry_run,
        }


@app.post("/api/serial/disconnect")
def serial_disconnect() -> dict:
    with STATE.lock:
        if STATE.worker and STATE.worker.is_alive():
            raise HTTPException(status_code=409, detail="Abort the active job before disconnecting.")
        STATE.bridge.close()
        STATE.bridge = ESP32HIDBridge()
        return {"serial_open": False, "ble_connected": False}


@app.get("/api/ble-status")
def ble_status() -> dict:
    if not STATE.bridge.is_serial_open:
        return {
            "serial_open": False,
            "ble_connected": False,
            "port": STATE.bridge.port,
            "dry_run": STATE.bridge.dry_run,
        }
    try:
        ble_ok = STATE.bridge.is_ble_connected()
    except SerialHIDError:
        ble_ok = False
    return {
        "serial_open": True,
        "ble_connected": ble_ok,
        "port": STATE.bridge.port,
        "dry_run": STATE.bridge.dry_run,
    }


@app.post("/api/upload")
async def upload_project(
    files: list[UploadFile] = File(...),
    relative_paths: Optional[list[str]] = Form(default=None),
) -> dict:
    """
    Accept either a single `.zip` archive or a multi-file folder upload
    (with optional `relative_paths` matching `files`).
    """
    if STATE.worker and STATE.worker.is_alive():
        raise HTTPException(status_code=409, detail="Cannot upload while a job is running.")

    job_dir = UPLOAD_ROOT / uuid.uuid4().hex
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        if len(files) == 1 and (files[0].filename or "").lower().endswith(".zip"):
            zip_path = job_dir / "upload.zip"
            zip_path.write_bytes(await files[0].read())
            with zipfile.ZipFile(zip_path, "r") as zf:
                for member in zf.infolist():
                    target = (job_dir / member.filename).resolve()
                    if not str(target).startswith(str(job_dir.resolve())):
                        raise HTTPException(status_code=400, detail="Unsafe path inside ZIP archive.")
                zf.extractall(job_dir)
            zip_path.unlink(missing_ok=True)
        else:
            for idx, uf in enumerate(files):
                rel = (
                    relative_paths[idx]
                    if relative_paths and idx < len(relative_paths)
                    else (uf.filename or f"file_{idx}.txt")
                )
                clean_rel = Path(rel.lstrip("/\\"))
                dest = (job_dir / clean_rel).resolve()
                if not str(dest).startswith(str(job_dir.resolve())):
                    raise HTTPException(status_code=400, detail="Unsafe relative path.")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(await uf.read())

        collected = collect_project_files(job_dir)
        if not collected:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise HTTPException(status_code=400, detail="No valid text source files found in upload.")

        if STATE.project_dir and STATE.project_dir.exists():
            shutil.rmtree(STATE.project_dir, ignore_errors=True)

        STATE.project_dir = job_dir
        STATE.uploaded_files = [f.rel_path for f in collected]
        total_chars = sum(len(f.content) for f in collected)

        return {
            "file_count": len(collected),
            "total_chars": total_chars,
            "files": STATE.uploaded_files,
        }
    except HTTPException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"Upload failed: {exc}") from exc


@app.post("/api/job/start")
def start_job(req: StartJobRequest) -> dict:
    with STATE.lock:
        if STATE.worker and STATE.worker.is_alive():
            raise HTTPException(status_code=409, detail="A typing job is already running.")
        if not STATE.project_dir or not STATE.project_dir.exists():
            raise HTTPException(status_code=400, detail="Upload a project folder or ZIP first.")
        if not STATE.bridge.is_serial_open:
            raise HTTPException(status_code=400, detail="Connect to ESP32 serial port (or Dry Run) first.")

        STATE.pause_event.clear()
        STATE.abort_event.clear()
        STATE.wpm = req.wpm

        def on_progress(prog: OrchestratorProgress) -> None:
            STATE.progress = prog

        STATE.driver = HumanTypingHIDDriver(
            STATE.bridge,
            wpm=req.wpm,
            pause_event=STATE.pause_event,
            abort_event=STATE.abort_event,
        )
        config = OrchestratorConfig(
            target_os=req.target_os,
            target_shell=req.target_shell,
            startup_delay_sec=req.startup_delay_sec,
            compensate_autoindent=req.compensate_autoindent,
            compensate_autoclose=req.compensate_autoclose,
            same_pc_mode=req.same_pc_mode,
            local_workspace_dir=(req.local_workspace_dir or "").strip() or None,
        )
        orchestrator = VSCodeOrchestrator(
            STATE.driver,
            config=config,
            on_progress=on_progress,
        )

        project_dir = STATE.project_dir
        STATE.worker = threading.Thread(
            target=orchestrator.run,
            args=(project_dir,),
            daemon=True,
        )
        STATE.worker.start()

    return {"started": True}


@app.post("/api/job/pause")
def toggle_pause() -> dict:
    if not (STATE.worker and STATE.worker.is_alive()):
        raise HTTPException(status_code=400, detail="No active job to pause.")
    if STATE.pause_event.is_set():
        STATE.pause_event.clear()
        STATE.progress.state = "running"
        STATE.progress.message = f"Resumed typing {STATE.progress.current_file}..."
    else:
        STATE.pause_event.set()
        STATE.progress.state = "paused"
        STATE.progress.message = "Paused by user."
    return {"paused": STATE.pause_event.is_set()}


@app.post("/api/job/abort")
def abort_job() -> dict:
    STATE.abort_event.set()
    STATE.pause_event.clear()
    return {"aborting": True}


@app.post("/api/job/wpm")
def update_wpm(req: WPMUpdateRequest) -> dict:
    STATE.wpm = req.wpm
    if STATE.driver is not None:
        STATE.driver.set_wpm(req.wpm)
    return {"wpm": STATE.wpm}


@app.get("/api/status")
def get_status() -> dict:
    ble_ok = False
    if STATE.bridge.is_serial_open:
        if STATE.worker and STATE.worker.is_alive():
            # Avoid serial lock contention during active typing; assume connected if running
            ble_ok = True
        else:
            try:
                ble_ok = STATE.bridge.is_ble_connected()
            except SerialHIDError:
                ble_ok = False

    sys_name = platform.system().lower()
    host_os = "macos" if sys_name == "darwin" else ("linux" if sys_name == "linux" else "windows")

    return {
        "serial_open": STATE.bridge.is_serial_open,
        "ble_connected": ble_ok,
        "port": STATE.bridge.port,
        "dry_run": STATE.bridge.dry_run,
        "host_os": host_os,
        "wpm": STATE.wpm,
        "paused": STATE.pause_event.is_set(),
        "running": bool(STATE.worker and STATE.worker.is_alive()),
        "uploaded_files": STATE.uploaded_files,
        "progress": asdict(STATE.progress),
    }
