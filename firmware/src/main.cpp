/**
 * ESP32-BLE-HID Physical Keystroke Bridge (NodeMCU-32S)
 *
 * Stateless, deterministic Serial-to-BLE-HID relay.
 * Receives newline-delimited ASCII frames over USB UART (115200 baud),
 * dispatches standard US-QWERTY BLE HID keyboard reports, and replies
 * with deterministic ACK ("OK\n") or error ("ERR:...\n") frames.
 */

#include <Arduino.h>
#include <BLEDevice.h>
#include <BleKeyboard.h>
#include <cstring>
#include <cstdlib>

namespace {

constexpr uint32_t SERIAL_BAUD = 115200;
constexpr uint8_t STATUS_LED_PIN = 2; // Onboard blue LED on NodeMCU-32S
constexpr size_t RX_BUFFER_SIZE = 128;
constexpr uint16_t KEY_HOLD_MS = 12;
constexpr uint16_t CHORD_HOLD_MS = 20;
constexpr uint32_t LED_BLINK_INTERVAL_MS = 450;

BleKeyboard bleKeyboard("HumanTyping-HID", "HumanTyping", 100);

char rxBuffer[RX_BUFFER_SIZE];
size_t rxIndex = 0;
bool rxOverflow = false;
uint32_t lastBlinkMs = 0;
bool ledState = false;

uint8_t lookupSpecialKey(const char* name) {
    if (strcmp(name, "ENTER") == 0 || strcmp(name, "RETURN") == 0) return KEY_RETURN;
    if (strcmp(name, "TAB") == 0) return KEY_TAB;
    if (strcmp(name, "BACKSPACE") == 0) return KEY_BACKSPACE;
    if (strcmp(name, "ESC") == 0 || strcmp(name, "ESCAPE") == 0) return KEY_ESC;
    if (strcmp(name, "DELETE") == 0 || strcmp(name, "DEL") == 0) return KEY_DELETE;
    if (strcmp(name, "INSERT") == 0 || strcmp(name, "INS") == 0) return KEY_INSERT;
    if (strcmp(name, "UP") == 0) return KEY_UP_ARROW;
    if (strcmp(name, "DOWN") == 0) return KEY_DOWN_ARROW;
    if (strcmp(name, "LEFT") == 0) return KEY_LEFT_ARROW;
    if (strcmp(name, "RIGHT") == 0) return KEY_RIGHT_ARROW;
    if (strcmp(name, "HOME") == 0) return KEY_HOME;
    if (strcmp(name, "END") == 0) return KEY_END;
    if (strcmp(name, "PAGE_UP") == 0 || strcmp(name, "PGUP") == 0) return KEY_PAGE_UP;
    if (strcmp(name, "PAGE_DOWN") == 0 || strcmp(name, "PGDN") == 0) return KEY_PAGE_DOWN;
    if (strcmp(name, "SPACE") == 0) return ' ';
    if (strcmp(name, "F1") == 0) return KEY_F1;
    if (strcmp(name, "F2") == 0) return KEY_F2;
    if (strcmp(name, "F3") == 0) return KEY_F3;
    if (strcmp(name, "F4") == 0) return KEY_F4;
    if (strcmp(name, "F5") == 0) return KEY_F5;
    if (strcmp(name, "F6") == 0) return KEY_F6;
    if (strcmp(name, "F7") == 0) return KEY_F7;
    if (strcmp(name, "F8") == 0) return KEY_F8;
    if (strcmp(name, "F9") == 0) return KEY_F9;
    if (strcmp(name, "F10") == 0) return KEY_F10;
    if (strcmp(name, "F11") == 0) return KEY_F11;
    if (strcmp(name, "F12") == 0) return KEY_F12;
    return 0;
}

uint8_t lookupModifier(const char* token) {
    if (strcmp(token, "CTRL") == 0 || strcmp(token, "LCTRL") == 0) return KEY_LEFT_CTRL;
    if (strcmp(token, "SHIFT") == 0 || strcmp(token, "LSHIFT") == 0) return KEY_LEFT_SHIFT;
    if (strcmp(token, "ALT") == 0 || strcmp(token, "LALT") == 0) return KEY_LEFT_ALT;
    if (strcmp(token, "GUI") == 0 || strcmp(token, "WIN") == 0 || strcmp(token, "CMD") == 0) return KEY_LEFT_GUI;
    if (strcmp(token, "RCTRL") == 0) return KEY_RIGHT_CTRL;
    if (strcmp(token, "RSHIFT") == 0) return KEY_RIGHT_SHIFT;
    if (strcmp(token, "RALT") == 0) return KEY_RIGHT_ALT;
    if (strcmp(token, "RGUI") == 0) return KEY_RIGHT_GUI;
    return 0;
}

inline void pulseActivityLed() {
    digitalWrite(STATUS_LED_PIN, LOW);
}

inline void restoreConnectedLed() {
    digitalWrite(STATUS_LED_PIN, bleKeyboard.isConnected() ? HIGH : LOW);
}

bool parseHexByte(const char* hexStr, uint8_t* outByte) {
    if (hexStr == nullptr || strlen(hexStr) == 0 || strlen(hexStr) > 2) {
        return false;
    }
    char* endPtr = nullptr;
    unsigned long val = strtoul(hexStr, &endPtr, 16);
    if (endPtr == hexStr || *endPtr != '\0' || val > 0xFF) {
        return false;
    }
    *outByte = static_cast<uint8_t>(val);
    return true;
}

void handleCharCommand(const char* arg) {
    if (!bleKeyboard.isConnected()) {
        Serial.print("ERR:NOT_CONNECTED\n");
        return;
    }
    uint8_t code = 0;
    if (!parseHexByte(arg, &code)) {
        Serial.print("ERR:BAD_HEX\n");
        return;
    }
    pulseActivityLed();
    bleKeyboard.write(code);
    delay(KEY_HOLD_MS);
    restoreConnectedLed();
    Serial.print("OK\n");
}

void handleKeyCommand(const char* arg) {
    if (!bleKeyboard.isConnected()) {
        Serial.print("ERR:NOT_CONNECTED\n");
        return;
    }
    uint8_t key = lookupSpecialKey(arg);
    if (key == 0) {
        Serial.print("ERR:UNKNOWN_KEY\n");
        return;
    }
    pulseActivityLed();
    bleKeyboard.write(key);
    delay(KEY_HOLD_MS);
    restoreConnectedLed();
    Serial.print("OK\n");
}

void handleChordCommand(char* arg) {
    if (!bleKeyboard.isConnected()) {
        Serial.print("ERR:NOT_CONNECTED\n");
        return;
    }
    if (arg == nullptr || *arg == '\0') {
        Serial.print("ERR:EMPTY_CHORD\n");
        return;
    }

    // Parse '+' separated tokens without heap allocation
    char* tokens[8];
    size_t tokenCount = 0;
    char* cursor = arg;
    while (cursor != nullptr && tokenCount < 8) {
        char* plus = strchr(cursor, '+');
        if (plus != nullptr) {
            *plus = '\0';
            tokens[tokenCount++] = cursor;
            cursor = plus + 1;
        } else {
            tokens[tokenCount++] = cursor;
            cursor = nullptr;
        }
    }

    if (tokenCount < 2) {
        Serial.print("ERR:BAD_CHORD\n");
        return;
    }

    pulseActivityLed();

    // Press modifiers (all tokens except the last)
    for (size_t i = 0; i < tokenCount - 1; ++i) {
        uint8_t mod = lookupModifier(tokens[i]);
        if (mod == 0) {
            bleKeyboard.releaseAll();
            restoreConnectedLed();
            Serial.print("ERR:UNKNOWN_MOD\n");
            return;
        }
        bleKeyboard.press(mod);
    }

    // Press final key (either special key name or single ASCII character)
    const char* finalToken = tokens[tokenCount - 1];
    uint8_t finalKey = lookupSpecialKey(finalToken);
    if (finalKey == 0) {
        if (strlen(finalToken) == 1) {
            finalKey = static_cast<uint8_t>(finalToken[0]);
        } else {
            bleKeyboard.releaseAll();
            restoreConnectedLed();
            Serial.print("ERR:UNKNOWN_KEY\n");
            return;
        }
    }

    bleKeyboard.press(finalKey);
    delay(CHORD_HOLD_MS);
    bleKeyboard.releaseAll();
    delay(KEY_HOLD_MS);

    restoreConnectedLed();
    Serial.print("OK\n");
}

void processCommand(char* line) {
    if (line[0] == '\0') {
        return;
    }

    if (strcmp(line, "PING") == 0) {
        Serial.print("PONG\n");
        return;
    }

    if (strcmp(line, "STATUS") == 0) {
        if (bleKeyboard.isConnected()) {
            Serial.print("STATUS:CONNECTED\n");
        } else {
            Serial.print("STATUS:DISCONNECTED\n");
        }
        return;
    }

    if (strcmp(line, "RELEASE") == 0) {
        if (bleKeyboard.isConnected()) {
            bleKeyboard.releaseAll();
        }
        Serial.print("OK\n");
        return;
    }

    if (strncmp(line, "CHAR:", 5) == 0) {
        handleCharCommand(line + 5);
        return;
    }

    if (strncmp(line, "KEY:", 4) == 0) {
        handleKeyCommand(line + 4);
        return;
    }

    if (strncmp(line, "CHORD:", 6) == 0) {
        handleChordCommand(line + 6);
        return;
    }

    Serial.print("ERR:UNKNOWN_CMD\n");
}

void updateStatusLed() {
    if (bleKeyboard.isConnected()) {
        if (!ledState) {
            ledState = true;
            digitalWrite(STATUS_LED_PIN, HIGH);
        }
        return;
    }

    uint32_t now = millis();
    if (now - lastBlinkMs >= LED_BLINK_INTERVAL_MS) {
        lastBlinkMs = now;
        ledState = !ledState;
        digitalWrite(STATUS_LED_PIN, ledState ? HIGH : LOW);
    }
}

} // namespace

void setup() {
    pinMode(STATUS_LED_PIN, OUTPUT);
    digitalWrite(STATUS_LED_PIN, LOW);

    Serial.begin(SERIAL_BAUD);
    Serial.setTimeout(50);

    bleKeyboard.setDelay(5);
    bleKeyboard.begin();

    // Ensure scan response is enabled so Windows/Linux/Android scanners
    // reliably discover "HumanTyping-HID" with full HID appearance & name.
    BLEAdvertising* pAdvertising = BLEDevice::getAdvertising();
    if (pAdvertising != nullptr) {
        pAdvertising->setScanResponse(true);
        pAdvertising->setMinPreferred(0x06);
        pAdvertising->setMaxPreferred(0x12);
        BLEDevice::startAdvertising();
    }
}

void loop() {
    updateStatusLed();

    while (Serial.available() > 0) {
        int raw = Serial.read();
        if (raw < 0) {
            break;
        }
        char c = static_cast<char>(raw);

        if (c == '\r') {
            continue;
        }

        if (c == '\n') {
            if (rxOverflow) {
                rxOverflow = false;
                rxIndex = 0;
                Serial.print("ERR:FRAME_TOO_LONG\n");
            } else {
                rxBuffer[rxIndex] = '\0';
                rxIndex = 0;
                processCommand(rxBuffer);
            }
            continue;
        }

        if (!rxOverflow) {
            if (rxIndex < RX_BUFFER_SIZE - 1) {
                rxBuffer[rxIndex++] = c;
            } else {
                rxOverflow = true;
            }
        }
    }

    delay(1);
}
