/* neurband rev C: control (BLE-wakeable low-power standby, commands, charger interlock, battery, LED).
 * Buttonless rev C enclosure: never uses SW1 and never traps in System OFF except on critical battery
 * (< 3.30 V, wakes automatically on charger). Default state on boot and disconnect is ultra-low-power
 * BLE standby (ADS1298 & LSM6DSL powered down, SPI/I2C suspended, 1 s BLE advertising, ~40-60 uA). */
#include <stdlib.h>
#include <string.h>
#include <zephyr/drivers/adc.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/poweroff.h>
#include <zephyr/sys/printk.h>
#include <hal/nrf_power.h>
#if defined(CONFIG_BOOTLOADER_MCUBOOT)
#include <zephyr/dfu/mcuboot.h>
#endif

#include "ads1298.h"
#include "app.h"

LOG_MODULE_REGISTER(main, LOG_LEVEL_INF);

#define IDLE_SLEEP_S   (2 * 60) /* Auto-sleep AFE after 2 min awake & not streaming */
#define STANDBY_TICK_S 30       /* Slow housekeeping cadence in low-power BLE standby */
#define VBAT_LOW_MV    3500     /* warn (LED, flag): the 3.3 V LDO is near dropout */
#define VBAT_CRIT_MV   3300     /* protect LiPo after 3 readings in a row (wakes on charger) */

#define USER_NODE DT_PATH(zephyr_user)
static const struct gpio_dt_spec led = GPIO_DT_SPEC_GET(USER_NODE, led_gpios);
static const struct gpio_dt_spec button = GPIO_DT_SPEC_GET(USER_NODE, button_gpios);
static const struct gpio_dt_spec chg = GPIO_DT_SPEC_GET(USER_NODE, chg_gpios);
static const struct adc_dt_spec vbat_adc = ADC_DT_SPEC_GET(USER_NODE);

struct nb_cfg cfg = {
	.rate = 4000, .gain = 6, .fmt = FMT_I16, .hp_idx = 0, .mux = ADS_MUX_NORMAL,
	.leadoff = false, .rld_mask = 0x0F, /* channels 1-4 (P and N) = 8 sensed inputs: 57 deg phase margin with 1M||4.7nF */
};

static K_THREAD_STACK_DEFINE(app_wq_stack, 2048);
static struct k_work_q app_wq;
K_MSGQ_DEFINE(cmd_q, 40, 4, 1);

static volatile bool charging, low_bat, connected_flag, awake;
static volatile uint16_t vbat_mv;
static bool saw_battery; /* true once VBAT >= 3.35 V; stays false on TP1 3V3 bench power */
static int verify_err = -1, idle_s, crit_count;
static char last[24] = "standby";

bool app_charging(void) { return charging; }
bool app_low_battery(void) { return low_bat; }
uint16_t app_vbat_mv(void) { return vbat_mv; }

/* ------------------------------------------------------------------ one-shot LED patterns */
/* Variable-period one-shot timer avoids 50 Hz CPU wakeups during low-power BLE standby. */
enum led_mode { LED_SLEEP, LED_CONN_SLEEP, LED_READY, LED_STREAM, LED_LOWBAT, LED_CHG };
static volatile uint8_t led_mode = LED_SLEEP;
static uint8_t led_step;

static void led_timer_fn(struct k_timer *t);
K_TIMER_DEFINE(led_timer, led_timer_fn, NULL);

static void led_schedule(void)
{
	bool on = false;
	uint32_t next_ms = 6000;

	switch (led_mode) {
	case LED_CHG:
		gpio_pin_set_dt(&led, 1);
		k_timer_stop(&led_timer);
		return;
	case LED_LOWBAT: /* triple 20 ms flash every 2 s */
		on = (led_step % 2) == 0;
		next_ms = on ? 20 : (led_step == 5 ? 1600 : 100);
		led_step = (led_step + 1) % 6;
		break;
	case LED_STREAM: /* 20 ms flash every 1 s */
		on = (led_step == 0);
		next_ms = on ? 20 : 980;
		led_step = (led_step + 1) % 2;
		break;
	case LED_READY: /* double 20 ms flash every 2 s */
		on = (led_step == 0 || led_step == 2);
		next_ms = on ? 20 : (led_step == 1 ? 100 : 1860);
		led_step = (led_step + 1) % 4;
		break;
	case LED_CONN_SLEEP: /* single 15 ms blip every 3 s */
		on = (led_step == 0);
		next_ms = on ? 15 : 2985;
		led_step = (led_step + 1) % 2;
		break;
	default: /* LED_SLEEP: single 10 ms blip every 6 s (~2 uA avg, 0.33 wakeups/s) */
		on = (led_step == 0);
		next_ms = on ? 10 : 5990;
		led_step = (led_step + 1) % 2;
		break;
	}
	gpio_pin_set_dt(&led, on ? 1 : 0);
	k_timer_start(&led_timer, K_MSEC(next_ms), K_NO_WAIT);
}

static void led_timer_fn(struct k_timer *t)
{
	ARG_UNUSED(t);
	led_schedule();
}

static void led_update(void)
{
	uint8_t m;

	if (charging) {
		m = LED_CHG;
	} else if (low_bat) {
		m = LED_LOWBAT;
	} else if (acq_running()) {
		m = LED_STREAM;
	} else if (awake && ads_is_powered()) {
		m = LED_READY;
	} else if (connected_flag) {
		m = LED_CONN_SLEEP;
	} else {
		m = LED_SLEEP;
	}
	if (m != led_mode) {
		led_mode = m;
		led_step = 0;
		led_schedule();
	}
}

/* ------------------------------------------------------------------ status */
static void status_publish(void)
{
	char link[48], s[STATUS_BUF_LEN];
	static const char *const mux_name[] = {[ADS_MUX_NORMAL] = "normal", [ADS_MUX_SHORT] = "short",
					       [ADS_MUX_TEST] = "test"};
	const char *st = acq_running() ? "stream"
			 : (awake && ads_is_powered()) ? "ready"
			 : "sleep";

	ble_link_info(link, sizeof(link));
	snprintk(s, sizeof(s),
		 "fw=%s st=%s chg=%d vbat=%u low=%d ads=0x%02x verr=%d fmt=%d rate=%u out=%u gain=%u "
		 "hp=%u mux=%s loff=%d rld=0x%02x/0x%02x imu=%d %s ovr=%u drop=%u serr=%u last=%s",
		 FW_VERSION, st, charging, vbat_mv, low_bat, ads_id(), verify_err,
		 cfg.fmt == FMT_I16 ? 16 : 24, cfg_ads_rate(&cfg),
		 cfg.fmt == FMT_I16 ? 2000 : cfg.rate, cfg.gain,
		 cfg.fmt == FMT_I16 ? (cfg.hp_idx ? 40 : 20) : 0, mux_name[cfg.mux], cfg.leadoff,
		 cfg.rld_mask, acq_rld_active(), imu_present(), link, acq_overruns(), acq_drops(),
		 acq_status_errors(), last);
	ble_set_status(s);
}

/* ------------------------------------------------------------------ AFE & sleep/wake control */
static int afe_apply(void)
{
	const struct ads_settings s = {
		.rate = cfg_ads_rate(&cfg), .gain = cfg.gain, .mux = cfg.mux,
		.leadoff = cfg.leadoff, .rld_mask = cfg.rld_mask,
	};

	verify_err = ads_configure(&s);
	return verify_err;
}

static int afe_on(void)
{
	if (charging) {
		return -EACCES; /* interlock: never power the AFE while the charger is connected */
	}
	if (ads_is_powered()) {
		return 0;
	}
	int err = ads_power_up();

	afe_apply();
	return err;
}

static void afe_off(void)
{
	acq_stop();
	ads_power_down();
}

static int enter_wake(void)
{
	int err = afe_on();

	if (err == 0) {
		awake = true;
		idle_s = 0;
		LOG_INF("awake (ADS ready)");
	}
	return err;
}

static void enter_sleep(void)
{
	bool was = awake || acq_running() || ads_is_powered();

	afe_off();
	awake = false;
	idle_s = 0;
	if (was) {
		LOG_INF("entered low-power BLE standby");
	}
}

/* Change settings: stop, write registers, resume if it was streaming. */
static void reconfigure(void)
{
	bool was = acq_running();

	acq_stop();
	if (ads_is_powered()) {
		afe_apply();
	}
	if (was) {
		acq_start(ble_max_payload());
	}
}

static void tick_reschedule(void);

static void handle(char *line)
{
	char *arg = strchr(line, ' ');
	int err = 0;

	if (arg) {
		*arg++ = '\0';
	}
	if (!strcmp(line, "wake")) {
		err = enter_wake();
	} else if (!strcmp(line, "sleep") || !strcmp(line, "off")) {
		/* Buttonless case: both 'sleep' and 'off' enter BLE-wakeable low-power standby. */
		enter_sleep();
	} else if (!strcmp(line, "start")) {
		err = enter_wake();
		if (err == 0) {
			err = acq_start(ble_max_payload());
		}
	} else if (!strcmp(line, "stop")) {
		acq_stop();
	} else if (!strcmp(line, "rate") && arg && (atoi(arg) == 2000 || atoi(arg) == 4000)) {
		cfg.rate = (uint16_t)atoi(arg); /* raw 24-bit stream only */
		reconfigure();
	} else if (!strcmp(line, "gain") && arg && ads_gain_ok((uint8_t)atoi(arg))) {
		cfg.gain = (uint8_t)atoi(arg);
		reconfigure();
	} else if (!strcmp(line, "fmt") && arg && (atoi(arg) == 16 || atoi(arg) == 24)) {
		cfg.fmt = atoi(arg) == 16 ? FMT_I16 : FMT_I24;
		reconfigure();
	} else if (!strcmp(line, "hp") && arg && (atoi(arg) == 20 || atoi(arg) == 40)) {
		cfg.hp_idx = atoi(arg) == 40;
		reconfigure();
	} else if ((!strcmp(line, "test") || !strcmp(line, "short")) && arg &&
		   (!strcmp(arg, "on") || !strcmp(arg, "off"))) {
		cfg.mux = !strcmp(arg, "off") ? ADS_MUX_NORMAL
			  : !strcmp(line, "test") ? ADS_MUX_TEST : ADS_MUX_SHORT;
		reconfigure();
	} else if (!strcmp(line, "leadoff") && arg && (!strcmp(arg, "on") || !strcmp(arg, "off"))) {
		cfg.leadoff = !strcmp(arg, "on");
		reconfigure();
	} else if (!strcmp(line, "rld") && arg) {
		cfg.rld_mask = (uint8_t)strtoul(arg, NULL, 0); /* e.g. "rld 0x03", "rld 0" */
		reconfigure();
	} else if (!strcmp(line, "marker")) {
		if (acq_running()) {
			acq_marker();
		}
	} else if (!strcmp(line, "status")) {
		/* just refresh */
	} else {
		err = -EINVAL;
	}
	/* "err:" + at most 19 chars of the command: the label is cut on purpose */
	snprintk(last, sizeof(last), "%s:%.*s", err ? "err" : "ok", (int)sizeof(last) - 5, line);
	if (err) {
		LOG_WRN("command '%s' failed (%d)", line, err);
	}
	led_update();
	status_publish();
	tick_reschedule();
}

static void cmd_work_fn(struct k_work *w)
{
	char line[40];

	ARG_UNUSED(w);
	while (k_msgq_get(&cmd_q, line, K_NO_WAIT) == 0) {
		handle(line);
	}
}

void app_on_hid_changed(bool enabled)
{
	if (enabled) {
		if (!ble_data_notify_active()) {
			/* Native 2 kSPS 24-bit mode: skips 4 kSPS SPI + dsp.c decimation (2x less CPU) */
			cfg.fmt = FMT_I24;
			cfg.rate = 2000;
		}
		app_command("start", 5);
	} else if (!ble_data_notify_active()) {
		app_command("sleep", 5);
	}
}
static K_WORK_DEFINE(cmd_work, cmd_work_fn);

void app_command(const char *cmd, size_t len)
{
	char line[40];

	len = MIN(len, sizeof(line) - 1);
	memcpy(line, cmd, len);
	line[len] = '\0';
	for (size_t i = 0; i < len; i++) { /* tolerate "start\n" */
		if (line[i] == '\r' || line[i] == '\n') {
			line[i] = '\0';
		}
	}
	if (k_msgq_put(&cmd_q, line, K_NO_WAIT) == 0) {
		k_work_submit_to_queue(&app_wq, &cmd_work);
	}
}

static void conn_work_fn(struct k_work *w)
{
	ARG_UNUSED(w);
	if (!connected_flag) {
		/* Always return to low-power standby on disconnect (AFE & IMU off, SPI/I2C suspended). */
		enter_sleep();
	}
	/* On connect, stay in low-power standby until the host explicitly sends 'wake' or 'start'. */
	led_update();
	status_publish();
	tick_reschedule();
}
static K_WORK_DEFINE(conn_work, conn_work_fn);

void app_on_connect(void)
{
	connected_flag = true;
	idle_s = 0;
	k_work_submit_to_queue(&app_wq, &conn_work);
}

void app_on_disconnect(void)
{
	connected_flag = false;
	k_work_submit_to_queue(&app_wq, &conn_work);
}

/* ------------------------------------------------------------------ charger interlock */
static void chg_work_fn(struct k_work *w)
{
	ARG_UNUSED(w);
	bool now = gpio_pin_get_dt(&chg) == 1;

	if (now != charging) {
		charging = now;
		LOG_INF("charger %s", now ? "connected" : "removed");
	}
	if (charging) {
		enter_sleep(); /* safety interlock: AFE powered down, no streaming while charging */
	}
	led_update();
	status_publish();
	tick_reschedule();
}
static K_WORK_DEFINE(chg_work, chg_work_fn);
static struct gpio_callback chg_cb;

static void chg_isr(const struct device *d, struct gpio_callback *cb, uint32_t pins)
{
	ARG_UNUSED(d);
	ARG_UNUSED(cb);
	ARG_UNUSED(pins);
	charging = gpio_pin_get_dt(&chg) == 1; /* block streaming at once, then clean up */
	k_work_submit_to_queue(&app_wq, &chg_work);
}

/* ------------------------------------------------------------------ battery */
static void vbat_read(void)
{
	int16_t raw = 0;
	struct adc_sequence seq = {.buffer = &raw, .buffer_size = sizeof(raw)};

	adc_sequence_init_dt(&vbat_adc, &seq);
	if (adc_read(vbat_adc.dev, &seq) != 0) {
		return;
	}
	int32_t mv = MAX(raw, 0);

	adc_raw_to_millivolts_dt(&vbat_adc, &mv);
	vbat_mv = (uint16_t)(mv * 2); /* 1M/1M divider */
	if (vbat_mv >= 3350) {
		saw_battery = true;
	}
	low_bat = saw_battery && vbat_mv < VBAT_LOW_MV;
	crit_count = (saw_battery && vbat_mv < VBAT_CRIT_MV) ? crit_count + 1 : 0;
}

/* ------------------------------------------------------------------ critical-battery System OFF */
/* Only entered when VBAT < 3.30 V (LiPo protection); wakes automatically when charger is plugged in. */
static void power_off_crit(void)
{
	LOG_WRN("battery critical (%u mV) -> System OFF (plug charger to wake)", vbat_mv);
	enter_sleep();
	k_timer_stop(&led_timer);
	gpio_pin_set_dt(&led, 0);
	if (gpio_pin_get_dt(&chg) == 0) {
		gpio_pin_interrupt_configure_dt(&chg, GPIO_INT_LEVEL_ACTIVE); /* wake on charger */
	} else {
		gpio_pin_interrupt_configure_dt(&chg, GPIO_INT_DISABLE);
	}
	sys_poweroff();
}

/* ------------------------------------------------------------------ adaptive tick */
static void tick_fn(struct k_work *w);
static K_WORK_DELAYABLE_DEFINE(tick_work, tick_fn);

static void tick_reschedule(void)
{
	bool slow = !awake && !connected_flag && !charging;

	k_work_reschedule_for_queue(&app_wq, &tick_work, K_SECONDS(slow ? STANDBY_TICK_S : 1));
}

static void tick_fn(struct k_work *w)
{
	static int n;
	bool slow = !awake && !connected_flag && !charging;

	ARG_UNUSED(w);
	if (slow || (n++ % 5 == 0)) {
		vbat_read();
		status_publish();
	}
	if (saw_battery && crit_count >= 3 && !charging) {
		power_off_crit();
	}
	k_work_submit_to_queue(&app_wq, &chg_work); /* poll as well as the interrupt */
	if (awake && !acq_running() && !charging) {
		if (++idle_s >= IDLE_SLEEP_S) {
			enter_sleep();
			snprintk(last, sizeof(last), "auto:sleep");
			status_publish();
		}
	} else {
		idle_s = 0;
	}
	led_update();
	tick_reschedule();
}

int main(void)
{
	uint32_t resetreas = nrf_power_resetreas_get(NRF_POWER);

	nrf_power_resetreas_clear(NRF_POWER, resetreas);

	k_work_queue_start(&app_wq, app_wq_stack, K_THREAD_STACK_SIZEOF(app_wq_stack),
			   K_PRIO_PREEMPT(1), NULL);

	gpio_pin_configure_dt(&led, GPIO_OUTPUT_INACTIVE);
	gpio_pin_configure_dt(&button, GPIO_DISCONNECTED); /* buttonless case: avoid pull-up leakage */
	if (acq_init() != 0) {
		LOG_ERR("ADS1298 SPI/GPIO not ready");
	}
	gpio_pin_configure_dt(&chg, GPIO_INPUT);
	gpio_init_callback(&chg_cb, chg_isr, BIT(chg.pin));
	gpio_add_callback(chg.port, &chg_cb);
	gpio_pin_interrupt_configure_dt(&chg, GPIO_INT_EDGE_BOTH);
	charging = gpio_pin_get_dt(&chg) == 1;

	if (adc_is_ready_dt(&vbat_adc) && adc_channel_setup_dt(&vbat_adc) == 0) {
		vbat_read();
	}
	/* Brief boot confirm, then stay in ultra-low-power BLE standby (awake=false, AFE & IMU off)
	 * until the host sends 'wake' or 'start' over Bluetooth. */
	for (int i = 0; i < 2; i++) {
		gpio_pin_set_dt(&led, 1);
		k_msleep(25);
		gpio_pin_set_dt(&led, 0);
		k_msleep(75);
	}
	if (ble_init() == 0) {
#if defined(CONFIG_BOOTLOADER_MCUBOOT)
		if (!boot_is_img_confirmed()) {
			int cerr = boot_write_img_confirmed();

			LOG_INF("MCUboot image confirm (%d)", cerr);
		}
#endif
	}
	awake = false;
	led_mode = LED_SLEEP;
	led_step = 0;
	led_update();
	led_schedule();
	status_publish();
	tick_reschedule();
	LOG_INF("neurband %s standby (rst=0x%x), vbat %u mV, charging %d", FW_VERSION, resetreas, vbat_mv, charging);
	return 0;
}
