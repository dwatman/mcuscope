// test_monitor.c - host-compiled unit tests for the monitor core (SPEC 5 acceptance).
//
// Mirrors the host protocol suite: ping/info, every bus command, badcmd/badarg/nosup,
// overflow discard, tokenizer edge cases, a registered custom command, CAN event
// emission with filtering, and monitor_plot typed-stream encoding plus the 5 s !pd
// rebroadcast. Feeds bytes through the fake UART, polls the monitor, and compares the
// captured TX bytes to the exact expected wire output. Exits non-zero on any mismatch.
//
// Also covers the code-review follow-ups: parser overflow rejection (hex/dec), the
// exact 255-content-byte/256-total-byte line-length boundary (SPEC 2.1), the over-long
// event cut and notice, monitor_register duplicate/table-full rejection, the >12-token
// tokenizer clamp, a handler that polls, and the CAN drain's dlc>8 clamp.

#include "../monitor/monitor.h"

#include <stdio.h>
#include <string.h>

// Fakes and control hooks from fake_shims.c.
size_t   fake_uart_read(uint8_t *buf, size_t max);
bool     fake_uart_write(const uint8_t *buf, size_t len);
uint32_t fake_tick_ms(void);
void     fake_reset(void);
void     fake_tx_reset(void);
void     fake_feed(const char *s);
void     fake_feed_raw(const void *p, size_t n);
void     fake_tx_set_reject(bool reject);
void     fake_tx_set_room(size_t room);
void     fake_i2c_set_all_ack(bool all_ack);
void     fake_i2c_set_short_read(bool short_read);
void     fake_spi_set_mode(int mode);
void     fake_can_stat_set_mode(int mode);
void     fake_info_set_mode(int mode);
const char *fake_tx(void);
void     fake_set_tick(uint32_t t);
void     fake_can_reset(void);
void     fake_can_push(const mon_can_frame_t *f);
void     fake_can_set_partial_fill(bool partial);
const mon_can_frame_t *fake_can_last_tx(void);
void     fake_i2c_set_probe_error(uint8_t addr, int code);
const uint8_t *fake_i2c_last_wr(size_t *len);
size_t   fake_uart_read_over(uint8_t *buf, size_t max);
void     fake_uart_read_over_config(void);
size_t   fake_uart_read_error(uint8_t *buf, size_t max);

// fake_can_stat_set_mode: a shim that answers 0 having left *state NULL, or a state
// string longer than the wire allows.
#define FAKE_STAT_NULL_STATE 1
#define FAKE_STAT_LONG_STATE 2

static const monitor_port_t g_port = {
	.uart_read  = fake_uart_read,
	.uart_write = fake_uart_write,
	.tick_ms    = fake_tick_ms,
	.name       = "testmon",
};

// A port with no clock: legal, and degraded in two documented ways (no @tick on markers,
// poll-counted !pd rebroadcast).
static const monitor_port_t g_port_noclock = {
	.uart_read  = fake_uart_read,
	.uart_write = fake_uart_write,
	.tick_ms    = NULL,
	.name       = "testmon",
};

// A port whose uart_read reports more bytes than it copied.
static const monitor_port_t g_port_overread = {
	.uart_read  = fake_uart_read_over,
	.uart_write = fake_uart_write,
	.tick_ms    = fake_tick_ms,
	.name       = "testmon",
};

// A port whose uart_read answers -1 and copies nothing.
static const monitor_port_t g_port_rxerror = {
	.uart_read  = fake_uart_read_error,
	.uart_write = fake_uart_write,
	.tick_ms    = fake_tick_ms,
	.name       = "testmon",
};

static int g_total;
static int g_fail;

#define POLLS 200

static void run(void) {
	for (int i = 0; i < POLLS; i++) {
		monitor_poll();
	}
}

// Reset the fakes and the monitor between cases. Registered commands and the CAN filter
// persist across monitor_init, so tests that care set them explicitly.
static void reset_all(void) {
	fake_reset();
	fake_can_reset();
	monitor_init(&g_port);
}

static void check(const char *label, const char *got, const char *want) {
	g_total++;
	if (strcmp(got, want) != 0) {
		g_fail++;
		printf("FAIL %s\n  want: [%s]\n  got:  [%s]\n", label, want, got);
	} else {
		printf("ok   %s\n", label);
	}
}

static void check_int(const char *label, long got, long want) {
	g_total++;
	if (got != want) {
		g_fail++;
		printf("FAIL %s\n  want: %ld\n  got:  %ld\n", label, want, got);
	} else {
		printf("ok   %s\n", label);
	}
}

// Feed one command line, poll, and compare the captured response.
static void expect_cmd(const char *label, const char *line, const char *want) {
	reset_all();
	fake_feed(line);
	run();
	check(label, fake_tx(), want);
}

// A registered application command: `sensor cal` -> OK cal ok.
static int h_sensor(int argc, char **argv, char *resp, size_t resp_max) {
	if (argc >= 2 && strcmp(argv[1], "cal") == 0) {
		snprintf(resp, resp_max, "cal ok");
		return 0;
	}
	return MONITOR_ERR_BADARG;
}

// A registered command with a caller-chosen payload size: `longresp <n>` writes n 'x'
// chars into resp, to drive emit_ok up to and past the line-length limit.
static int h_longresp(int argc, char **argv, char *resp, size_t resp_max) {
	uint32_t n;
	if (argc < 2 || mon_parse_dec_u32(argv[1], &n) != 0 || n >= resp_max) {
		return MONITOR_ERR_BADARG;
	}
	memset(resp, 'x', n);
	resp[n] = '\0';
	return 0;
}

static void test_basic(void) {
	fake_set_tick(1234);
	expect_cmd("ping", ">1 ping\n", "<1 OK monitor 1 testmon\n");
	fake_set_tick(1234);
	expect_cmd("info", ">2 info\n", "<2 OK up=1234 can=2 mon=" MONITOR_VERSION "\n");
	expect_cmd("badcmd", ">3 frobnicate\n", "<3 ERR 1 badcmd\n");
	expect_cmd("badcmd-family", ">4 can wobble\n", "<4 ERR 1 badcmd\n");
	expect_cmd("badarg-argcount", ">5 i2c rd 48\n", "<5 ERR 2 badarg\n");
	expect_cmd("nosup-weak-default", ">6 spi xfer imu AABB\n", "<6 ERR 7 nosup\n");
	expect_cmd("seq-only", ">7\n", "<7 ERR 1 badcmd\n");
}

static void test_i2c(void) {
	expect_cmd("i2c scan", ">1 i2c scan\n", "<1 OK 48 50\n");
	expect_cmd("i2c rd", ">2 i2c rd 48 2\n", "<2 OK 0642\n");
	expect_cmd("i2c wr", ">3 i2c wr 50 00AABB\n", "<3 OK\n");
	expect_cmd("i2c wrrd", ">4 i2c wrrd 50 00 2\n", "<4 OK A0A1\n");
	expect_cmd("i2c rd nack", ">5 i2c rd 60 2\n", "<5 ERR 5 nack\n");
	expect_cmd("i2c rd bad-n", ">6 i2c rd 48 0\n", "<6 ERR 2 badarg\n");

	// The write half reaches the shim: every byte of `wr`, and `wrrd`'s register pointer,
	// which the 0x50 fake reads from (offset 0x10 reads B0 B1).
	size_t wl = 0;
	const uint8_t *w;
	expect_cmd("i2c wr sends", ">7 i2c wr 50 10AABB\n", "<7 OK\n");
	w = fake_i2c_last_wr(&wl);
	check_int("i2c wr length", (long)wl, 3);
	check_int("i2c wr bytes", wl == 3 && w[0] == 0x10 && w[1] == 0xAA && w[2] == 0xBB, 1);
	expect_cmd("i2c wrrd register pointer", ">8 i2c wrrd 50 10 2\n", "<8 OK B0B1\n");
	w = fake_i2c_last_wr(&wl);
	check_int("i2c wrrd write half", wl == 1 && w[0] == 0x10, 1);

	// SPEC 5.3: a probe answers 0 or NACK; anything else means the bus could not be probed,
	// and the scan says so instead of answering OK with the addresses seen so far.
	reset_all();
	fake_i2c_set_probe_error(0x30, MONITOR_ERR_BUSERR);
	fake_feed(">9 i2c scan\n");
	run();
	check("i2c scan probe buserr", fake_tx(), "<9 ERR 4 buserr\n");
	reset_all();
	fake_i2c_set_probe_error(0x08, MONITOR_ERR_TIMEOUT);
	fake_feed(">10 i2c scan\n");
	run();
	check("i2c scan probe timeout", fake_tx(), "<10 ERR 3 timeout\n");
	// Positive control: the same fault at an address past the sweep leaves the scan OK.
	reset_all();
	fake_i2c_set_probe_error(0x78, MONITOR_ERR_BUSERR);
	fake_feed(">11 i2c scan\n");
	run();
	check("i2c scan probe fault outside the sweep", fake_tx(), "<11 OK 48 50\n");
}

static void test_gpio_adc(void) {
	expect_cmd("gpio set", ">1 gpio set led 1\n", "<1 OK\n");
	expect_cmd("gpio get", ">2 gpio get led\n", "<2 OK 0\n");   // fresh state after reset
	expect_cmd("gpio bad name", ">3 gpio get nope\n", "<3 ERR 2 badarg\n");
	expect_cmd("gpio bad level", ">4 gpio set led 2\n", "<4 ERR 2 badarg\n");
	expect_cmd("adc read", ">5 adc read vref\n", "<5 OK raw=2048 mv=3300\n");
	expect_cmd("adc bad name", ">6 adc read nope\n", "<6 ERR 2 badarg\n");
	expect_cmd("adc negative raw, no mv", ">7 adc read neg\n", "<7 OK raw=-5\n");
	expect_cmd("adc INT32_MIN raw", ">8 adc read min\n", "<8 OK raw=-2147483648 mv=-1\n");

	reset_all();
	fake_feed(">9 gpio set led 1\n>10 gpio get led\n");
	run();
	check("gpio get after set 1", fake_tx(), "<9 OK\n<10 OK 1\n");
}

static void test_can_cmds(void) {
	reset_all();
	fake_feed(">1 can tx 100 DEADBEEF\n");
	run();
	check("can tx ok", fake_tx(), "<1 OK\n");
	const mon_can_frame_t *tx = fake_can_last_tx();
	check_int("can tx id", tx ? (long)tx->id : -1, 0x100);
	check_int("can tx dlc", tx ? (long)tx->dlc : -1, 4);
	check_int("can tx rtr", tx ? (long)tx->rtr : -1, 0);
	check_int("can tx byte0", tx ? (long)tx->data[0] : -1, 0xDE);

	reset_all();
	fake_feed(">2 can tx 1A3 4 r\n");
	run();
	check("can tx rtr", fake_tx(), "<2 OK\n");
	tx = fake_can_last_tx();
	check_int("can tx rtr flag", tx ? (long)tx->rtr : -1, 1);
	check_int("can tx rtr dlc", tx ? (long)tx->dlc : -1, 4);

	expect_cmd("can tx badarg", ">3 can tx\n", "<3 ERR 2 badarg\n");
	expect_cmd("can tx bad hex", ">4 can tx 100 ZZ\n", "<4 ERR 2 badarg\n");
	expect_cmd("can tx zero-len", ">5 can tx 100 -\n", "<5 OK\n");
	expect_cmd("can stat", ">6 can stat\n", "<6 OK rx=10 tx=3 err=0 state=active\n");

	// A shim that answers 0 with a NULL state must not reach the response's %s: the
	// contract only says "state = current", so NULL is a value it permits.
	reset_all();
	fake_can_stat_set_mode(FAKE_STAT_NULL_STATE);
	fake_feed(">7 can stat\n");
	run();
	check("can stat null state", fake_tx(), "<7 OK rx=0 tx=0 err=0 state=active\n");
	fake_can_stat_set_mode(0);
}

static void test_registered(void) {
	expect_cmd("registered cmd", ">1 sensor cal\n", "<1 OK cal ok\n");
	expect_cmd("registered badarg", ">2 sensor bogus\n", "<2 ERR 2 badarg\n");
}

static void test_tokenizer(void) {
	expect_cmd("extra spaces", ">1   ping\n", "<1 OK monitor 1 testmon\n");
	expect_cmd("trailing spaces", ">2 ping  \n", "<2 OK monitor 1 testmon\n");
	expect_cmd("ignore non-cmd", "hello world\n", "");
	expect_cmd("ignore non-cmd with a seq", "x1 ping\n", "");
	expect_cmd("crlf tolerated", ">3 ping\r\n", "<3 OK monitor 1 testmon\n");
}

static void test_overflow(void) {
	char line[400];
	// Over-length line that starts with a parseable seq: expect ERR 8 overflow.
	int n = snprintf(line, sizeof line, ">42 ");
	memset(line + n, 'A', 320);
	line[n + 320] = '\n';
	line[n + 321] = '\0';
	reset_all();
	fake_feed(line);
	run();
	check("overflow with seq", fake_tx(), "<42 ERR 8 overflow\n");

	// Over-length line not starting with '>': silent.
	memset(line, 'A', 320);
	line[320] = '\n';
	line[321] = '\0';
	reset_all();
	fake_feed(line);
	run();
	check("overflow no seq silent", fake_tx(), "");

	// Over-length line whose seq parses but is out of the 1..65535 range: also silent.
	// recover_seq has its own range check, separate from process_line's.
	n = snprintf(line, sizeof line, ">4294967295 ");
	memset(line + n, 'A', 320);
	line[n + 320] = '\n';
	line[n + 321] = '\0';
	reset_all();
	fake_feed(line);
	run();
	check("overflow out-of-range seq silent", fake_tx(), "");
}

static void push_frame(uint32_t id, uint8_t dlc, const uint8_t *data,
					   bool ext, bool rtr, uint32_t tick) {
	mon_can_frame_t f;
	memset(&f, 0, sizeof f);
	f.id = id;
	f.dlc = dlc;
	f.ext = ext;
	f.rtr = rtr;
	f.tick_ms = tick;
	if (data && !rtr) {
		memcpy(f.data, data, dlc);
	}
	fake_can_push(&f);
}

static void test_can_events(void) {
	// Normalize the filter to "all" before pushing frames.
	reset_all();
	fake_feed(">1 can filter all\n");
	run();

	fake_tx_reset();
	const uint8_t d4[4] = {0x00, 0x00, 0x00, 0x01};
	push_frame(0x100, 4, d4, false, false, 50);
	monitor_poll();
	check("can event normal", fake_tx(), "!can 50 - 100 00000001\n");

	fake_tx_reset();
	const uint8_t d1[1] = {0xAA};
	push_frame(0x1ABCDE, 1, d1, true, false, 7);
	monitor_poll();
	check("can event ext", fake_tx(), "!can 7 x 1ABCDE AA\n");

	fake_tx_reset();
	push_frame(0x200, 3, NULL, false, true, 9);
	monitor_poll();
	check("can event rtr", fake_tx(), "!can 9 r 200 3\n");

	fake_tx_reset();
	push_frame(0x55, 0, NULL, false, false, 1);
	monitor_poll();
	check("can event zero-len", fake_tx(), "!can 1 - 55 -\n");
}

static void test_can_filter(void) {
	reset_all();
	fake_feed(">1 can filter 100 700\n");
	run();
	check("can filter set", fake_tx(), "<1 OK\n");

	fake_tx_reset();
	const uint8_t d1[1] = {0x07};
	push_frame(0x100, 1, d1, false, false, 3);   // (100 & 700)==(100 & 700): pass
	const uint8_t d2[1] = {0x09};
	push_frame(0x200, 1, d2, false, false, 4);   // (200 & 700)!=(100 & 700): drop
	monitor_poll();
	check("can filter mask", fake_tx(), "!can 3 - 100 07\n");

	reset_all();
	fake_feed(">1 can filter none\n");
	run();
	fake_tx_reset();
	push_frame(0x100, 1, d1, false, false, 3);
	push_frame(0x100, 1, d1, true, false, 4);
	monitor_poll();
	check("can filter none", fake_tx(), "");

	// SPEC 2.4: `x` passes only extended frames, a plain filter only standard ones, with
	// the same id/mask match on each.
	reset_all();
	fake_feed(">1 can filter 100 7FF x\n");
	run();
	fake_tx_reset();
	push_frame(0x100, 1, d1, false, false, 1);   // standard: dropped
	push_frame(0x100, 1, d1, true, false, 2);    // extended, id matches: passes
	push_frame(0x101, 1, d1, true, false, 3);    // extended, id differs: dropped
	monitor_poll();
	check("can filter x extended only", fake_tx(), "!can 2 x 100 07\n");

	reset_all();
	fake_feed(">1 can filter 100 7FF\n");
	run();
	fake_tx_reset();
	push_frame(0x100, 1, d1, true, false, 1);    // extended: dropped
	push_frame(0x100, 1, d1, false, false, 2);   // standard: passes
	monitor_poll();
	check("can filter plain standard only", fake_tx(), "!can 2 - 100 07\n");

	// `all` still passes both kinds.
	reset_all();
	fake_feed(">1 can filter all\n");
	run();
	fake_tx_reset();
	push_frame(0x100, 1, d1, true, false, 1);
	push_frame(0x100, 1, d1, false, false, 2);
	monitor_poll();
	check("can filter all both kinds", fake_tx(), "!can 1 x 100 07\n!can 2 - 100 07\n");
}

// --- multi-bus CAN (SPEC 2.4 bus digit, built with MON_CAN_BUSES=2) -------------------

static void push_frame_bus(uint8_t bus, uint32_t id, uint32_t tick) {
	mon_can_frame_t f;
	memset(&f, 0, sizeof f);
	f.bus = bus;
	f.id = id;
	f.dlc = 1;
	f.data[0] = 0x5A;
	f.tick_ms = tick;
	fake_can_push(&f);
}

static void test_can_buses(void) {
	reset_all();
	fake_feed(">1 can filter all\n>2 can2 filter all\n");
	run();

	// Dispatch: the family token carries the bus; bus 1 has two spellings.
	fake_tx_reset();
	fake_feed(">1 can2 tx 610 AABB\n");
	run();
	check("can2 tx ok", fake_tx(), "<1 OK\n");
	const mon_can_frame_t *tx = fake_can_last_tx();
	check_int("can2 tx bus", tx ? (long)tx->bus : -1, 2);
	check_int("can2 tx id", tx ? (long)tx->id : -1, 0x610);
	fake_tx_reset();
	fake_feed(">2 can1 tx 100 -\n");
	run();
	check("can1 tx ok", fake_tx(), "<2 OK\n");
	tx = fake_can_last_tx();
	check_int("can1 tx bus", tx ? (long)tx->bus : -1, 1);
	fake_tx_reset();
	fake_feed(">3 can tx 100 -\n");
	run();
	tx = fake_can_last_tx();
	check_int("bare can tx bus", tx ? (long)tx->bus : -1, 1);

	// Range: 0 and above MON_CAN_BUSES are badarg (the family matched, the digit did not);
	// anything that is not "can" plus one digit is not the family at all.
	expect_cmd("can0 tx badarg", ">4 can0 tx 100 -\n", "<4 ERR 2 badarg\n");
	expect_cmd("can3 tx badarg", ">5 can3 tx 100 -\n", "<5 ERR 2 badarg\n");
	expect_cmd("can9 stat badarg", ">6 can9 stat\n", "<6 ERR 2 badarg\n");
	expect_cmd("can0 filter badarg", ">7 can0 filter all\n", "<7 ERR 2 badarg\n");
	expect_cmd("can2 unknown sub", ">8 can2 wobble\n", "<8 ERR 1 badcmd\n");
	expect_cmd("can22 not a family", ">9 can22 tx 100 -\n", "<9 ERR 1 badcmd\n");
	expect_cmd("canx not a family", ">10 canx tx 100 -\n", "<10 ERR 1 badcmd\n");
	expect_cmd("can2x not a family", ">11 can2x tx 100 -\n", "<11 ERR 1 badcmd\n");

	// Per-bus stat reaches the right shim argument.
	expect_cmd("can stat bus 1", ">12 can stat\n", "<12 OK rx=10 tx=3 err=0 state=active\n");
	expect_cmd("can1 stat", ">13 can1 stat\n", "<13 OK rx=10 tx=3 err=0 state=active\n");
	expect_cmd("can2 stat", ">14 can2 stat\n", "<14 OK rx=20 tx=5 err=1 state=passive\n");

	// Event naming: bus 1 unmarked, bus 2 marked, 0 reads as 1, 3 is dropped with a notice
	// and does not stall the drain behind it.
	fake_tx_reset();
	push_frame_bus(1, 0x100, 5);
	push_frame_bus(2, 0x610, 6);
	push_frame_bus(0, 0x101, 7);
	push_frame_bus(3, 0x102, 8);
	push_frame_bus(2, 0x611, 9);
	monitor_poll();
	check("events per bus", fake_tx(),
		  "!can 5 - 100 5A\n!can2 6 - 610 5A\n!can 7 - 101 5A\n!e can bus 3 dropped\n"
		  "!can2 9 - 611 5A\n");

	// The notice is latched: later stray frames, on any bus, are dropped quietly.
	fake_tx_reset();
	push_frame_bus(3, 0x103, 10);
	push_frame_bus(200, 0x104, 11);
	push_frame_bus(1, 0x105, 12);
	monitor_poll();
	check("stray bus notice latched", fake_tx(), "!can 12 - 105 5A\n");

	// Filters are per bus: none on 2 leaves 1 flowing, and the reverse.
	fake_feed(">15 can2 filter none\n");
	run();
	fake_tx_reset();
	push_frame_bus(1, 0x100, 1);
	push_frame_bus(2, 0x610, 2);
	monitor_poll();
	check("bus 2 filtered, bus 1 not", fake_tx(), "!can 1 - 100 5A\n");
	fake_feed(">16 can filter none\n>17 can2 filter all\n");
	run();
	fake_tx_reset();
	push_frame_bus(1, 0x100, 1);
	push_frame_bus(2, 0x610, 2);
	monitor_poll();
	check("bus 1 filtered, bus 2 not", fake_tx(), "!can2 2 - 610 5A\n");

	// A mask filter on bus 2 matches on bus 2 only.
	fake_feed(">18 can2 filter 600 700\n>19 can filter all\n");
	run();
	fake_tx_reset();
	push_frame_bus(2, 0x610, 1);   // (610 & 700) == (600 & 700): pass
	push_frame_bus(2, 0x700, 2);   // drop
	push_frame_bus(1, 0x700, 3);   // bus 1 is "all": pass
	monitor_poll();
	check("mask on bus 2 only", fake_tx(), "!can2 1 - 610 5A\n!can 3 - 700 5A\n");

	// Leave both buses on "all" for the tests that follow (filters survive monitor_init).
	fake_feed(">20 can2 filter all\n");
	run();

	// monitor_init re-arms the notice.
	reset_all();
	push_frame_bus(200, 0x104, 13);
	monitor_poll();
	check("stray bus notice re-armed by init", fake_tx(), "!e can bus 200 dropped\n");
}

static void test_plot(void) {
	// Three s2 fields: negative value FC01, plus 0200 and 4000. Little-endian input.
	reset_all();
	fake_set_tick(0);
	mon_plot_def_t d0 = {.sid = '0', .body = "ax:s2 ay:s2 az:s2"};
	const uint8_t data0[6] = {0x01, 0xFC, 0x00, 0x02, 0x00, 0x40};
	int rc = monitor_plot(&d0, 0x12D687, data0, sizeof data0);
	check_int("plot s2 rc", rc, 0);
	check("plot s2", fake_tx(),
		  "!pd 0 ax:s2 ay:s2 az:s2\n!ps 0 12D687 FC01,0200,4000\n");

	// f4 bit pattern: IEEE754 1.0 -> 0x3F800000.
	reset_all();
	fake_set_tick(0);
	mon_plot_def_t d1 = {.sid = '1', .body = "v:f4"};
	float one = 1.0f;
	uint8_t dataf[4];
	memcpy(dataf, &one, 4);   // little-endian struct bytes on the host
	rc = monitor_plot(&d1, 0x10, dataf, sizeof dataf);
	check_int("plot f4 rc", rc, 0);
	check("plot f4", fake_tx(), "!pd 1 v:f4\n!ps 1 10 3F800000\n");

	// Length mismatch is rejected and rolled back (no !pd emitted).
	reset_all();
	fake_set_tick(0);
	mon_plot_def_t d2 = {.sid = '2', .body = "a:s2"};
	const uint8_t bad[3] = {0, 0, 0};
	rc = monitor_plot(&d2, 0, bad, sizeof bad);
	check_int("plot len mismatch rc", rc, MONITOR_ERR_BADARG);
	check("plot len mismatch says why", fake_tx(), "!e plot 2 badarg len\n");
	// Once per sid: the application calls this every cycle.
	fake_tx_reset();
	rc = monitor_plot(&d2, 0, bad, sizeof bad);
	check_int("plot len mismatch again rc", rc, MONITOR_ERR_BADARG);
	check("plot len mismatch reported once", fake_tx(), "");
	// A later valid call for the same sid still registers it (the rollback left no trace).
	const uint8_t good2[2] = {0, 1};
	rc = monitor_plot(&d2, 5, good2, sizeof good2);
	check_int("plot after rejection rc", rc, 0);
	check("plot after rejection", fake_tx(), "!pd 2 a:s2\n!ps 2 5 0100\n");

	// Bad definition is rejected.
	reset_all();
	mon_plot_def_t d3 = {.sid = '3', .body = "a:z9"};
	const uint8_t two[2] = {0, 0};
	rc = monitor_plot(&d3, 0, two, sizeof two);
	check_int("plot bad def rc", rc, MONITOR_ERR_BADARG);
	check("plot bad def says why", fake_tx(), "!e plot 3 badarg def\n");

	// A field name reused as a bit-lane name is a bad definition: one namespace per stream.
	reset_all();
	mon_plot_def_t d6 = {.sid = '6', .body = "vbat:u2 io:u1:/vbat,relay"};
	const uint8_t three[3] = {0, 0, 0};
	rc = monitor_plot(&d6, 0, three, sizeof three);
	check_int("plot dup name rc", rc, MONITOR_ERR_BADARG);
	check("plot dup name says why", fake_tx(), "!e plot 6 badarg def\n");

	// Re-registering a sid with a different body.
	reset_all();
	fake_set_tick(0);
	mon_plot_def_t d7 = {.sid = '7', .body = "a:u1"};
	mon_plot_def_t d7b = {.sid = '7', .body = "b:u1"};
	uint8_t one_byte = 1;
	rc = monitor_plot(&d7, 0, &one_byte, 1);
	check_int("plot body first rc", rc, 0);
	fake_tx_reset();
	rc = monitor_plot(&d7b, 0, &one_byte, 1);
	check_int("plot body mismatch rc", rc, MONITOR_ERR_BADARG);
	check("plot body mismatch says why", fake_tx(), "!e plot 7 badarg body\n");

	// Enum/bits metadata is validated at registration and carried verbatim into the
	// emitted !pd line.
	reset_all();
	mon_plot_def_t de = {.sid = '4', .body = "state:u1:=0=IDLE,1=ARMED"};
	uint8_t es = 1;
	int rce = monitor_plot(&de, 0x20, &es, sizeof es);
	check_int("plot enum rc", rce, 0);
	check("plot enum", fake_tx(), "!pd 4 state:u1:=0=IDLE,1=ARMED\n!ps 4 20 01\n");

	reset_all();
	mon_plot_def_t db = {.sid = '5', .body = "gpio:u1:/led,irq,pwm_en"};
	uint8_t bs = 0x05;
	int rcb = monitor_plot(&db, 0x21, &bs, sizeof bs);
	check_int("plot bits rc", rcb, 0);
	check("plot bits", fake_tx(), "!pd 5 gpio:u1:/led,irq,pwm_en\n!ps 5 21 05\n");
}

static void test_plot_rebroadcast(void) {
	reset_all();
	fake_set_tick(0);
	mon_plot_def_t d = {.sid = '3', .body = "a:u2"};
	const uint8_t data[2] = {0x34, 0x12};   // little-endian 0x1234 -> BE 1234
	monitor_plot(&d, 0, data, sizeof data);
	check("plot initial", fake_tx(), "!pd 3 a:u2\n!ps 3 0 1234\n");

	// Advancing the fake clock past 5 s makes monitor_poll re-emit the definition.
	fake_tx_reset();
	fake_set_tick(5000);
	monitor_poll();
	check("plot 5s rebroadcast", fake_tx(), "!pd 3 a:u2\n");

	// The body is cached by pointer, so an application that rewrites its static buffer in
	// place changes what is rebroadcast. One too long for a line is not sent at all, rather
	// than as a truncated definition with no LF.
	reset_all();
	fake_set_tick(0);
	static char body[300] = "a:u1";
	mon_plot_def_t dm = {.sid = '4', .body = body};
	uint8_t one = 1;
	monitor_plot(&dm, 0, &one, 1);
	memset(body, 'b', 260);
	body[260] = '\0';
	fake_tx_reset();
	fake_set_tick(5000);
	monitor_poll();
	check("plot over-long rebroadcast not sent", fake_tx(), "");
}

// --- parser overflow rejection -------------------------------------------------------

static void test_parser_overflow(void) {
	// Hex address that would silently wrap to 0x48 (a valid, present address) without
	// the overflow guard in mon_parse_hex_u32. With the guard the parse itself fails,
	// so cmd_i2c_rd reports badarg rather than treating it as address 0x48.
	expect_cmd("hex overflow rejected", ">1 i2c rd 100000048 2\n", "<1 ERR 2 badarg\n");

	// Decimal seq that would silently wrap to 1 (2^32 + 1) without the overflow guard
	// in mon_parse_dec_u32. With the guard the seq parse fails, so process_line stays
	// silent rather than accepting the wrapped value as a valid seq.
	expect_cmd("seq overflow silent", ">4294967297 ping\n", "");
}

// --- exact line-length boundary (SPEC 2.1: 255 content bytes + LF = 256 wire bytes) --

static void test_line_length_boundary(void) {
	char line[400];

	// 254 content bytes ('>1 ping' followed by padding spaces): well under the limit.
	int n = snprintf(line, sizeof line, ">1 ping");
	memset(line + n, ' ', (size_t)(254 - n));
	line[254] = '\n';
	line[255] = '\0';
	reset_all();
	fake_feed(line);
	run();
	check("254 content bytes accepted", fake_tx(), "<1 OK monitor 1 testmon\n");

	// 255 content bytes: exactly at the limit, still accepted (no overflow).
	n = snprintf(line, sizeof line, ">1 ping");
	memset(line + n, ' ', (size_t)(255 - n));
	line[255] = '\n';
	line[256] = '\0';
	reset_all();
	fake_feed(line);
	run();
	check("255 content bytes accepted", fake_tx(), "<1 OK monitor 1 testmon\n");

	// 256 content bytes: one over the limit, discarded with ERR 8 overflow.
	n = snprintf(line, sizeof line, ">1 ping");
	memset(line + n, ' ', (size_t)(256 - n));
	line[256] = '\n';
	line[257] = '\0';
	reset_all();
	fake_feed(line);
	run();
	check("256 content bytes overflow", fake_tx(), "<1 ERR 8 overflow\n");
}

// --- monitor_eventf: normal formatting and the truncation branch --------------------

static void test_eventf(void) {
	reset_all();
	monitor_eventf("hello %d", 42);
	check("eventf normal", fake_tx(), "!hello 42\n");

	// One 300-char token has no space to cut at: the line is dropped whole, never sent as a
	// cut token, and the notice says so with no type to quote.
	reset_all();
	char big[400];
	memset(big, 'x', sizeof big);
	big[300] = '\0';
	monitor_eventf("%s", big);
	check("eventf one long token dropped", fake_tx(), "!e event ? overflow\n");
}

// --- over-long events: cut on a token boundary, then a notice (SPEC 2.3) ---------------

// "!p 4000000000 cell00=1000 ... cell18=1018" is 245 bytes; `tail` follows one space later.
static void build_cells(char *out, size_t max, const char *tail) {
	int n = snprintf(out, max, "p 4000000000");
	for (int i = 0; i < 19; i++) {
		n += snprintf(out + n, max - (size_t)n, " cell%02d=%d", i, 1000 + i);
	}
	snprintf(out + n, max - (size_t)n, " %s", tail);
}

static void test_event_overflow_cut(void) {
	char body[400], want[440];

	// A 20-cell pack: the last pair would be cut mid-number and stored as a wrong value
	// (current_ma=12). The whole pair goes instead, and the notice names the event type.
	reset_all();
	build_cells(body, sizeof body, "current_ma=123456");
	monitor_eventf("%s", body);
	build_cells(want + 1, sizeof want - 1, "");
	want[0] = '!';
	size_t wl = strlen(want) - 1;   // drop the trailing space build_cells left
	snprintf(want + wl, sizeof want - wl, "\n!e event p overflow\n");
	check("eventf cut at the last space", fake_tx(), want);
	check_int("eventf cut line fits", (long)(strchr(fake_tx(), '\n') - fake_tx()) <= 255, 1);

	// Exactly 255 content bytes is not an overflow: no cut, no notice.
	reset_all();
	memset(body, 'y', 254);
	body[0] = 'q';
	body[1] = ' ';
	body[254] = '\0';
	monitor_eventf("%s", body);
	snprintf(want, sizeof want, "!%s\n", body);
	check("eventf 255 bytes sent whole", fake_tx(), want);

	// The limit falls exactly on a token boundary (byte 256 is a space): the 255 bytes before
	// it are whole tokens and all of them go out. Needs the byte past the limit to be visible.
	reset_all();
	memset(body, 'y', 254);
	body[0] = 'q';
	body[1] = ' ';
	snprintf(body + 254, sizeof body - 254, " zz");
	monitor_eventf("%s", body);
	body[254] = '\0';
	snprintf(want, sizeof want, "!%s\n!e event q overflow\n", body);
	check("eventf cut exactly at the limit", fake_tx(), want);

	// A run of spaces before the cut leaves no trailing space on the line.
	reset_all();
	memset(body, 'y', 300);
	memcpy(body, "q a    ", 7);
	body[300] = '\0';
	monitor_eventf("%s", body);
	check("eventf cut trims the space run", fake_tx(), "!q a\n!e event q overflow\n");

	// A cut that keeps only the type is a bare header the host decodes as nothing: only
	// the notice goes out.
	reset_all();
	memset(body, 'y', 300);
	memcpy(body, "q    ", 5);
	body[300] = '\0';
	monitor_eventf("%s", body);
	check("eventf cut to the bare type not sent", fake_tx(), "!e event q overflow\n");

	// Only a type of exactly `m` has an @tick header: `mode @7` keeps @7 as its text.
	reset_all();
	memset(body, 'y', 300);
	memcpy(body, "mode @7 ", 8);
	body[300] = '\0';
	monitor_eventf("%s", body);
	check("eventf type starting with m keeps its @7", fake_tx(), "!mode @7\n!e event mode overflow\n");

	// A `p` keeps its tick when its first pair does not fit, as INTEGRATION.md documents.
	reset_all();
	memset(body, '1', 300);
	memcpy(body, "p 5 v=", 6);
	body[300] = '\0';
	monitor_eventf("%s", body);
	check("eventf p cut to its tick", fake_tx(), "!p 5\n!e event p overflow\n");

	// The type is quoted up to 16 chars; at 17 it reads "?".
	reset_all();
	memset(body, 'w', 300);
	body[16] = ' ';
	body[18] = ' ';
	body[300] = '\0';
	monitor_eventf("%s", body);
	check("eventf 16-char type quoted", fake_tx(),
		  "!wwwwwwwwwwwwwwww w\n!e event wwwwwwwwwwwwwwww overflow\n");
	reset_all();
	memset(body, 'w', 300);
	body[17] = ' ';
	body[19] = ' ';
	body[300] = '\0';
	monitor_eventf("%s", body);
	check("eventf 17-char type not quoted", fake_tx(), "!wwwwwwwwwwwwwwwww w\n!e event ? overflow\n");

	// Markers go through the same rule: free text, often built at runtime.
	reset_all();
	fake_set_tick(7);
	char text[300];
	memset(text, 'm', 290);
	memcpy(text, "calibration ", 12);
	text[290] = '\0';
	check_int("mark overflow rc", monitor_mark(text), 0);
	check("mark overflow cut and noticed", fake_tx(),
		  "!m @7 calibration\n!e event m overflow\n");

	// A marker whose text is one over-long token would keep only "!m @7": notice only.
	reset_all();
	fake_set_tick(7);
	memset(text, 'm', 290);
	text[290] = '\0';
	check_int("mark one token rc", monitor_mark(text), 0);
	check("mark cut to the bare tick not sent", fake_tx(), "!e event m overflow\n");

	// The @tick is skipped only when it is one: "@7x" is marker text and is kept, and a
	// non-marker's second token is kept whatever it looks like.
	reset_all();
	memset(body, 'y', 300);
	memcpy(body, "m @7x ", 6);
	body[300] = '\0';
	monitor_eventf("%s", body);
	check("eventf marker @7x is text", fake_tx(), "!m @7x\n!e event m overflow\n");
	reset_all();
	memset(body, 'y', 300);
	memcpy(body, "m @ ", 4);
	body[300] = '\0';
	monitor_eventf("%s", body);
	check("eventf marker lone @ is text", fake_tx(), "!m @\n!e event m overflow\n");
	reset_all();
	memset(body, 'y', 300);
	memcpy(body, "p @7 ", 5);
	body[300] = '\0';
	monitor_eventf("%s", body);
	check("eventf non-marker @7 kept", fake_tx(), "!p @7\n!e event p overflow\n");

	// A clockless marker has no tick to skip: its first word is kept.
	reset_all();
	monitor_init(&g_port_noclock);
	memset(text, 'm', 290);
	memcpy(text, "cal ", 4);
	text[290] = '\0';
	check_int("clockless mark rc", monitor_mark(text), 0);
	check("clockless mark cut keeps its word", fake_tx(), "!m cal\n!e event m overflow\n");
	monitor_init(&g_port);
}

// --- over-long event episodes: one notice per run of cuts, the count when it ends -------

// A 300-byte event of `type` whose first token past the type survives the cut: "!<type> a".
static void long_event(const char *type) {
	char body[320];
	int n = snprintf(body, sizeof body, "%s a ", type);
	memset(body + n, 'y', 300 - (size_t)n);
	body[300] = '\0';
	monitor_eventf("%s", body);
}

static void test_overflow_episode(void) {
	reset_all();
	fake_set_tick(100);
	long_event("p");
	long_event("p");
	long_event("p");
	check("episode announced once", fake_tx(), "!p a\n!e event p overflow\n!p a\n!p a\n");

	// A whole event of the episode's type ends it, the count first.
	fake_tx_reset();
	monitor_eventf("p 5 v=1");
	check("whole event ends episode with count", fake_tx(),
		  "!e event p overflow cut=3\n!p 5 v=1\n");
	fake_tx_reset();
	long_event("p");
	check("next cut opens a new episode", fake_tx(), "!p a\n!e event p overflow\n");

	// A whole event of another type leaves it open; a cut of another type ends it.
	fake_tx_reset();
	monitor_eventf("q 1");
	check("other type whole leaves episode open", fake_tx(), "!q 1\n");
	fake_tx_reset();
	long_event("m");
	check("other type cut ends episode", fake_tx(),
		  "!e event p overflow cut=1\n!m a\n!e event m overflow\n");

	// A cut that keeps nothing still counts in the episode, and sends nothing on its own.
	fake_tx_reset();
	char text[300];
	memset(text, 'm', 290);
	text[290] = '\0';
	monitor_mark(text);
	check("empty cut inside episode silent", fake_tx(), "");

	// A second with no cut ends it; one millisecond less does not.
	fake_tx_reset();
	fake_set_tick(100 + 999);
	monitor_poll();
	check("episode open before the quiet second", fake_tx(), "");
	fake_set_tick(100 + 1000);
	monitor_poll();
	check("quiet second ends episode", fake_tx(), "!e event m overflow cut=2\n");
	fake_tx_reset();
	monitor_poll();
	monitor_eventf("m @1 x");
	check("ended episode sends no second count", fake_tx(), "!m @1 x\n");

	// A clockless port counts polls instead.
	reset_all();
	monitor_init(&g_port_noclock);
	long_event("p");
	fake_tx_reset();
	for (int i = 0; i < 1999; i++) {
		monitor_poll();
	}
	check("clockless episode open before 2000 polls", fake_tx(), "");
	monitor_poll();
	check("clockless episode ends at 2000 polls", fake_tx(), "!e event p overflow cut=1\n");
	// The next episode counts its own polls from its own cut.
	long_event("p");
	fake_tx_reset();
	for (int i = 0; i < 1999; i++) {
		monitor_poll();
	}
	check("second clockless episode counts from its cut", fake_tx(), "");
	monitor_poll();
	check("second clockless episode ends", fake_tx(), "!e event p overflow cut=1\n");
	monitor_init(&g_port);

	// The type is compared as it goes on the wire: two types that sanitize alike are one.
	reset_all();
	long_event("a\x01");
	long_event("a\x02");
	check("sanitized types share an episode", fake_tx(), "!a. a\n!e event a. overflow\n!a. a\n");

	// monitor_init drops an open episode: nothing ends it afterwards.
	reset_all();
	long_event("p");
	monitor_init(&g_port);
	fake_tx_reset();
	monitor_eventf("p 1 v=1");
	check("init drops the episode", fake_tx(), "!p 1 v=1\n");
}

// Every whole event ends an episode of its type (SPEC 2.3), including the lines the monitor
// builds itself: !can from the RX drain, the unknown-bus !e notice, !pd and !ps.
static void test_overflow_episode_direct(void) {
	reset_all();
	fake_feed(">1 can filter all\n>2 can2 filter all\n");
	run();
	fake_set_tick(100);

	fake_tx_reset();
	long_event("can");
	push_frame_bus(2, 0x123, 7);
	monitor_poll();
	check("can2 frame leaves a can episode open", fake_tx(),
		  "!can a\n!e event can overflow\n!can2 7 - 123 5A\n");
	fake_tx_reset();
	push_frame(0x123, 0, NULL, false, false, 9);
	monitor_poll();
	check("drained can frame ends a can episode", fake_tx(),
		  "!e event can overflow cut=1\n!can 9 - 123 -\n");

	fake_tx_reset();
	long_event("e");
	push_frame_bus(3, 0x123, 7);
	monitor_poll();
	check("unknown-bus notice ends an e episode", fake_tx(),
		  "!e a\n!e event e overflow\n!e event e overflow cut=1\n!e can bus 3 dropped\n");

	mon_plot_def_t d = {.sid = '8', .body = "a:u1"};
	uint8_t v = 0x2A;
	fake_tx_reset();
	long_event("pd");
	monitor_plot(&d, 0x10, &v, 1);
	check("!pd ends a pd episode", fake_tx(),
		  "!pd a\n!e event pd overflow\n!e event pd overflow cut=1\n!pd 8 a:u1\n!ps 8 10 2A\n");
	fake_tx_reset();
	long_event("ps");
	monitor_plot(&d, 0x11, &v, 1);
	check("!ps ends a ps episode", fake_tx(),
		  "!ps a\n!e event ps overflow\n!e event ps overflow cut=1\n!ps 8 11 2A\n");
}

// --- a handler that keeps the superloop alive by polling (monitor.h: re-entrancy) -------

// `wait <tag>`: polls three times as a blocking handler would, then reports the argv it
// sees afterwards, which must still be its own.
static int h_wait(int argc, char **argv, char *resp, size_t resp_max) {
	if (argc > 1 && strcmp(argv[1], "drop") == 0) {
		fake_tx_set_reject(true);
		monitor_eventf("x lost");
		fake_tx_set_reject(false);
	}
	for (int i = 0; i < 3; i++) {
		monitor_poll();
	}
	snprintf(resp, resp_max, "argv=[%s %s]", argv[0], argc > 1 ? argv[1] : "");
	return 0;
}

static void test_nested_poll(void) {
	reset_all();
	fake_feed(">1 can filter all\n");
	run();

	// Pipelined commands behind the polling one: each is answered once, under its own seq,
	// in order, and the outer handler's argv is not rewritten under it.
	reset_all();
	fake_feed(">1 wait abc\n>2 wait xyz\n>3 ping\n");
	run();
	check("nested poll leaves the next command alone", fake_tx(),
		  "<1 OK argv=[wait abc]\n<2 OK argv=[wait xyz]\n<3 OK monitor 1 testmon\n");

	// The nested poll still does its other work: a CAN frame queued before the command is
	// emitted from inside the handler, ahead of its response.
	reset_all();
	push_frame(0x123, 0, NULL, false, false, 9);
	fake_feed(">4 wait can\n");
	monitor_poll();   // assembles and dispatches; the handler's polls drain the frame
	check("nested poll drains CAN", fake_tx(), "!can 9 - 123 -\n<4 OK argv=[wait can]\n");
}

// --- mon_parse_dec_u32 at the 32-bit boundary ------------------------------------------

static void check_dec(const char *s, long want) {
	uint32_t v = 0;
	long got = mon_parse_dec_u32(s, &v) == 0 ? (long)v : -1;
	char label[64];
	snprintf(label, sizeof label, "parse dec [%s]", s);
	check_int(label, got, want);
}

static void test_parse_dec_bounds(void) {
	check_dec("0", 0);
	check_dec("4294967295", 4294967295L);
	check_dec("0004294967295", 4294967295L);
	check_dec("4294967290", 4294967290L);
	check_dec("4294967296", -1);
	check_dec("4294967299", -1);
	check_dec("42949672950", -1);
	check_dec("", -1);
	check_dec("12a", -1);
}

// --- monitor_mark: tick sigil, sanitizing, and the empty-text guard -----------------

static void test_mark(void) {
	reset_all();
	fake_set_tick(12345);
	monitor_mark("calibration start");
	check("mark carries an @tick", fake_tx(), "!m @12345 calibration start\n");

	// Text starting with a bare number keeps its first word: the '@' is what makes the
	// tick unambiguous, so the host cannot mistake "12" for one (SPEC 2.5).
	reset_all();
	fake_set_tick(7);
	monitor_mark("12 cells balanced");
	check("mark keeps a leading number", fake_tx(), "!m @7 12 cells balanced\n");

	// Marker text is free-form and often built at runtime, so an embedded newline must
	// not be able to forge a second protocol line; write_line() flattens it.
	reset_all();
	monitor_mark("two\nlines");
	check("mark cannot forge a line", fake_tx(), "!m @7 two.lines\n");

	// Nothing to say, nothing on the wire.
	reset_all();
	check_int("empty mark rc", monitor_mark(""), MONITOR_ERR_BADARG);
	check("empty mark emits nothing", fake_tx(), "");
	reset_all();
	check_int("null mark rc", monitor_mark(NULL), MONITOR_ERR_BADARG);
	check("null mark emits nothing", fake_tx(), "");

	// A marker the host would file as a plain event is not a marker: refuse it here.
	reset_all();
	check_int("mark whitespace-only badarg", monitor_mark("   "), MONITOR_ERR_BADARG);
	check("mark whitespace-only emits nothing", fake_tx(), "");

	// Blank means U+0020 only (SPEC 2.5, as the host trims): a tab is text. write_line
	// sanitizes it to '.' on the wire, so the marker arrives with "." as its text.
	reset_all();
	fake_set_tick(7);
	check_int("mark tab rc", monitor_mark("\t"), 0);
	check("mark tab is text", fake_tx(), "!m @7 .\n");
	reset_all();
	check_int("mark spaced tab rc", monitor_mark("  \t  "), 0);
	check("mark spaced tab is text", fake_tx(), "!m @7   .  \n");
}

// --- monitor_register: duplicate name and table-full rejection ----------------------

static int h_extra(int argc, char **argv, char *resp, size_t resp_max) {
	(void)argc; (void)argv; (void)resp; (void)resp_max;
	return 0;
}

static void test_registry_limits(void) {
	// "sensor" was already registered once in main(); registering it again must fail.
	check_int("duplicate name rejected", monitor_register("sensor", h_sensor), 0);

	check_int("NULL name rejected", monitor_register(NULL, h_sensor), 0);
	check_int("NULL handler rejected", monitor_register("nofn", NULL), 0);

	// MON_REG_SLOTS is 8; main() already registered seven. Fill the rest.
	static const char *names[] = {"e1"};
	for (size_t i = 0; i < sizeof names / sizeof names[0]; i++) {
		check_int(names[i], monitor_register(names[i], h_extra), 1);
	}
	// The table is now full (8/8): the 9th registration must be rejected.
	check_int("table full rejected", monitor_register("e7", h_extra), 0);
}

// --- tokenizer limit: a >12-token line is rejected, never silently truncated ----------

static void test_token_clamp(void) {
	// seq + 14 words = 15 tokens, well past the 12-token cap: badarg rather than
	// executing a truncated argv.
	expect_cmd("over-12-tokens badarg",
			  ">1 zz a b c d e f g h i j k l m\n",
			  "<1 ERR 2 badarg\n");
	// Exactly 12 tokens (seq + 11 words) still dispatches normally.
	expect_cmd("exactly-12-tokens dispatched",
			  ">2 zz a b c d e f g h i j\n",
			  "<2 ERR 1 badcmd\n");
}

// --- SPEC 2.1 byte validation: NUL and non-7-bit-ASCII bytes are rejected -------------

static void test_bad_bytes(void) {
	// Embedded NUL: without validation the tokenizer would silently truncate at it.
	static const char nul_line[] = ">1 pi\0ng\n";
	reset_all();
	fake_feed_raw(nul_line, sizeof nul_line - 1);
	run();
	check("NUL byte badarg", fake_tx(), "<1 ERR 2 badarg\n");

	// High-bit byte: not 7-bit ASCII.
	expect_cmd("non-ascii badarg", ">2 ping\x80\n", "<2 ERR 2 badarg\n");

	// Bad byte with no parseable seq: stay silent, like other unaddressable garbage.
	expect_cmd("non-ascii no seq silent", ">x pi\x80ng\n", "");

	// Spaces before the seq do not hide it, here or in a line that is accepted.
	expect_cmd("spaces before the seq", ">  3 ping\n", "<3 OK monitor 1 testmon\n");
	expect_cmd("spaces before the seq, bad line", ">  4 ping\x80\n", "<4 ERR 2 badarg\n");
}

// --- CAN drain: dlc>8 clamp must not read past the 8-byte data array ----------------

static void test_can_dlc_clamp(void) {
	reset_all();
	fake_feed(">1 can filter all\n");
	run();
	fake_tx_reset();

	mon_can_frame_t f;
	memset(&f, 0, sizeof f);
	f.id = 0x300;
	f.dlc = 12;   // out-of-spec value; emit_can_event must clamp its data read to 8
	for (int i = 0; i < 8; i++) {
		f.data[i] = (uint8_t)i;
	}
	f.tick_ms = 11;
	fake_can_push(&f);
	monitor_poll();
	check("can dlc clamp", fake_tx(), "!can 11 - 300 0001020304050607\n");

	// RTR path: hardware can report dlc up to 15; it goes out as handed over and the
	// host keeps the frame as a generic event. A data frame carries only its 8 bytes.
	fake_tx_reset();
	push_frame(0x200, 12, NULL, false, true, 21);
	monitor_poll();
	check("can rtr dlc past 8 unclamped", fake_tx(), "!can 21 r 200 12\n");
}

// --- can tx id range: 11-bit standard, 29-bit extended --------------------------------

static void test_can_tx_id_range(void) {
	expect_cmd("can tx std id max", ">1 can tx 7FF -\n", "<1 OK\n");
	expect_cmd("can tx std id over", ">2 can tx 800 -\n", "<2 ERR 2 badarg\n");
	expect_cmd("can tx ext id ok", ">3 can tx 800 - x\n", "<3 OK\n");
	expect_cmd("can tx ext id max", ">4 can tx 1FFFFFFF - x\n", "<4 OK\n");
	expect_cmd("can tx ext id over", ">5 can tx 20000000 - x\n", "<5 ERR 2 badarg\n");
}

// --- TX drop counter: a line uart_write rejects is dropped and counted (SPEC 5.2) ----

static void test_tx_drop_counter(void) {
	reset_all();
	check_int("tx dropped starts 0", (long)monitor_tx_dropped(), 0);

	fake_tx_set_reject(true);
	monitor_eventf("x lost");
	check("rejected line not sent", fake_tx(), "");
	check_int("tx dropped counts reject", (long)monitor_tx_dropped(), 1);

	fake_tx_set_reject(false);
	fake_feed(">2 ping\n");
	run();
	check("tx resumes after reject", fake_tx(), "!e txdrop 1\n<2 OK monitor 1 testmon\n");
	check_int("tx dropped unchanged", (long)monitor_tx_dropped(), 1);

	// `info` carries the count while it is non-zero, before the port's own tokens.
	fake_tx_reset();
	fake_info_set_mode(1);
	fake_set_tick(1234);
	fake_feed(">3 info\n");
	run();
	check("info reports txdrop", fake_tx(),
		  "<3 OK up=1234 can=2 mon=" MONITOR_VERSION " txdrop=1 rst=por fw=1.2.3\n");
	fake_tx_reset();
	monitor_init(&g_port);
	fake_feed(">4 info\n");
	run();
	check("info drops txdrop after init", fake_tx(),
		  "<4 OK up=1234 can=2 mon=" MONITOR_VERSION " rst=por fw=1.2.3\n");
}

// --- "!e txdrop <n>": dropped lines are announced once a line fits (SPEC 2.3) ---------

static void drop_events(int n) {
	fake_tx_set_reject(true);
	for (int i = 0; i < n; i++) {
		monitor_eventf("x lost");
	}
	fake_tx_set_reject(false);
}

static void test_txdrop_notice(void) {
	reset_all();
	fake_set_tick(0xFFFFFE00u);   // the hold time below spans the tick wrap
	run();
	check("no drop, no notice", fake_tx(), "");

	// One notice for the burst, ahead of what the next poll sends.
	drop_events(3);
	fake_feed(">1 ping\n");
	run();
	check("txdrop one per burst", fake_tx(), "!e txdrop 3\n<1 OK monitor 1 testmon\n");
	fake_tx_reset();
	run();
	check("txdrop not repeated", fake_tx(), "");

	// Drops within the hold time wait for its end, then go out as one count.
	drop_events(2);
	run();
	fake_set_tick(0xFFFFFE00u + 999u);
	drop_events(1);
	run();
	check("txdrop held off", fake_tx(), "");
	fake_set_tick(0xFFFFFE00u + 1000u);
	run();
	check("txdrop after the hold", fake_tx(), "!e txdrop 3\n");
	fake_tx_reset();

	// Drops in every hold time double the next one, up to 16 s: a full ring would otherwise
	// lose a line to each notice for ever. The hold after the notice above is already 2 s.
	uint32_t t = 0xFFFFFE00u + 1000u;
	static const uint32_t HOLD[] = {2000, 4000, 8000, 16000, 16000};
	for (size_t i = 0; i < sizeof HOLD / sizeof HOLD[0]; i++) {
		drop_events(1);
		fake_set_tick(t + HOLD[i] - 1u);
		run();
		check("txdrop hold doubled", fake_tx(), "");
		t += HOLD[i];
		fake_set_tick(t);
		run();
		check("txdrop after the doubled hold", fake_tx(), "!e txdrop 1\n");
		fake_tx_reset();
	}

	// A hold time with nothing lost brings it back to 1 s.
	t += 16000;
	fake_set_tick(t);
	run();
	drop_events(1);
	run();
	drop_events(2);
	fake_set_tick(t + 1000u);
	run();
	check("txdrop hold back to 1 s", fake_tx(), "!e txdrop 1\n!e txdrop 2\n");
	reset_all();

	// A notice that does not fit is retried, and is not itself a dropped line.
	fake_tx_set_reject(true);
	monitor_eventf("x lost");
	run();
	run();
	check_int("rejected notice not counted", (long)monitor_tx_dropped(), 1);
	fake_tx_set_reject(false);
	run();
	check("txdrop retried", fake_tx(), "!e txdrop 1\n");
	fake_tx_reset();

	// A poll nested in a handler announces too, ahead of the handler's response.
	reset_all();
	fake_feed(">9 wait drop\n");
	monitor_poll();   // the handler loses a line, then polls
	check("nested poll sends txdrop", fake_tx(), "!e txdrop 1\n<9 OK argv=[wait drop]\n");
	reset_all();

	// Re-init forgets drops not yet announced, and ends the hold.
	drop_events(4);
	monitor_init(&g_port);
	fake_set_tick(20000);
	run();
	check("txdrop forgotten by init", fake_tx(), "");
	drop_events(1);
	run();
	monitor_init(&g_port);
	drop_events(2);
	run();
	check("txdrop hold ended by init", fake_tx(), "!e txdrop 1\n!e txdrop 2\n");

	// No clock: the hold counts polls.
	reset_all();
	monitor_init(&g_port_noclock);
	drop_events(1);
	monitor_poll();
	drop_events(5);
	for (int i = 0; i < 1999; i++) {
		monitor_poll();
	}
	check("clockless txdrop held off", fake_tx(), "!e txdrop 1\n");
	monitor_poll();
	check("clockless txdrop after 2000 polls", fake_tx(), "!e txdrop 1\n!e txdrop 5\n");
	fake_tx_reset();
	drop_events(1);
	for (int i = 0; i < 3999; i++) {
		monitor_poll();
	}
	check("clockless txdrop hold doubled", fake_tx(), "");
	monitor_poll();
	check("clockless txdrop after 4000 polls", fake_tx(), "!e txdrop 1\n");
	monitor_init(&g_port);
}

// --- emit_ok overflow: an over-long OK payload answers ERR 8, never a truncated OK ---

// A stuck-low SDA makes every one of the 112 sweep addresses ACK. The full list would
// not fit the SPEC 2.1 line limit once emit_ok prepends "<SEQ OK ", and cmd_i2c_scan used
// to clamp against its buffer rather than the wire budget - so the emitter answered
// `ERR 8 overflow` carrying no address information at all, for exactly the fault the
// command exists to diagnose. It must return a well-formed (shorter) OK list instead.
static void test_i2c_scan_bus_shorted(void) {
	reset_all();
	fake_i2c_set_all_ack(true);
	fake_feed(">65535 i2c scan\n");
	monitor_poll();
	const char *tx = fake_tx();
	size_t len = strlen(tx);
	check_int("shorted-bus scan is OK not overflow", strstr(tx, " ERR ") == NULL, 1);
	check_int("shorted-bus scan starts with OK", strncmp(tx, "<65535 OK 08 09 0A", 18) == 0, 1);
	check_int("shorted-bus scan within line limit", len <= MONITOR_LINE_MAX + 1, 1);
	check_int("shorted-bus scan ends with LF", len > 0 && tx[len - 1] == '\n', 1);
	// Truncation lands on a whole token and is signalled by a trailing "..." token.
	check_int("shorted-bus scan marked truncated", len >= 6 && strcmp(tx + len - 5, " ...\n") == 0, 1);
	// Pin how many addresses survive, or any off-by-N in the payload budget passes.
	char want[300];
	int wn = snprintf(want, sizeof want, "<65535 OK");
	for (uint8_t addr = 0x08; addr <= 0x57; addr++) {
		wn += snprintf(want + wn, sizeof want - (size_t)wn, " %02X", addr);
	}
	snprintf(want + wn, sizeof want - (size_t)wn, " ...\n");
	check("shorted-bus scan exact list", tx, want);
	fake_i2c_set_all_ack(false);
}

// --- a variable-length OK payload is bounded by the wire, not by resp_max ------------------
// `ping` and `can stat` fill the 256-byte response buffer; a payload past MON_OK_PAYLOAD_MAX
// (245) answers ERR 8 at every seq, never a cut OK (SPEC 2.3), and one that fits is OK at
// seq 65535.

static char g_long_name[237];

static void ping_with_name(size_t len, const char *line, const char *label, const char *want) {
	static monitor_port_t long_port;
	memset(g_long_name, 'n', len);
	g_long_name[len] = '\0';
	long_port = g_port;
	long_port.name = g_long_name;
	fake_reset();
	fake_can_reset();
	monitor_init(&long_port);
	fake_feed(line);
	run();
	check(label, fake_tx(), want);
	monitor_init(&g_port);
}

static void test_payload_wire_clamp(void) {
	// "monitor 1 " is 10 characters: a 235-character name fills 245 exactly.
	char want[300];
	int n = snprintf(want, sizeof want, "<65535 OK monitor 1 ");
	memset(want + n, 'n', 235);
	snprintf(want + n + 235, sizeof want - (size_t)n - 235, "\n");
	ping_with_name(235, ">65535 ping\n", "ping name that fits at seq 65535", want);
	ping_with_name(236, ">1 ping\n", "ping long name at seq 1", "<1 ERR 8 overflow\n");
	ping_with_name(236, ">65535 ping\n", "ping long name at seq 65535", "<65535 ERR 8 overflow\n");

	// The fake's long state is 240 characters, past the 222 left after "rx=10 tx=3 err=0 state=".
	reset_all();
	fake_can_stat_set_mode(FAKE_STAT_LONG_STATE);
	fake_feed(">1 can stat\n");
	run();
	check("can stat long state at seq 1", fake_tx(), "<1 ERR 8 overflow\n");
	fake_can_stat_set_mode(0);
}

static void test_ok_overflow(void) {
	// "<65535 OK " is 10 chars; MON_OK_PAYLOAD_MAX more make exactly 255 content bytes: fits.
	char want[300];
	int n = snprintf(want, sizeof want, "<65535 OK ");
	memset(want + n, 'x', MON_OK_PAYLOAD_MAX);
	want[n + MON_OK_PAYLOAD_MAX] = '\n';
	want[n + MON_OK_PAYLOAD_MAX + 1] = '\0';
	expect_cmd("ok payload exactly fits", ">65535 longresp 245\n", want);

	// One more char is an overflow, not a chopped OK, and at every seq: a payload that is
	// sent at seq 1 and refused at seq 65535 would fail now and then.
	expect_cmd("ok payload overflow", ">65535 longresp 246\n", "<65535 ERR 8 overflow\n");
	expect_cmd("ok payload overflow at seq 1", ">1 longresp 246\n", "<1 ERR 8 overflow\n");
}

// --- plot registration guards: name length and !pd line length -----------------------

static void test_plot_registration_guards(void) {
	uint8_t b1 = 0;

	// Channel name longer than 16 chars is rejected (SPEC 2.5).
	reset_all();
	mon_plot_def_t dn = {.sid = '0', .body = "a_very_long_name_x:u1"};
	check_int("plot name >16 rejected", monitor_plot(&dn, 0, &b1, 1),
			  MONITOR_ERR_BADARG);
	check("plot name >16 says why", fake_tx(), "!e plot 0 badarg def\n");

	// A 16-char name is still accepted.
	reset_all();
	mon_plot_def_t dok = {.sid = '0', .body = "sixteen_chars_ab:u1"};
	check_int("plot name 16 ok", monitor_plot(&dok, 0, &b1, 1), 0);
	check("plot name 16 emits", fake_tx(),
		  "!pd 0 sixteen_chars_ab:u1\n!ps 0 0 00\n");

	// A missing name is rejected.
	reset_all();
	mon_plot_def_t dm = {.sid = '0', .body = ":u1"};
	check_int("plot empty name rejected", monitor_plot(&dm, 0, &b1, 1),
			  MONITOR_ERR_BADARG);

	// A body truncated at (or just after) the type separator must be rejected without
	// reading past the end of the string. parse_plot_body used to load colon[2]
	// unconditionally, which is one byte past the terminator for these bodies; under
	// ASAN that is a heap-buffer-overflow, and on a target it silently read whatever
	// followed the .rodata literal - accepting the body outright if that byte was
	// '1', '2' or '4'. Run `make asan` to exercise the bounds.
	reset_all();
	mon_plot_def_t dt0 = {.sid = '0', .body = "ax:"};
	check_int("plot body ends at colon rejected", monitor_plot(&dt0, 0, &b1, 1),
			  MONITOR_ERR_BADARG);
	reset_all();
	mon_plot_def_t dt1 = {.sid = '0', .body = "a:u"};
	check_int("plot body truncated type rejected", monitor_plot(&dt1, 0, &b1, 1),
			  MONITOR_ERR_BADARG);
	reset_all();
	mon_plot_def_t dt2 = {.sid = '0', .body = "ax:s2 ay:"};
	check_int("plot last field truncated rejected", monitor_plot(&dt2, 0, &b1, 1),
			  MONITOR_ERR_BADARG);

	// A body whose "!pd" line would exceed the 255-byte content limit must fail at
	// registration instead of registering a stream emit_pd can never announce.
	reset_all();
	char big[260];
	memset(big, 'x', 250);
	big[250] = '\0';
	mon_plot_def_t dbig = {.sid = '0', .body = big};
	check_int("plot pd too long rejected", monitor_plot(&dbig, 0, &b1, 1),
			  MONITOR_ERR_BADARG);
	check("plot pd too long says why", fake_tx(), "!e plot 0 badarg def\n");

	// The longest body that still fits (249 chars: 6-char "!pd X " prefix + 249 = 255)
	// registers fine; the unit tail after the type rides through unparsed.
	reset_all();
	static char okb[260];
	int m = snprintf(okb, sizeof okb, "a:u1:");
	memset(okb + m, 'u', (size_t)(249 - m));
	okb[249] = '\0';
	mon_plot_def_t dmax = {.sid = '0', .body = okb};
	check_int("plot pd max len ok", monitor_plot(&dmax, 0, &b1, 1), 0);
}

// --- argument limits: each accepted at the last good value and refused one past it -----

static void test_argument_limits(void) {
	// One argument too few: the handler must not read the missing one.
	expect_cmd("spi xfer no data", ">1 spi xfer imu\n", "<1 ERR 2 badarg\n");
	expect_cmd("i2c wr no data", ">1 i2c wr 50\n", "<1 ERR 2 badarg\n");
	expect_cmd("i2c wrrd no count", ">1 i2c wrrd 50 00\n", "<1 ERR 2 badarg\n");
	expect_cmd("gpio set no level", ">1 gpio set led\n", "<1 ERR 2 badarg\n");
	expect_cmd("gpio get no name", ">1 gpio get\n", "<1 ERR 2 badarg\n");
	expect_cmd("adc read no name", ">1 adc read\n", "<1 ERR 2 badarg\n");

	// 7-bit addresses. D0 and C8 are the present 50 and 48 with bit 7 set, so a masked
	// address would answer OK.
	expect_cmd("i2c wr addr past 7F", ">1 i2c wr D0 00\n", "<1 ERR 2 badarg\n");
	expect_cmd("i2c wrrd addr past 7F", ">1 i2c wrrd D0 00 1\n", "<1 ERR 2 badarg\n");
	expect_cmd("i2c rd addr past 7F", ">1 i2c rd C8 1\n", "<1 ERR 2 badarg\n");
	expect_cmd("i2c rd addr 7F reaches the bus", ">1 i2c rd 7F 1\n", "<1 ERR 5 nack\n");
	expect_cmd("i2c wrrd nack", ">1 i2c wrrd 60 00 2\n", "<1 ERR 5 nack\n");

	char want[200];
	int n = snprintf(want, sizeof want, "<1 OK ");
	for (int i = 0; i < 64; i++) {
		n += snprintf(want + n, sizeof want - (size_t)n, "%s", i % 2 ? "42" : "06");
	}
	snprintf(want + n, sizeof want - (size_t)n, "\n");
	expect_cmd("i2c rd 64 bytes", ">1 i2c rd 48 64\n", want);
	expect_cmd("i2c rd 65 bytes", ">1 i2c rd 48 65\n", "<1 ERR 2 badarg\n");

	// The last address of the sweep.
	reset_all();
	fake_i2c_set_probe_error(0x77, MONITOR_ERR_BUSERR);
	fake_feed(">1 i2c scan\n");
	run();
	check("i2c scan reaches 77", fake_tx(), "<1 ERR 4 buserr\n");
}

static void test_can_argument_limits(void) {
	expect_cmd("can tx 8 bytes", ">1 can tx 100 0011223344556677\n", "<1 OK\n");
	expect_cmd("can tx 9 bytes", ">1 can tx 100 001122334455667788\n", "<1 ERR 2 badarg\n");
	expect_cmd("can tx odd digits", ">1 can tx 100 012\n", "<1 ERR 2 badarg\n");
	expect_cmd("can tx bad low digit", ">1 can tx 100 0G\n", "<1 ERR 2 badarg\n");
	expect_cmd("can tx rtr 8", ">1 can tx 100 8 r\n", "<1 OK\n");
	expect_cmd("can tx rtr 9", ">1 can tx 100 9 r\n", "<1 ERR 2 badarg\n");
	expect_cmd("can tx id without digits", ">1 can tx 0x -\n", "<1 ERR 2 badarg\n");

	// Far past the 8-byte frame, in a line that still fits: ASan sees a decode that goes on.
	char line[240];
	int n = snprintf(line, sizeof line, ">1 can tx 100 ");
	memset(line + n, 'A', 200);
	snprintf(line + n + 200, sizeof line - (size_t)n - 200, "\n");
	expect_cmd("can tx 100 bytes", line, "<1 ERR 2 badarg\n");

	// The id is masked on both sides: 123 & 700 matches 155.
	expect_cmd("can filter id outside the mask", ">1 can filter 123 700\n", "<1 OK\n");
	fake_tx_reset();
	const uint8_t d1[1] = {0x07};
	push_frame(0x155, 1, d1, false, false, 3);
	push_frame(0x223, 1, d1, false, false, 4);
	monitor_poll();
	check("can filter masks its id", fake_tx(), "!can 3 - 155 07\n");

	expect_cmd("can filter 32-bit mask", ">1 can filter 0 FFFFFFFF\n", "<1 OK\n");
	expect_cmd("can filter r refused", ">1 can filter 100 7FF r\n", "<1 ERR 2 badarg\n");
	expect_cmd("can filter back to all", ">1 can filter all\n", "<1 OK\n");
}

// --- lines that get no answer, and state that monitor_init clears ----------------------

static void test_silent_lines_and_init(void) {
	// seq 0 is out of range; a line with a bad byte takes a separate path to the same rule.
	expect_cmd("seq 0 silent", ">0 ping\n", "");
	expect_cmd("seq 0 bad byte silent", ">0 pi\x80\n", "");

	// A half-received line does not join the first one after a re-init.
	reset_all();
	fake_feed(">1 pi");
	run();
	monitor_init(&g_port);
	fake_feed(">2 ping\n");
	run();
	check("init drops a partial line", fake_tx(), "<2 OK monitor 1 testmon\n");

	reset_all();
	monitor_init(NULL);
	fake_feed(">1 ping\n");
	run();
	check("poll without a port", fake_tx(), "");
	monitor_init(&g_port);
}

static void test_plot_rebroadcast_period(void) {
	reset_all();
	fake_set_tick(0xFFFFF000u);
	mon_plot_def_t d = {.sid = '9', .body = "a:u1"};   // '9' is the last valid sid
	const uint8_t one = 1;
	check_int("plot sid 9", monitor_plot(&d, 0, &one, 1), 0);
	fake_tx_reset();
	fake_set_tick(0xFFFFF000u + 10u);     // now is large, the due time is not
	run();
	check("rebroadcast not early before a wrap", fake_tx(), "");
	fake_set_tick(0xFFFFF000u + 4999u);   // the tick has wrapped
	run();
	check("rebroadcast not early across a wrap", fake_tx(), "");
	fake_set_tick(0xFFFFF000u + 5000u);
	run();
	check("rebroadcast once across a wrap", fake_tx(), "!pd 9 a:u1\n");
	fake_tx_reset();
	fake_set_tick(0xFFFFF000u + 9999u);
	run();
	check("second rebroadcast not early", fake_tx(), "");
	fake_set_tick(0xFFFFF000u + 10000u);
	run();
	check("second rebroadcast", fake_tx(), "!pd 9 a:u1\n");
}

// --- plot body grammar: the firmware must not register what the host will refuse ------

static void check_body(const char *body, int want) {
	reset_all();
	uint8_t b1 = 0;
	mon_plot_def_t d = {.sid = '0', .body = body};
	check_int(body, monitor_plot(&d, 0, &b1, 1), want);
}

// Same, for a body whose fields do not sum to one byte: the length check runs after the
// body parse, so a grammar case fed the wrong length is satisfied by either refusal.
static void check_body_n(const char *body, size_t len, int want) {
	reset_all();
	static uint8_t buf[16];
	mon_plot_def_t d = {.sid = '0', .body = body};
	check_int(body, monitor_plot(&d, 0, buf, len), want);
}

static void test_plot_body_grammar(void) {
	// A body the host's parse_plot_def refuses is undecodable forever once registered:
	// every !ps for the sid lands as a generic event and the 5 s rebroadcast re-asserts
	// it, with only a 0 return visible on the target. So the two grammars must agree.
	check_body("ax:s1X", MONITOR_ERR_BADARG);           // junk after the type
	check_body("1ax:s1", MONITOR_ERR_BADARG);           // name may not start with a digit
	check_body("a-x:s1", MONITOR_ERR_BADARG);           // '-' is not a name char
	check_body("ax:s1*bogus", MONITOR_ERR_BADARG);      // scale is not a number
	check_body("ax:s1*", MONITOR_ERR_BADARG);
	check_body("ax:s1:", MONITOR_ERR_BADARG);           // empty unit
	check_body("ax:s1:m:s", MONITOR_ERR_BADARG);        // a field holds at most three parts
	check_body("ax:s1*2:=0=A", MONITOR_ERR_BADARG);     // scale meaningless on an enum
	check_body("v:f4:=0=A", MONITOR_ERR_BADARG);        // enum needs an integer type
	check_body("ax:s1:/led", MONITOR_ERR_BADARG);       // bits needs an unsigned type
	check_body("st:u1:=", MONITOR_ERR_BADARG);
	check_body("st:u1:=0", MONITOR_ERR_BADARG);         // no label
	check_body("st:u1:=0=A,", MONITOR_ERR_BADARG);      // trailing separator
	check_body("st:u1:=0=A=B", MONITOR_ERR_BADARG);     // '=' is not a label char
	check_body("st:u1:=-1=A", MONITOR_ERR_BADARG);      // negative value on an unsigned type
	check_body("gp:u1:/", MONITOR_ERR_BADARG);          // no lane named
	check_body("gp:u1:/,,", MONITOR_ERR_BADARG);
	check_body("gp:u1:/a,b,c,d,e,f,g,h,i", MONITOR_ERR_BADARG);   // 9 lanes in 8 bits

	check_body("g:u1:/1bad", MONITOR_ERR_BADARG);       // a lane name may not start with a digit
	check_body("ax:s1*1e", MONITOR_ERR_BADARG);         // exponent without digits
	check_body("st:u1:=000000000000000000001=A", MONITOR_ERR_BADARG);   // 21 digits

	// The forms the host accepts still register.
	check_body("st:u1:=00000000000000000001=A", 0);     // 20 digits
	check_body("ax:s1*1e5", 0);
	check_body("ax:s1*1e+5", 0);
	check_body("ax:s1", 0);
	check_body("ax:s1*9.8e-4:g", 0);
	check_body("ax:s1*-0.5", 0);
	check_body("st:s1:=-1=ERR,0=IDLE.2", 0);
	check_body("gp:u1:/led,,irq", 0);
}

// --- plot sid reuse: conflicting redefinition is an error, identical body a no-op ----

static void test_plot_sid_conflict(void) {
	reset_all();
	fake_set_tick(0);
	mon_plot_def_t a = {.sid = '7', .body = "a:u2"};
	const uint8_t d2[2] = {0x34, 0x12};
	check_int("plot sid first", monitor_plot(&a, 0, d2, sizeof d2), 0);

	// Same sid, different body: rejected, the old definition stays in force.
	fake_tx_reset();
	mon_plot_def_t b = {.sid = '7', .body = "b:u2"};
	check_int("plot sid conflict rc", monitor_plot(&b, 1, d2, sizeof d2),
			  MONITOR_ERR_BADARG);
	check("plot sid conflict says why", fake_tx(), "!e plot 7 badarg body\n");

	// Same sid, identical body via a distinct pointer: no-op success.
	fake_tx_reset();
	static const char same_body[] = "a:u2";
	mon_plot_def_t c = {.sid = '7', .body = same_body};
	check_int("plot sid same body rc", monitor_plot(&c, 2, d2, sizeof d2), 0);
	check("plot sid same body sample", fake_tx(), "!ps 7 2 1234\n");
}

// --- plot registry exhaustion: the 5th concurrent stream is rejected -----------------

static void test_plot_registry_full(void) {
	reset_all();
	uint8_t b = 0;
	static const mon_plot_def_t defs[4] = {
		{.sid = '0', .body = "a:u1"},
		{.sid = '1', .body = "b:u1"},
		{.sid = '2', .body = "c:u1"},
		{.sid = '3', .body = "d:u1"},
	};
	for (int i = 0; i < 4; i++) {
		check_int("plot slot fills", monitor_plot(&defs[i], 0, &b, 1), 0);
	}
	fake_tx_reset();
	mon_plot_def_t d5 = {.sid = '4', .body = "e:u1"};
	check_int("plot 5th stream rejected", monitor_plot(&d5, 0, &b, 1),
			  MONITOR_ERR_BADARG);
	check("plot 5th stream says full", fake_tx(), "!e plot 4 badarg full\n");

	// A sid the registry cannot key: reported once under '?', whatever comes next.
	reset_all();
	mon_plot_def_t bad_sid = {.sid = 'A', .body = "f:u1"};
	check_int("plot bad sid rc", monitor_plot(&bad_sid, 0, &b, 1), MONITOR_ERR_BADARG);
	check("plot bad sid says why", fake_tx(), "!e plot ? badarg sid\n");
	fake_tx_reset();
	mon_plot_def_t no_body = {.sid = '1', .body = NULL};
	check_int("plot no body rc", monitor_plot(&no_body, 0, &b, 1), MONITOR_ERR_BADARG);
	check("plot no body reported once", fake_tx(), "");
}

// --- plot field limit: 16 fields fit, a 17th is rejected ------------------------------

static void test_plot_field_limit(void) {
	reset_all();
	static const char b16[] =
		"f01:u1 f02:u1 f03:u1 f04:u1 f05:u1 f06:u1 f07:u1 f08:u1 "
		"f09:u1 f10:u1 f11:u1 f12:u1 f13:u1 f14:u1 f15:u1 f16:u1";
	mon_plot_def_t d16 = {.sid = '8', .body = b16};
	uint8_t data16[16] = {0};
	check_int("plot 16 fields ok", monitor_plot(&d16, 0, data16, sizeof data16), 0);

	reset_all();
	static const char b17[] =
		"f01:u1 f02:u1 f03:u1 f04:u1 f05:u1 f06:u1 f07:u1 f08:u1 "
		"f09:u1 f10:u1 f11:u1 f12:u1 f13:u1 f14:u1 f15:u1 f16:u1 f17:u1";
	mon_plot_def_t d17 = {.sid = '9', .body = b17};
	uint8_t data17[17] = {0};
	check_int("plot 17th field rejected",
			  monitor_plot(&d17, 0, data17, sizeof data17), MONITOR_ERR_BADARG);
}

// --- overflow state reset: a valid command right after an over-length line ------------

static void test_overflow_then_valid(void) {
	char line[400];
	int n = snprintf(line, sizeof line, ">1 ");
	memset(line + n, 'A', 300);
	n += 300;
	n += snprintf(line + n, sizeof line - (size_t)n, "\n>2 ping\n");
	reset_all();
	fake_feed(line);
	run();
	check("overflow then valid", fake_tx(),
		  "<1 ERR 8 overflow\n<2 OK monitor 1 testmon\n");
}

// --- read_into_resp: a read whose hex answer does not fit is refused, never cut --------

static void fill_a5(char *hex, int n) {
	for (int i = 0; i < n; i++) {
		hex[2 * i] = 'A';
		hex[2 * i + 1] = '5';
	}
	hex[2 * n] = '\0';
}

static void test_hex_resp_clamp(void) {
	// Unreachable over the wire (the command line itself would overflow first), but
	// monitor_dispatch is callable directly with an arbitrarily small resp buffer.
	reset_all();
	char t0[] = "i2c", t1[] = "rd", t2[] = "48", t3[] = "4";
	char *argv[] = {t0, t1, t2, t3};
	// 4 bytes need 8 hex digits and a NUL: resp[9] is the smallest buffer that takes them,
	// and one byte less is refused rather than answered OK with fewer bytes.
	char resp9[9];
	int rc = monitor_dispatch(4, argv, resp9, sizeof resp9);
	check_int("hex read exact fit rc", rc, 0);
	check("hex read exact fit", resp9, "06420642");
	char resp[8];
	rc = monitor_dispatch(4, argv, resp, sizeof resp);
	check_int("hex read one byte short refused", rc, MONITOR_ERR_OVERFLOW);

	// The shim reads straight into resp, so a read that does not fit it is refused before
	// the shim can write past it (ASan names the overrun if this regresses).
	char t3b[] = "8";
	char *argv8[] = {t0, t1, t2, t3b};
	rc = monitor_dispatch(4, argv8, resp, sizeof resp);
	check_int("i2c read larger than resp refused", rc, MONITOR_ERR_OVERFLOW);
	fake_spi_set_mode(1);
	char p0[] = "spi", p1[] = "xfer", p2[] = "imu", p3[] = "A5A5A5A5A5A5";
	char *pargv[] = {p0, p1, p2, p3};
	rc = monitor_dispatch(4, pargv, resp, sizeof resp);
	check_int("spi xfer larger than resp refused", rc, MONITOR_ERR_OVERFLOW);
	fake_spi_set_mode(0);

	// The budget is the wire, not the buffer: in a full-size resp, 122 bytes (244 digits)
	// fit MON_OK_PAYLOAD_MAX and 123 are refused although the buffer would hold them.
	// spi xfer decodes its data token in place, so it is refilled before each call.
	reset_all();
	fake_spi_set_mode(1);
	char hex[2 * 123 + 1];
	char s0[] = "spi", s1[] = "xfer", s2[] = "imu";
	char *sargv[] = {s0, s1, s2, hex};
	char big[MONITOR_LINE_MAX + 1];
	fill_a5(hex, 123);
	rc = monitor_dispatch(4, sargv, big, sizeof big);
	check_int("hex read past the wire budget refused", rc, MONITOR_ERR_OVERFLOW);
	fill_a5(hex, 122);
	rc = monitor_dispatch(4, sargv, big, sizeof big);
	check_int("hex read at the wire budget rc", rc, 0);
	check_int("hex read at the wire budget len", (long)strlen(big), 244);

	// Same payload length behind the shortest and the longest seq: emit_ok's prefix is
	// up to 10 bytes, so a payload past MON_OK_PAYLOAD_MAX is OK at seq 1 and ERR 8 at
	// seq 65535. The answer must not depend on the seq the host happened to assign.
	size_t plen = strlen(big);
	char req[64];
	snprintf(req, sizeof req, ">1 longresp %u\n", (unsigned)plen);
	reset_all();
	fake_feed(req);
	run();
	int ok_short = strstr(fake_tx(), " OK ") != NULL;
	snprintf(req, sizeof req, ">65535 longresp %u\n", (unsigned)plen);
	reset_all();
	fake_feed(req);
	run();
	int ok_long = strstr(fake_tx(), " OK ") != NULL;
	check_int("hex payload rc is seq-independent", ok_short == ok_long && ok_long, 1);
	fake_spi_set_mode(0);
}

// --- a zero-size resp: mon_buf_init writes nothing, not even the NUL -----------------

static void test_zero_size_resp(void) {
	reset_all();
	char z[3] = "ZZ";
	char q0[] = "ping";
	char *qargv[] = {q0};
	monitor_dispatch(1, qargv, z + 1, 0);
	check("zero-size resp untouched", z, "ZZ");
}

// --- fake CAN queue bounds: pushing past capacity must not overflow the array ---------

static int count_lines(const char *s) {
	int lines = 0;
	for (const char *p = s; (p = strchr(p, '\n')) != NULL; p++) {
		lines++;
	}
	return lines;
}

// drain_can bounds itself at 64 frames per poll (INTEGRATION.md promises it), so the queue
// has to be deeper than that for the bound to be visible at all.
static void test_can_queue_bounds(void) {
	reset_all();
	fake_feed(">1 can filter all\n");
	run();
	fake_tx_reset();
	for (int i = 0; i < 200; i++) {
		push_frame(0x123, 0, NULL, false, false, (uint32_t)i);
	}
	monitor_poll();
	check_int("can drain capped at 64 per poll", count_lines(fake_tx()), 64);
	fake_tx_reset();
	monitor_poll();
	check_int("can drain resumes next poll", count_lines(fake_tx()), 64);
	fake_tx_reset();
	monitor_poll();
	check_int("can drain third poll capped", count_lines(fake_tx()), 64);
	fake_tx_reset();
	monitor_poll();
	check_int("can drain finishes the queue", count_lines(fake_tx()), 8);
}

// --- a handler that leaves its payload unterminated (monitor.h requires a NUL) ---------

static int h_fullresp(int argc, char **argv, char *resp, size_t resp_max) {
	(void)argc; (void)argv;
	memset(resp, 'Q', resp_max);   // no terminator: emit_ok must not read past the buffer
	return 0;
}

// A handler returning codes outside the SPEC 2.3 table, the way one wrapping a driver that
// answers -EIO or -1 would.
static int h_errcode(int argc, char **argv, char *resp, size_t resp_max) {
	(void)resp; (void)resp_max;
	if (argc >= 2 && strcmp(argv[1], "neg") == 0) {
		return -5;
	}
	if (argc >= 2 && strcmp(argv[1], "big") == 0) {
		return 4242;
	}
	return MONITOR_ERR_BADARG;
}

static void test_unterminated_ok_payload(void) {
	// The payload fills all 256 bytes of g_resp with no NUL. emit_ok bounds its read inside
	// the buffer, so the line is over-long and answers ERR 8 - never a walk into g_out and
	// whatever .bss follows it (visible only under `make asan` before the bound was added).
	expect_cmd("unterminated payload bounded", ">1 fullresp\n", "<1 ERR 8 overflow\n");
}

static void test_err_code_clamp(void) {
	// SPEC 2.3 fixes the table at 1..9; a negative code is off-grammar in a direction no
	// receiver is told to expect, and an out-of-table positive one names nothing.
	expect_cmd("negative err code clamped", ">1 errcode neg\n", "<1 ERR 9 internal\n");
	expect_cmd("out-of-table err code clamped", ">2 errcode big\n", "<2 ERR 9 internal\n");
}

// --- mon_info_extra: the shim's data path, including a shim that fills every byte --------

static void test_info_extra(void) {
	reset_all();
	fake_set_tick(1234);
	fake_info_set_mode(1);
	fake_feed(">1 info\n");
	run();
	check("info extra tokens appended", fake_tx(), "<1 OK up=1234 can=2 mon=" MONITOR_VERSION " rst=por fw=1.2.3\n");

	// A shim that memsets every byte it is offered is inside the letter of the old contract
	// (the signature reads like snprintf's size argument). cmd_info hands it one byte less
	// than the buffer and terminates the last byte itself, so the %s below it stays in
	// bounds; without that this is a stack-buffer-overflow read under ASan.
	reset_all();
	fake_set_tick(1234);
	fake_info_set_mode(2);
	fake_feed(">2 info\n");
	run();
	char want[128];
	int n = snprintf(want, sizeof want, "<2 OK up=1234 can=2 mon=" MONITOR_VERSION " ");
	memset(want + n, 'Z', 63);
	want[n + 63] = '\n';
	want[n + 64] = '\0';
	check("info extra fills its buffer", fake_tx(), want);
	fake_info_set_mode(0);
}

// --- SPI data path, and a short fill that must read as zeros --------------------------

static void test_spi_paths(void) {
	reset_all();
	fake_spi_set_mode(1);
	fake_feed(">1 spi xfer imu A5A5\n");
	run();
	check("spi xfer echo", fake_tx(), "<1 OK 5A5A\n");

	reset_all();
	fake_spi_set_mode(1);
	fake_feed(">2 spi xfer nope A5\n");
	run();
	check("spi unknown cs", fake_tx(), "<2 ERR 2 badarg\n");

	// Longest command line the wire allows: 254 bytes carries 119 payload bytes, whose
	// response is 238 hex chars and still fits. This is the only handler with two 128-byte
	// stack buffers, so it is where a length slip would show.
	reset_all();
	fake_spi_set_mode(1);
	char line[300];
	int n = snprintf(line, sizeof line, ">3 spi xfer imu ");
	for (int i = 0; i < 119; i++) {
		line[n + 2 * i] = 'A';
		line[n + 2 * i + 1] = '5';
	}
	line[n + 238] = '\n';
	line[n + 239] = '\0';
	check_int("spi max line is 254 content bytes", n + 238, 254);
	fake_feed(line);
	run();
	char want[300];
	int m = snprintf(want, sizeof want, "<3 OK ");
	for (int i = 0; i < 119; i++) {
		want[m + 2 * i] = '5';
		want[m + 2 * i + 1] = 'A';
	}
	want[m + 238] = '\n';
	want[m + 239] = '\0';
	check("spi max length response", fake_tx(), want);

	// A shim that fills one byte and still answers 0: the rest must be zeros, not this
	// stack frame's residue.
	reset_all();
	fake_spi_set_mode(2);
	fake_feed(">4 spi xfer imu AABBCCDD\n");
	run();
	check("spi short fill reads as zeros", fake_tx(), "<4 OK 55000000\n");
	fake_spi_set_mode(0);
}

static void test_i2c_short_read(void) {
	reset_all();
	fake_i2c_set_short_read(true);
	fake_feed(">1 i2c rd 48 8\n");
	run();
	check("i2c short read reads as zeros", fake_tx(), "<1 OK 1100000000000000\n");

	reset_all();
	fake_i2c_set_short_read(true);
	fake_feed(">2 i2c wrrd 50 00 4\n");
	run();
	check("i2c wrrd short read reads as zeros", fake_tx(), "<2 OK 11000000\n");
	fake_i2c_set_short_read(false);
}

// --- CAN RX: a shim that fills only the fields its mailbox has -------------------------

// Leave a recognisable pattern on the stack the monitor is about to use, so an unzeroed
// frame shows up as garbage rather than as accidental zeros.
static void dirty_stack(void) {
	volatile uint8_t junk[512];
	for (size_t i = 0; i < sizeof junk; i++) {
		junk[i] = 0xEE;
	}
}

static void test_can_partial_fill(void) {
	reset_all();
	fake_feed(">1 can filter all\n");
	run();
	fake_tx_reset();

	// The shim sets id/dlc/data only, as one reading a bxCAN/FDCAN mailbox directly would.
	// Everything it leaves alone must read as zero: tick 0, standard data frame.
	fake_can_set_partial_fill(true);
	const uint8_t d2[2] = {0xAB, 0xCD};
	push_frame(0x123, 2, d2, true, false, 999);
	dirty_stack();
	monitor_poll();
	check("can partial fill zeroed", fake_tx(), "!can 0 - 123 ABCD\n");

	// Same for rtr: unset by the shim, so the frame goes out as the data frame it now is.
	fake_tx_reset();
	push_frame(0x200, 3, NULL, false, true, 999);
	dirty_stack();
	monitor_poll();
	check("can partial fill zeroes rtr", fake_tx(), "!can 0 - 200 000000\n");
	fake_can_set_partial_fill(false);
}

// --- CAN id width: the emitted id must fit the flags it carries ------------------------

static void test_can_id_mask(void) {
	reset_all();
	fake_feed(">1 can filter all\n");
	run();

	// An id wider than its flags goes out as handed over (SPEC 2.5): the host keeps it as
	// a generic event with a sys row, so the frame is not turned into another message.
	fake_tx_reset();
	const uint8_t d1[1] = {0x07};
	push_frame(0x1234, 1, d1, false, false, 5);
	monitor_poll();
	check("can std id wider than 11 bits unmasked", fake_tx(), "!can 5 - 1234 07\n");

	fake_tx_reset();
	push_frame(0x2FFFFFFF, 1, d1, true, false, 6);
	monitor_poll();
	check("can ext id wider than 29 bits unmasked", fake_tx(), "!can 6 x 2FFFFFFF 07\n");
}

// --- uart_read that over-reports: the clamp bounds what the parser consumes -------------

static void test_uart_read_overreport(void) {
	// The shim fills all 64 staging bytes with eight-byte command lines and then claims to
	// have written more. Exactly 8 responses proves the monitor consumed 64 bytes and no
	// more; unclamped it walks off a 64-byte static into adjacent .bss.
	fake_reset();
	fake_can_reset();
	fake_uart_read_over_config();
	monitor_init(&g_port_overread);
	run();
	char want[256];
	int n = snprintf(want, sizeof want, "<1 OK monitor 1 testmon\n");
	for (int i = 0; i < 7; i++) {
		n += snprintf(want + n, sizeof want - (size_t)n, "<2 OK monitor 1 testmon\n");
	}
	check("uart_read over-report clamped", fake_tx(), want);   // returns max + 8
	reset_all();   // put the normal port back
}

// A driver error (-1) copied nothing. Read as a full buffer, it would hand the bytes of the
// previous read to the parser again, and run that command at every poll.
static void test_uart_read_error(void) {
	reset_all();
	fake_feed(">1 ping\n>2 ping\n>3 ping\n>4 ping\n>5 ping\n>6 ping\n>7 ping\n>8 ping\n");
	run();
	fake_tx_reset();
	monitor_init(&g_port_rxerror);
	run();
	check("uart_read -1 replays nothing", fake_tx(), "");
	reset_all();
}

// --- lines the monitor retries when the port refuses them ------------------------------

static void test_refused_definition(void) {
	const uint8_t v = 7;
	mon_plot_def_t a = {.sid = '1', .body = "a:u1"};
	mon_plot_def_t b = {.sid = '2', .body = "b:u1"};

	// Refused at registration: sent as soon as it fits, not 5 s later, and not a lost line.
	reset_all();
	fake_set_tick(0);
	fake_tx_set_reject(true);
	monitor_plot(&a, 0, &v, 1);
	check_int("refused !pd not counted while pending", (long)monitor_tx_dropped(), 1);   // the !ps
	fake_tx_set_reject(false);
	fake_set_tick(1);
	monitor_plot(&a, 1, &v, 1);
	check("refused !pd goes ahead of the next sample", fake_tx(), "!pd 1 a:u1\n!ps 1 1 07\n");
	fake_tx_reset();
	run();
	check("refused !pd sent once", fake_tx(), "!e txdrop 1\n");

	// Two streams fall due in one poll and the ring takes one line (11 bytes) at a time:
	// both definitions still arrive.
	reset_all();
	fake_set_tick(0);
	monitor_plot(&a, 0, &v, 1);
	monitor_plot(&b, 0, &v, 1);
	fake_tx_reset();
	fake_set_tick(5000);
	fake_tx_set_room(11);
	monitor_poll();
	check("two due, room for one", fake_tx(), "!pd 1 a:u1\n");
	fake_tx_set_room(11);
	monitor_poll();
	check("the second follows", fake_tx(), "!pd 1 a:u1\n!pd 2 b:u1\n");
	check_int("neither counted", (long)monitor_tx_dropped(), 0);

	// Still unsent when the next falls due: that one is lost, and counted once.
	fake_set_tick(10000);
	fake_tx_set_reject(true);
	run();
	fake_set_tick(15000);
	run();
	check_int("a period unsent counts one per stream", (long)monitor_tx_dropped(), 2);
	reset_all();

	// The same on a port with no clock.
	monitor_init(&g_port_noclock);
	fake_tx_set_reject(true);
	monitor_plot(&a, 0, &v, 1);
	fake_tx_set_reject(false);
	monitor_poll();
	check("clockless refused !pd retried", fake_tx(), "!e txdrop 1\n!pd 1 a:u1\n");
	reset_all();
}

static void test_refused_notices(void) {
	const uint8_t v = 7;
	mon_plot_def_t bad = {.sid = '1', .body = "a:zz"};

	// A once-only notice is spent only when it was sent.
	reset_all();
	fake_tx_set_reject(true);
	monitor_plot(&bad, 0, &v, 1);
	monitor_plot(&bad, 0, &v, 1);
	check_int("refused plot notice counted once", (long)monitor_tx_dropped(), 1);
	fake_tx_set_reject(false);
	monitor_plot(&bad, 0, &v, 1);
	monitor_plot(&bad, 0, &v, 1);
	check("refused plot notice sent later, once", fake_tx(), "!e plot 1 badarg def\n");

	reset_all();
	fake_tx_set_reject(true);
	push_frame_bus(5, 0x100, 1);
	push_frame_bus(5, 0x100, 1);
	monitor_poll();
	fake_tx_set_reject(false);
	push_frame_bus(5, 0x100, 2);
	push_frame_bus(5, 0x100, 3);
	monitor_poll();
	check("refused bus notice sent later, once", fake_tx(), "!e txdrop 1\n!e can bus 5 dropped\n");

	// The count that closes an episode of cut events waits for room.
	reset_all();
	fake_set_tick(0);
	long_event("q");
	long_event("q");
	fake_tx_reset();
	fake_set_tick(1000);
	fake_tx_set_reject(true);
	run();
	fake_tx_set_reject(false);
	run();
	check("refused cut count sent later, once", fake_tx(), "!e event q overflow cut=2\n");
	check_int("and is not a lost line", (long)monitor_tx_dropped(), 0);

	// A cut of another type takes the episode's place, so its count is a lost line.
	reset_all();
	long_event("q");
	fake_tx_set_reject(true);
	long_event("r");   // refused: q's count, the cut line, r's own notice
	check_int("replaced episode counted", (long)monitor_tx_dropped(), 3);
	reset_all();
}

// --- a reply the port refuses is held, not lost (SPEC 2.3) ------------------------------

static int g_count_calls;

static int h_count(int argc, char **argv, char *resp, size_t resp_max) {
	(void)argc; (void)argv;
	snprintf(resp, resp_max, "call=%d", ++g_count_calls);
	return 0;
}

static void polls(int n) {
	for (int i = 0; i < n; i++) {
		monitor_poll();
	}
}

static void test_held_reply(void) {
	const uint8_t v = 7;
	mon_plot_def_t d = {.sid = '1', .body = "a:u1"};

	// Held with its payload, sent once there is room, and the next command waits for it.
	reset_all();
	fake_set_tick(0xFFFFFFF0u);   // the times below span the tick wrap
	g_count_calls = 0;
	fake_tx_set_reject(true);
	fake_feed(">1 count\n>2 count\n");
	run();
	check_int("next command waits", g_count_calls, 1);
	fake_tx_set_reject(false);
	run();
	check("held reply sent once, in order", fake_tx(), "<1 OK call=1\n<2 OK call=2\n");
	check_int("held reply is not a lost line", (long)monitor_tx_dropped(), 0);

	// An error reply is held the same way.
	reset_all();
	fake_tx_set_reject(true);
	fake_feed(">3 nope\n");
	run();
	fake_tx_set_reject(false);
	run();
	check("held error reply", fake_tx(), "<3 ERR 1 badcmd\n");

	// Room for a sample but not for the reply: for 50 ms samples still go out, then they are
	// refused and counted until the reply is sent.
	reset_all();
	fake_set_tick(0xFFFFFFF0u);
	monitor_plot(&d, 0, &v, 1);
	fake_tx_reset();
	fake_tx_set_room(11);   // "!ps 1 0 07\n" fits, "<4 OK call=3\n" does not
	fake_feed(">4 count\n");
	run();
	fake_set_tick(0xFFFFFFF0u + 49u);
	monitor_poll();
	monitor_plot(&d, 0, &v, 1);
	check("samples go out in a short hold", fake_tx(), "!ps 1 0 07\n");
	fake_tx_set_room(11);
	fake_set_tick(0xFFFFFFF0u + 50u);
	monitor_poll();
	monitor_plot(&d, 0, &v, 1);
	check("then make way for the reply", fake_tx(), "!ps 1 0 07\n");
	check_int("and are counted", (long)monitor_tx_dropped(), 1);
	fake_tx_set_room(1000);
	fake_tx_reset();
	monitor_poll();
	monitor_plot(&d, 0, &v, 1);
	check("reply, then samples again", fake_tx(), "!e txdrop 1\n<4 OK call=3\n!ps 1 0 07\n");

	// One that never fits is dropped and counted after 250 ms, and commands go on.
	reset_all();
	fake_set_tick(0);
	fake_tx_set_reject(true);
	fake_feed(">5 ping\n>6 ping\n");
	run();
	fake_set_tick(249);
	monitor_poll();
	check_int("still held", (long)monitor_tx_dropped(), 0);
	fake_set_tick(250);
	monitor_poll();
	check_int("dropped and counted", (long)monitor_tx_dropped(), 1);
	fake_tx_set_reject(false);
	run();
	check("commands go on", fake_tx(), "!e txdrop 1\n<6 OK monitor 1 testmon\n");

	// monitor_init forgets it.
	reset_all();
	fake_tx_set_reject(true);
	fake_feed(">7 ping\n");
	run();
	reset_all();
	run();
	check("init forgets a held reply", fake_tx(), "");

	// Also one that is already keeping other lines back: those go out again.
	reset_all();
	fake_set_tick(0);
	fake_tx_set_reject(true);
	fake_feed(">7 ping\n");
	run();
	fake_set_tick(50);
	monitor_poll();
	reset_all();
	monitor_eventf("x");
	check("init ends the refusal of other lines", fake_tx(), "!x\n");

	// No clock: the same in polls, 100 and 500.
	reset_all();
	monitor_init(&g_port_noclock);
	fake_tx_set_reject(true);
	fake_feed(">8 ping\n");
	polls(1 + 99);
	fake_tx_set_room(3);   // takes "!x\n" only
	fake_tx_set_reject(false);
	monitor_eventf("x");
	check("clockless samples go out in a short hold", fake_tx(), "!x\n");
	fake_tx_set_room(3);
	monitor_poll();
	monitor_eventf("x");
	check("clockless, then make way", fake_tx(), "!x\n");
	fake_tx_set_reject(true);
	polls(399);
	check_int("clockless still held", (long)monitor_tx_dropped(), 1);
	monitor_poll();
	check_int("clockless dropped", (long)monitor_tx_dropped(), 2);
	reset_all();
}

// --- monitor_init(NULL) from a handler stops the monitor ---------------------------------

static int h_stop(int argc, char **argv, char *resp, size_t resp_max) {
	(void)argc; (void)argv; (void)resp; (void)resp_max;
	monitor_init(NULL);
	return 0;
}

static void test_stop_from_handler(void) {
	expect_cmd("monitor_init(NULL) in a handler", ">1 stop\n", "");
	reset_all();
}

// --- clockless port: markers and the !pd rebroadcast both degrade, neither breaks -------

// Two polls stand for 1 ms (elapsed() in monitor.c), so the 5 s period is this many.
#define TEST_PD_POLLS 10000

static void test_clockless_port(void) {
	fake_reset();
	fake_can_reset();
	monitor_init(&g_port_noclock);

	// A marker still goes out, with no @tick for the host to trust.
	check_int("clockless mark rc", monitor_mark("calibration start"), 0);
	check("clockless mark has no tick", fake_tx(), "!m calibration start\n");

	// Text whose first word is itself a tick sigil would be read back as a tick nobody set,
	// which is exactly what the host's format_marker refuses.
	fake_tx_reset();
	check_int("clockless mark forged tick rc", monitor_mark("@1234 hello"),
			  MONITOR_ERR_BADARG);
	check("clockless mark forged tick silent", fake_tx(), "");

	// Not a tick sigil: an '@' followed by non-digits, or a digit run without the '@'.
	fake_tx_reset();
	check_int("clockless mark plain at rc", monitor_mark("@cal done"), 0);
	check("clockless mark plain at emits", fake_tx(), "!m @cal done\n");

	// With a clock the monitor supplies the tick itself, so the same text is unambiguous
	// and must still be accepted.
	reset_all();
	fake_set_tick(7);
	check_int("clocked mark tick-sigil text rc", monitor_mark("@1234 hello"), 0);
	check("clocked mark tick-sigil text emits", fake_tx(), "!m @7 @1234 hello\n");

	// !pd rebroadcast: with no clock the 5 s timer can never fire, so the fallback is a
	// poll count. SPEC 2.5 promises a late-joining consumer is blind for a bounded time.
	fake_reset();
	fake_can_reset();
	monitor_init(&g_port_noclock);
	mon_plot_def_t d = {.sid = '0', .body = "a:u1"};
	uint8_t v = 7;
	check_int("clockless plot rc", monitor_plot(&d, 0, &v, 1), 0);
	check("clockless plot first sample", fake_tx(), "!pd 0 a:u1\n!ps 0 0 07\n");

	fake_tx_reset();
	for (int i = 0; i < TEST_PD_POLLS - 1; i++) {
		monitor_poll();
	}
	check("clockless no early rebroadcast", fake_tx(), "");
	monitor_poll();
	check("clockless rebroadcast on poll count", fake_tx(), "!pd 0 a:u1\n");
	reset_all();
}

// --- plot body: within-line name uniqueness and the unit charset -----------------------

static void test_plot_name_uniqueness(void) {
	// SPEC 2.5: within one line names must be unique, channels and bit lanes together. The
	// host refuses such a definition, so registering it on the target buys a stream whose
	// samples land as generic events forever, with only a 0 return to show for it.
	check_body_n("ax:s2 ax:s2 ay:s2", 6, MONITOR_ERR_BADARG);   // duplicate channel name
	check_body_n("gpio:u1:/gpio,irq", 1, MONITOR_ERR_BADARG);   // lane collides with channel
	check_body_n("a:u1:/x,x", 1, MONITOR_ERR_BADARG);           // two lanes of one field
	check_body_n("a:u1:/x b:u1:/x", 2, MONITOR_ERR_BADARG);     // lanes across two fields
	check_body_n("a:u1 b:u1:/a", 2, MONITOR_ERR_BADARG);        // lane against a channel

	// Near misses that stay legal.
	check_body_n("ax:s2 ay:s2", 4, 0);
	check_body_n("a:u1:/x,,y", 1, 0);          // empty lanes are skipped bits, not names
	check_body_n("ab:u1:/a,b", 1, 0);          // prefixes are not duplicates
	check_body_n("a:u1*2:V b:u1*2:V", 2, 0);   // units and scales may repeat
}

static void test_plot_unit_charset(void) {
	// A plain unit slot took any bytes, and write_line then rewrote them to '.' on the way
	// out, so a unit of "uV" spelled with a micro sign reached the host as "..V": a
	// definition the application never declared, reported as success.
	check_body("a:u1:\xC2\xB5V", MONITOR_ERR_BADARG);   // UTF-8 micro sign
	check_body("a:u1:\x01\x02", MONITOR_ERR_BADARG);    // control bytes
	check_body("a:u1:\x7F", MONITOR_ERR_BADARG);        // DEL
	check_body("a:u1:mV", 0);
	check_body("a:u1:deg/s", 0);                        // '/' inside a unit, not a sigil
}

int main(void) {
	monitor_init(&g_port);
	monitor_register("sensor", h_sensor);
	monitor_register("longresp", h_longresp);
	monitor_register("fullresp", h_fullresp);
	monitor_register("errcode", h_errcode);
	monitor_register("wait", h_wait);
	monitor_register("stop", h_stop);
	monitor_register("count", h_count);

	test_basic();
	test_i2c();
	test_gpio_adc();
	test_can_cmds();
	test_registered();
	test_tokenizer();
	test_overflow();
	test_can_events();
	test_can_filter();
	test_can_buses();
	test_plot();
	test_plot_rebroadcast();
	test_parser_overflow();
	test_line_length_boundary();
	test_eventf();
	test_event_overflow_cut();
	test_overflow_episode();
	test_overflow_episode_direct();
	test_nested_poll();
	test_parse_dec_bounds();
	test_mark();
	test_token_clamp();
	test_bad_bytes();
	test_can_dlc_clamp();
	test_can_tx_id_range();
	test_tx_drop_counter();
	test_txdrop_notice();
	test_i2c_scan_bus_shorted();
	test_payload_wire_clamp();
	test_ok_overflow();
	test_plot_registration_guards();
	test_argument_limits();
	test_can_argument_limits();
	test_silent_lines_and_init();
	test_plot_rebroadcast_period();
	test_plot_body_grammar();
	test_plot_sid_conflict();
	test_plot_registry_full();
	test_plot_field_limit();
	test_overflow_then_valid();
	test_hex_resp_clamp();
	test_zero_size_resp();
	test_can_queue_bounds();
	test_unterminated_ok_payload();
	test_err_code_clamp();
	test_info_extra();
	test_spi_paths();
	test_i2c_short_read();
	test_can_partial_fill();
	test_can_id_mask();
	test_uart_read_overreport();
	test_uart_read_error();
	test_refused_definition();
	test_refused_notices();
	test_stop_from_handler();
	test_held_reply();
	test_clockless_port();
	test_plot_name_uniqueness();
	test_plot_unit_charset();
	test_registry_limits();   // last: permanently fills the registry table

	printf("\n%d/%d checks passed\n", g_total - g_fail, g_total);
	return g_fail == 0 ? 0 : 1;
}
