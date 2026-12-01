# ESP32-BLE-HID Physical Keystroke Bridge (`HumanTyping` Hardware Adapter)

A two-part hardware/software system that decouples realistic human typing cadence on a **Host PC** from physical HID execution on a **Target PC (Windows/Linux/macOS)** via an **ESP32 NodeMCU-32S** acting strictly as a standard US-QWERTY Bluetooth Low Energy (BLE) HID keyboard.

- **Zero Software Footprint on Target PC:** The Target PC pairs with the ESP32 over native OS Bluetooth as a standard physical keyboard (`HumanTyping-HID`). No scripts, drivers, or automation agents run on the Target PC.
- **Humanized Cadence (`Lax3n/HumanTyping`):** Integrates `HumanTyping` (`MarkovTyper`) on the Host PC for variable word/bigram speed, fatigue modeling, realistic neighbor-key & swap errors, and natural backspace corrections.
- **Deterministic Serial-to-BLE-HID Relay:** Every keystroke/shortcut frame sent over USB UART (`115200` baud) waits for an explicit `OK` ACK from the ESP32 before dispatching the next report, preventing BLE notification buffer overruns.

---

## Repository Structure

```text
esp32-humantyping-bridge/
├── HumanTyping/                # Cloned from https://github.com/Lax3n/HumanTyping.git
├── firmware/
│   ├── platformio.ini          # ESP32 NodeMCU-32S config + NimBLE BLE Keyboard
│   └── src/
│       └── main.cpp            # Deterministic Serial-to-BLE-HID state machine
├── host/
│   ├── requirements.txt        # pyserial, fastapi, uvicorn, python-multipart, HumanTyping
│   ├── app.py                  # FastAPI web UI + REST endpoints
│   ├── hid_adapter.py          # USB-Serial driver & HumanTyping MarkovTyper adapter
│   ├── vscode_orchestrator.py  # Walks uploaded tree, drives VS Code shortcuts & terminal
│   ├── text_sanitizer.py       # US-ASCII normalization + auto-indent/auto-close compensation
│   └── static/
│       └── index.html          # Dark-mode upload & live telemetry dashboard
└── README.md
```

---

## 1. Hardware & Flashing Guide (ESP32 NodeMCU-32S)

### Wiring
No external wiring is required. Connect the **ESP32 NodeMCU-32S** to the **Host PC** via a USB data cable (CP2102 / CH340 USB-to-UART).

### Flashing with PlatformIO
```bash
cd firmware
pio run --target upload
```
*(Optional)* Open the serial monitor at `115200` baud to test manually:
```bash
pio device monitor -b 115200
```
Send `PING` -> expects `PONG`. Send `STATUS` -> expects `STATUS:CONNECTED` or `STATUS:DISCONNECTED`.

### Onboard LED Status (GPIO 2)
- **Slow Blink:** Advertising over BLE, waiting for Target PC to pair/connect.
- **Solid ON:** Connected to Target PC over BLE.
- **Brief Flicker OFF:** Active HID keystroke/chord transmitted.

---

## 2. Bluetooth Pairing on Target PC

1. Power the ESP32 via USB (plugged into the Host PC). Confirm the onboard blue LED is blinking.
2. On the **Target PC**, open **Bluetooth & devices** (Windows) or **Bluetooth Settings** (Linux/macOS).
3. Pair with **`HumanTyping-HID`**.
4. Once paired and connected, the ESP32 LED turns **solid ON**, and the Host Dashboard badge updates to `BLE: Connected`.

---

## 3. Host PC Setup & Running the Dashboard

Requires **Python 3.10+**.

```bash
cd host
pip install -r requirements.txt
uvicorn app:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` in your browser:
1. Select the ESP32 COM/tty port and click **Connect** (or enable **Dry-Run** to test without hardware).
2. Upload a project folder or `.zip` archive.
3. Choose Target OS (`windows` / `linux` / `macos`), Shell (`powershell` / `bash`), and WPM.
4. Open an empty workspace folder in **VS Code** on the Target PC.
5. Click **Start Typing** and focus the VS Code window during the startup countdown.

---

## 4. Recommended VS Code Target Settings

`text_sanitizer.py` includes built-in compensation for VS Code's auto-indent (`Shift+Home` + `Backspace`) and auto-closing brackets/quotes (`Delete` after opening delimiters), plus `Esc` on newlines to dismiss IntelliSense popups.

For maximum reliability on large projects, you may optionally set the following in the Target PC's VS Code `settings.json`:

```json
{
  "editor.autoClosingBrackets": "never",
  "editor.autoClosingQuotes": "never",
  "editor.autoIndent": "none",
  "editor.formatOnType": false,
  "editor.acceptSuggestionOnEnter": "off"
}
```
*(If you disable them in VS Code, uncheck the corresponding compensation checkboxes in the web dashboard.)*

---

## 5. Serial Protocol Reference (`115200` baud, `\n`-delimited)

| Host Frame | ESP32 Reply | Description |
| :--- | :--- | :--- |
| `PING` | `PONG` | Serial link health check |
| `STATUS` | `STATUS:CONNECTED` / `STATUS:DISCONNECTED` | Query BLE HID connection state |
| `CHAR:<hex>` | `OK` / `ERR:NOT_CONNECTED` | Type a single US-ASCII byte (e.g. `CHAR:41` for `A`) |
| `KEY:<name>` | `OK` / `ERR:UNKNOWN_KEY` | Press/release special key (`ENTER`, `TAB`, `BACKSPACE`, `ESC`, `DELETE`, `HOME`, `END`, `F1`–`F12`, etc.) |
| `CHORD:<mod+key>` | `OK` / `ERR:BAD_CHORD` | Hold modifiers (`CTRL`, `SHIFT`, `ALT`, `GUI`) + final key (e.g. `CHORD:CTRL+SHIFT+P`) |
| `RELEASE` | `OK` | Release all held keys |
