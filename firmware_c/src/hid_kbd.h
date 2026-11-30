/* BLE HID-over-GATT (HOGP) Keyboard service for on-band typing + arrow keys. */
#pragma once
#include <stdbool.h>
#include <stdint.h>

/* True while a paired host has subscribed to HID Keyboard Input Report notifications. */
bool hid_kbd_active(void);

/* Queue a Typing CTC token index (1..36: a..z, SPACE, BKSP, '.', ',', '!', ←, →, ↑, ↓, ENTER)
 * to be sent as a HID key-down + key-up report pair. Safe to call from proc_thread. */
void hid_kbd_send_token(uint8_t tok_idx);

/* Called by main/ble when connection drops. */
void hid_kbd_on_disconnect(void);
