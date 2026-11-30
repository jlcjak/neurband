/* BLE HID-over-GATT (HOGP, UUID 0x1812) Keyboard service.
 * Maps all 35 Typing CTC tokens (a..z, SPACE, BKSP, '.', ',', '!', and scroll arrows ← → ↑ ↓)
 * to standard USB HID Keyboard Usage IDs (Page 0x07). */
#include "hid_kbd.h"

#include <string.h>
#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/conn.h>
#include <zephyr/bluetooth/gatt.h>
#include <zephyr/bluetooth/uuid.h>
#include <zephyr/kernel.h>

#include "app.h"

/* Standard 8-byte USB HID Keyboard Report Descriptor (Boot + Report protocol compatible) */
static const uint8_t hid_report_map[] = {
	0x05, 0x01,       /* Usage Page (Generic Desktop) */
	0x09, 0x06,       /* Usage (Keyboard) */
	0xA1, 0x01,       /* Collection (Application) */
	0x05, 0x07,       /*   Usage Page (Key Codes) */
	0x19, 0xE0,       /*   Usage Minimum (224 = Left Ctrl) */
	0x29, 0xE7,       /*   Usage Maximum (231 = Right GUI) */
	0x15, 0x00,       /*   Logical Minimum (0) */
	0x25, 0x01,       /*   Logical Maximum (1) */
	0x75, 0x01,       /*   Report Size (1) */
	0x95, 0x08,       /*   Report Count (8) */
	0x81, 0x02,       /*   Input (Data, Variable, Absolute) - Modifier byte */
	0x95, 0x01,       /*   Report Count (1) */
	0x75, 0x08,       /*   Report Size (8) */
	0x81, 0x01,       /*   Input (Constant) - Reserved byte */
	0x95, 0x06,       /*   Report Count (6) */
	0x75, 0x08,       /*   Report Size (8) */
	0x15, 0x00,       /*   Logical Minimum (0) */
	0x25, 0x65,       /*   Logical Maximum (101) */
	0x05, 0x07,       /*   Usage Page (Key Codes) */
	0x19, 0x00,       /*   Usage Minimum (0) */
	0x29, 0x65,       /*   Usage Maximum (101) */
	0x81, 0x00,       /*   Input (Data, Array) - 6 Key codes */
	0xC0,             /* End Collection */
};

/* HID Information: bcdHID=0x0111 (1.11), bCountryCode=0, Flags=0x02 (NormallyConnectable) */
static const uint8_t hid_info[4] = {0x11, 0x01, 0x00, 0x02};
/* Report Reference: Report ID 0, Input Report (1) */
static const uint8_t input_rep_ref[2] = {0x00, 0x01};
static uint8_t proto_mode = 1; /* 1 = Report Protocol */
static uint8_t cur_report[8];
static volatile bool kbd_notify;

K_MSGQ_DEFINE(kbd_q, sizeof(uint8_t), 16, 1);

static ssize_t read_info(struct bt_conn *c, const struct bt_gatt_attr *a, void *b, uint16_t l, uint16_t o)
{
	return bt_gatt_attr_read(c, a, b, l, o, hid_info, sizeof(hid_info));
}

static ssize_t read_map(struct bt_conn *c, const struct bt_gatt_attr *a, void *b, uint16_t l, uint16_t o)
{
	return bt_gatt_attr_read(c, a, b, l, o, hid_report_map, sizeof(hid_report_map));
}

static ssize_t read_report(struct bt_conn *c, const struct bt_gatt_attr *a, void *b, uint16_t l, uint16_t o)
{
	return bt_gatt_attr_read(c, a, b, l, o, cur_report, sizeof(cur_report));
}

static ssize_t read_rep_ref(struct bt_conn *c, const struct bt_gatt_attr *a, void *b, uint16_t l, uint16_t o)
{
	return bt_gatt_attr_read(c, a, b, l, o, input_rep_ref, sizeof(input_rep_ref));
}

static ssize_t read_proto(struct bt_conn *c, const struct bt_gatt_attr *a, void *b, uint16_t l, uint16_t o)
{
	return bt_gatt_attr_read(c, a, b, l, o, &proto_mode, sizeof(proto_mode));
}

static ssize_t write_proto(struct bt_conn *c, const struct bt_gatt_attr *a, const void *b, uint16_t l,
			   uint16_t o, uint8_t f)
{
	ARG_UNUSED(c);
	ARG_UNUSED(a);
	ARG_UNUSED(f);
	if (o == 0 && l == 1) {
		proto_mode = ((const uint8_t *)b)[0];
	}
	return l;
}

static ssize_t write_ctrl_pt(struct bt_conn *c, const struct bt_gatt_attr *a, const void *b, uint16_t l,
			     uint16_t o, uint8_t f)
{
	ARG_UNUSED(c);
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(o);
	ARG_UNUSED(f);
	return l;
}

static void kbd_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);
	bool en = (value == BT_GATT_CCC_NOTIFY);

	if (en != kbd_notify) {
		kbd_notify = en;
		app_on_hid_changed(en);
	}
}

/* attrs:
 *  0: Primary Service (HIDS 0x1812)
 *  1/2: HID Information (0x2A4A)
 *  3/4: Report Map (0x2A4B)
 *  5/6: HID Control Point (0x2A4C)
 *  7/8: Protocol Mode (0x2A4E)
 *  9/10: Input Report (0x2A4D)
 *  11: CCC
 *  12: Report Reference (0x2908)
 */
BT_GATT_SERVICE_DEFINE(hid_svc,
	BT_GATT_PRIMARY_SERVICE(BT_UUID_HIDS),
	BT_GATT_CHARACTERISTIC(BT_UUID_HIDS_INFO, BT_GATT_CHRC_READ,
			       BT_GATT_PERM_READ_ENCRYPT, read_info, NULL, NULL),
	BT_GATT_CHARACTERISTIC(BT_UUID_HIDS_REPORT_MAP, BT_GATT_CHRC_READ,
			       BT_GATT_PERM_READ_ENCRYPT, read_map, NULL, NULL),
	BT_GATT_CHARACTERISTIC(BT_UUID_HIDS_CTRL_POINT, BT_GATT_CHRC_WRITE_WITHOUT_RESP,
			       BT_GATT_PERM_WRITE_ENCRYPT, NULL, write_ctrl_pt, NULL),
	BT_GATT_CHARACTERISTIC(BT_UUID_HIDS_PROTOCOL_MODE,
			       BT_GATT_CHRC_READ | BT_GATT_CHRC_WRITE_WITHOUT_RESP,
			       BT_GATT_PERM_READ_ENCRYPT | BT_GATT_PERM_WRITE_ENCRYPT,
			       read_proto, write_proto, NULL),
	BT_GATT_CHARACTERISTIC(BT_UUID_HIDS_REPORT, BT_GATT_CHRC_READ | BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_READ_ENCRYPT, read_report, NULL, NULL),
	BT_GATT_CCC(kbd_ccc_changed, BT_GATT_PERM_READ_ENCRYPT | BT_GATT_PERM_WRITE_ENCRYPT),
	BT_GATT_DESCRIPTOR(BT_UUID_HIDS_REPORT_REF, BT_GATT_PERM_READ_ENCRYPT,
			   read_rep_ref, NULL, NULL),
);

bool hid_kbd_active(void)
{
	return kbd_notify;
}

void hid_kbd_on_disconnect(void)
{
	kbd_notify = false;
	k_msgq_purge(&kbd_q);
}

void hid_kbd_send_token(uint8_t tok_idx)
{
	if (!kbd_notify || tok_idx == 0) {
		return;
	}
	(void)k_msgq_put(&kbd_q, &tok_idx, K_NO_WAIT);
}

/* Map Typing CTC token index (1..35) -> (HID modifier, HID usage code) */
static bool token_to_hid(uint8_t tok, uint8_t *mod, uint8_t *code)
{
	*mod = 0;
	if (tok >= 1 && tok <= 26) {
		*code = (uint8_t)(0x04 + (tok - 1)); /* 'a'..'z' */
		return true;
	}
	switch (tok) {
	case 27: *code = 0x2C; return true;               /* SPACE */
	case 28: *code = 0x2A; return true;               /* BACKSPACE */
	case 29: *code = 0x37; return true;               /* '.' */
	case 30: *code = 0x36; return true;               /* ',' */
	case 31: *mod = 0x02; *code = 0x1E; return true;  /* '!' = Left Shift + '1' */
	case 32: *code = 0x50; return true;               /* '←' = Left Arrow */
	case 33: *code = 0x4F; return true;               /* '→' = Right Arrow */
	case 34: *code = 0x52; return true;               /* '↑' = Up Arrow */
	case 35: *code = 0x51; return true;               /* '↓' = Down Arrow */
	case 36: *code = 0x28; return true;               /* '\n' = Enter / Return */
	default: return false;
	}
}

static void kbd_tx_thread(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);
	uint8_t tok;

	for (;;) {
		k_msgq_get(&kbd_q, &tok, K_FOREVER);
		uint8_t mod = 0, code = 0;

		if (!kbd_notify || !token_to_hid(tok, &mod, &code)) {
			continue;
		}
		/* Key down */
		memset(cur_report, 0, sizeof(cur_report));
		cur_report[0] = mod;
		cur_report[2] = code;
		(void)bt_gatt_notify(NULL, &hid_svc.attrs[10], cur_report, sizeof(cur_report));
		k_msleep(15);
		/* Key up */
		memset(cur_report, 0, sizeof(cur_report));
		(void)bt_gatt_notify(NULL, &hid_svc.attrs[10], cur_report, sizeof(cur_report));
		k_msleep(10);
	}
}
K_THREAD_DEFINE(kbd_tx_tid, 768, kbd_tx_thread, NULL, NULL, NULL, K_PRIO_PREEMPT(3), 0, 0);
