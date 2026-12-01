"""
Text sanitizer and VS Code editor compensation utilities.

Prepares source code for physical US-QWERTY BLE HID keystroke injection into
VS Code by:
1. Normalizing line endings and converting tabs to spaces (preventing accidental
   IntelliSense / snippet completion on Tab).
2. Transliterating common Unicode punctuation to US-ASCII equivalents and
   stripping unsupported non-ASCII characters.
3. Compensating for VS Code auto-indent and auto-closing brackets/quotes when
   typing sequentially into a new file.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

UNICODE_REPLACEMENTS: dict[str, str] = {
    "\u2018": "'",   # left single quote
    "\u2019": "'",   # right single quote
    "\u201c": '"',   # left double quote
    "\u201d": '"',   # right double quote
    "\u2013": "-",   # en dash
    "\u2014": "--",  # em dash
    "\u2026": "...", # ellipsis
    "\u00a0": " ",   # non-breaking space
}

AUTO_CLOSE_PAIRS: dict[str, str] = {
    "(": ")",
    "[": "]",
    "{": "}",
    '"': '"',
    "'": "'",
    "`": "`",
}


@dataclass(frozen=True)
class SanitizedAction:
    """Represents a single sanitized typing unit for the HID adapter."""

    kind: str  # "text" | "key" | "chord"
    value: str


def normalize_to_us_ascii(text: str, tab_width: int = 4) -> str:
    """Normalize line endings, expand tabs, and convert text to printable US-ASCII."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    for src, dst in UNICODE_REPLACEMENTS.items():
        normalized = normalized.replace(src, dst)
    if tab_width > 0:
        normalized = normalized.replace("\t", " " * tab_width)

    out_chars: list[str] = []
    for ch in normalized:
        code = ord(ch)
        if ch == "\n" or (0x20 <= code <= 0x7E):
            out_chars.append(ch)
    return "".join(out_chars)


def _leading_spaces(line: str) -> int:
    count = 0
    for ch in line:
        if ch == " ":
            count += 1
        else:
            break
    return count


def sanitize_code_for_vscode(
    text: str,
    *,
    tab_width: int = 4,
    compensate_autoindent: bool = True,
    compensate_autoclose: bool = True,
    dismiss_autocomplete_on_newline: bool = True,
) -> list[SanitizedAction]:
    """
    Convert raw file text into a sequence of SanitizedActions safe for VS Code.

    When typing sequentially into an empty VS Code editor:
    - If `compensate_autoindent` is True, after each Enter we send `Shift+Home`
      + `Backspace` (if the target line has different indentation than VS Code's
      auto-indent, or unconditionally to guarantee exact indentation).
      Sending `Home` twice or `Shift+Home` then `Backspace` clears VS Code's
      auto-inserted leading spaces cleanly when the line is otherwise empty.
    - If `compensate_autoclose` is True, whenever an opening bracket/quote is
      typed that VS Code auto-closes (such as `'''` or `(`), we track the
      auto-closed stack or delete the auto-inserted closing character immediately
      so HumanTyping's character stream stays 1:1 with the buffer.
    """
    clean = normalize_to_us_ascii(text, tab_width=tab_width)
    lines = clean.split("\n")
    actions: list[SanitizedAction] = []

    for line_idx, line in enumerate(lines):
        if line_idx > 0:
            if dismiss_autocomplete_on_newline:
                actions.append(SanitizedAction("key", "ESC"))
            actions.append(SanitizedAction("key", "ENTER"))
            if compensate_autoindent:
                # In a freshly created file, the new line has only auto-inserted
                # whitespace to the left of the cursor. Selecting to line start
                # and pressing Backspace removes it deterministically.
                actions.append(SanitizedAction("chord", "SHIFT+HOME"))
                actions.append(SanitizedAction("key", "BACKSPACE"))

        if not line:
            continue

        if not compensate_autoclose:
            actions.append(SanitizedAction("text", line))
            continue

        # Emit text chunks; when an auto-closing char is encountered, emit it
        # and immediately send DELETE to remove the auto-inserted closing pair
        # on the right of the cursor (safe because we type sequentially).
        buf: list[str] = []
        for ch in line:
            buf.append(ch)
            if ch in AUTO_CLOSE_PAIRS:
                actions.append(SanitizedAction("text", "".join(buf)))
                buf.clear()
                actions.append(SanitizedAction("key", "DELETE"))

        if buf:
            actions.append(SanitizedAction("text", "".join(buf)))

    return actions


def merge_text_actions(actions: Iterable[SanitizedAction]) -> list[SanitizedAction]:
    """Coalesce adjacent 'text' actions into single chunks for smoother Markov typing."""
    merged: list[SanitizedAction] = []
    for action in actions:
        if (
            merged
            and action.kind == "text"
            and merged[-1].kind == "text"
        ):
            merged[-1] = SanitizedAction("text", merged[-1].value + action.value)
        else:
            merged.append(action)
    return merged
