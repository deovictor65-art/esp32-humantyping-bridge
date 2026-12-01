"""
Hardware HID Adapter bridging Lax3n/HumanTyping to the ESP32-BLE-HID Serial Bridge.

Translates HumanTyping MarkovTyper keystroke events (and VS Code shortcut chords)
into deterministic newline-delimited frames over USB UART (115200 baud), waiting
for an explicit `OK` ACK from the ESP32 after every HID report.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import serial
import serial.tools.list_ports

# Allow importing vendored ../HumanTyping if not pip-installed globally
_REPO_ROOT = Path(__file__).resolve().parent.parent
_VENDORED_HT = _REPO_ROOT / "HumanTyping"
if _VENDORED_HT.exists() and str(_VENDORED_HT) not in sys.path:
    sys.path.insert(0, str(_VENDORED_HT))

from humantyping.integration import _extract_char  # type: ignore
from humantyping.typer import MarkovTyper  # type: ignore

logger = logging.getLogger(__name__)


class SerialHIDError(RuntimeError):
    """Raised when the ESP32 serial link or BLE HID relay reports an error."""


class BLENotConnectedError(SerialHIDError):
    """Raised when the ESP32 reports that no BLE host is currently paired/connected."""


class JobAbortedError(InterruptedError):
    """Raised when an active typing job is aborted by the user."""


def list_serial_ports() -> list[dict[str, str]]:
    """Return available serial ports on the Host PC."""
    ports = []
    for port in serial.tools.list_ports.comports():
        ports.append(
            {
                "device": port.device,
                "description": port.description or "",
                "hwid": port.hwid or "",
            }
        )
    return ports


class ESP32HIDBridge:
    """Synchronous, thread-safe USB-Serial driver for the ESP32 BLE HID firmware."""

    def __init__(
        self,
        port: Optional[str] = None,
        baudrate: int = 115200,
        timeout: float = 2.0,
        dry_run: bool = False,
    ) -> None:
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.dry_run = dry_run
        self._serial: Optional[serial.Serial] = None
        self._lock = threading.Lock()

    @property
    def is_serial_open(self) -> bool:
        return self.dry_run or (self._serial is not None and self._serial.is_open)

    def connect(self, port: Optional[str] = None) -> None:
        if port:
            self.port = port
        if self.dry_run:
            return
        if not self.port:
            raise SerialHIDError("No serial port specified.")

        with self._lock:
            self._close_unlocked()
            try:
                ser = serial.Serial(
                    port=self.port,
                    baudrate=self.baudrate,
                    timeout=self.timeout,
                    write_timeout=self.timeout,
                )
                # Give NodeMCU-32S auto-reset a brief moment if DTR toggled
                time.sleep(0.35)
                ser.reset_input_buffer()
                ser.reset_output_buffer()
                self._serial = ser
            except serial.SerialException as exc:
                raise SerialHIDError(f"Failed to open serial port {self.port}: {exc}") from exc

        if not self.ping():
            raise SerialHIDError(f"ESP32 on {self.port} did not respond to PING.")

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def _close_unlocked(self) -> None:
        if self._serial is not None:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None

    def _send_frame(self, frame: str) -> str:
        if self.dry_run:
            return "OK"

        with self._lock:
            if self._serial is None or not self._serial.is_open:
                raise SerialHIDError("Serial port is not open.")

            payload = (frame.rstrip("\r\n") + "\n").encode("ascii")
            try:
                self._serial.write(payload)
                self._serial.flush()
                raw = self._serial.readline()
            except serial.SerialException as exc:
                raise SerialHIDError(f"Serial I/O error: {exc}") from exc

            if not raw:
                raise SerialHIDError(f"Timeout waiting for ESP32 ACK after '{frame}'.")

            reply = raw.decode("ascii", errors="replace").strip()
            return reply

    def ping(self) -> bool:
        if self.dry_run:
            return True
        try:
            return self._send_frame("PING") == "PONG"
        except SerialHIDError:
            return False

    def is_ble_connected(self) -> bool:
        if self.dry_run:
            return True
        reply = self._send_frame("STATUS")
        return reply == "STATUS:CONNECTED"

    def _expect_ok(self, frame: str) -> None:
        reply = self._send_frame(frame)
        if reply == "OK":
            return
        if reply == "ERR:NOT_CONNECTED":
            raise BLENotConnectedError("Target PC is not connected over Bluetooth.")
        raise SerialHIDError(f"ESP32 rejected '{frame}': {reply}")

    def send_char(self, ch: str) -> None:
        if len(ch) != 1:
            raise ValueError(f"send_char expects a single character, got {ch!r}")
        if ch == "\n":
            self.send_key("ENTER")
            return
        if ch == "\t":
            self.send_key("TAB")
            return
        code = ord(ch)
        if code < 0x20 or code > 0x7E:
            raise ValueError(f"Unsupported non-ASCII character: {ch!r} (0x{code:02X})")
        self._expect_ok(f"CHAR:{code:02X}")

    def send_key(self, key_name: str) -> None:
        self._expect_ok(f"KEY:{key_name.upper()}")

    def send_chord(self, chord: str) -> None:
        self._expect_ok(f"CHORD:{chord.upper()}")

    def release_all(self) -> None:
        try:
            self._expect_ok("RELEASE")
        except SerialHIDError:
            pass


class HumanTypingHIDElement:
    """
    Playwright-compatible `.press()` adapter for `humantyping.HumanTyper.type_sync`.
    """

    def __init__(self, bridge: ESP32HIDBridge) -> None:
        self.bridge = bridge

    def press(self, key: str) -> None:
        if key == "Backspace":
            self.bridge.send_key("BACKSPACE")
        elif key == "Enter":
            self.bridge.send_key("ENTER")
        elif key == "Tab":
            self.bridge.send_key("TAB")
        elif len(key) == 1:
            self.bridge.send_char(key)
        else:
            self.bridge.send_key(key)


class HumanTypingHIDDriver:
    """
    Streams text through Lax3n/HumanTyping's MarkovTyper into ESP32HIDBridge
    with live WPM adjustment, pause/resume, abort, and telemetry callbacks.
    """

    def __init__(
        self,
        bridge: ESP32HIDBridge,
        *,
        wpm: float = 65.0,
        layout: str = "qwerty",
        pause_event: Optional[threading.Event] = None,
        abort_event: Optional[threading.Event] = None,
        on_keystroke: Optional[Callable[[str, int], None]] = None,
    ) -> None:
        self.bridge = bridge
        self.wpm = max(10.0, float(wpm))
        self.layout = layout
        self.pause_event = pause_event or threading.Event()
        self.abort_event = abort_event or threading.Event()
        self.on_keystroke = on_keystroke

    def set_wpm(self, wpm: float) -> None:
        self.wpm = max(10.0, float(wpm))

    def _wait_if_paused_or_aborted(self) -> None:
        while self.pause_event.is_set():
            if self.abort_event.is_set():
                raise JobAbortedError("Job aborted while paused.")
            time.sleep(0.05)
        if self.abort_event.is_set():
            raise JobAbortedError("Job aborted.")

    def _interruptible_sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            self._wait_if_paused_or_aborted()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05, remaining))

    def type_text(self, text: str) -> int:
        """
        Type `text` using HumanTyping MarkovTyper cadence & realistic typo/correction
        behavior. Returns total HID keystrokes dispatched.
        """
        if not text:
            return 0

        base_wpm = self.wpm
        typer = MarkovTyper(text, target_wpm=base_wpm, layout=self.layout)
        _, history = typer.run()

        last_time = 0.0
        sent_count = 0

        for t, action, _ in history:
            self._wait_if_paused_or_aborted()

            raw_delay = max(0.0, t - last_time)
            last_time = t

            # Scale delay dynamically if WPM slider changed mid-run
            scale = base_wpm / max(10.0, self.wpm)
            self._interruptible_sleep(raw_delay * scale)

            if "INIT" in action:
                continue
            elif "BACKSPACE" in action:
                self.bridge.send_key("BACKSPACE")
                sent_count += 1
                if self.on_keystroke:
                    self.on_keystroke("BACKSPACE", sent_count)
            elif "TYPED_SWAP" in action:
                for ch in _extract_char(action):
                    self.bridge.send_char(ch)
                    sent_count += 1
                    if self.on_keystroke:
                        self.on_keystroke(ch, sent_count)
            elif "TYPED" in action:  # Handles TYPED and TYPED_ERROR
                ch = _extract_char(action)
                self.bridge.send_char(ch)
                sent_count += 1
                if self.on_keystroke:
                    self.on_keystroke(ch, sent_count)

        return sent_count
