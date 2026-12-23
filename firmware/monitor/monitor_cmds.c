// monitor_cmds.c - built-in command handlers and dispatch table.
//
// Two-level dispatch: the first token selects a family (can/i2c/spi/gpio/adc) and the
// second a sub-command; ping/info are single-level. Application commands registered via
// monitor_register() match on the first token only. Each handler writes just the OK
// payload into resp (no "<seq OK" prefix, no newline) and returns 0, or a MONITOR_ERR_*
// code. All bus work goes through the shims in monitor.h; a project that omits a shim
// gets the weak default at the bottom of this file, which answers ERR 7 nosup. A family
// dropped with -DMON_NO_<FAMILY> (monitor.h) is one table row answering ERR 7 nosup.

#include "monitor.h"

#include <string.h>

#define MON_MAX_DATA 128   // max payload bytes carried by one i2c/spi command line

// Bound a variable-length payload by the wire, not the caller's buffer: one that merely
// fits `resp` could still blow the line limit at a long seq, so the same answer would be OK
// at seq 1 and ERR 8 at seq 65535.
static size_t wire_max(size_t resp_max) {
	return resp_max < MON_OK_PAYLOAD_MAX + 1 ? resp_max : MON_OK_PAYLOAD_MAX + 1;
}

#if defined(MON_NO_CAN) || defined(MON_NO_I2C) || defined(MON_NO_SPI) || \
	defined(MON_NO_GPIO) || defined(MON_NO_ADC)
// Every command of a family dropped at build time.
static int cmd_nosup(int argc, char **argv, char *resp, size_t resp_max) {
	(void)argc; (void)argv; (void)resp; (void)resp_max;
	return MONITOR_ERR_NOSUP;
}
#endif

#ifndef MON_NO_CAN

// --- CAN software filter (`can filter`) -----------------------------------------------
// Software only, in every form: the monitor observes and never reprograms a hardware filter
// the firmware relies on (SPEC 5.3).

enum filt_mode { FILT_ALL, FILT_NONE, FILT_MASK };
static struct {
	uint8_t  mode;   // enum filt_mode; zero-initialised, and FILT_ALL is 0: "all" at boot
	bool     ext;    // FILT_MASK passes only extended frames if set, only standard if not
	uint32_t id;
	uint32_t mask;
} g_filt[MON_CAN_BUSES];   // index bus-1

bool monitor_can_filter_pass(uint8_t bus, uint32_t id, bool ext) {
	if (bus < 1 || bus > MON_CAN_BUSES) {
		return false;
	}
	switch (g_filt[bus - 1].mode) {
		case FILT_ALL:  return true;
		case FILT_NONE: return false;
		default:        return ext == g_filt[bus - 1].ext &&
							   (id & g_filt[bus - 1].mask) == (g_filt[bus - 1].id & g_filt[bus - 1].mask);
	}
}

// The bus a `can` family token selects: "can" is bus 1, "can<d>" is bus d.
// Returns 0 for a digit outside 1..MON_CAN_BUSES, which every handler answers with badarg.
// The dispatcher has already matched the token's shape, so argv[0][3] is NUL or a digit.
static uint8_t can_bus_of(const char *family) {
	if (family[3] == '\0') {
		return 1;
	}
	uint8_t bus = (uint8_t)(family[3] - '0');
	return (bus >= 1 && bus <= MON_CAN_BUSES) ? bus : 0;
}

// Parse a CAN flags token (any of 'x','r'). Returns 0 on success.
static int parse_can_flags(const char *tok, bool *ext, bool *rtr) {
	*ext = false;
	*rtr = false;
	for (; *tok; tok++) {
		if (*tok == 'x') {
			*ext = true;
		} else if (*tok == 'r') {
			*rtr = true;
		} else {
			return -1;
		}
	}
	return 0;
}

#endif // MON_NO_CAN

#if !defined(MON_NO_I2C) || !defined(MON_NO_SPI)
// Hex-encode, in place, the `len` bytes a shim read into the start of `resp`.
// read_into_resp has already checked that the digits and the NUL fit.
static void hex_resp_in_place(char *resp, size_t len) {
	resp[mon_hex_encode((const uint8_t *)resp, len, resp)] = '\0';
}

// Point a shim's read buffer at `resp`, zeroed first: a shim's unreported short read must
// not put residue on the wire as bus data. NULL if the `n` bytes' hex answer plus its NUL
// fits neither `resp` nor the wire (MON_OK_PAYLOAD_MAX): refused whole, never cut.
static uint8_t *read_into_resp(char *resp, size_t resp_max, size_t n) {
	if (2 * n >= wire_max(resp_max)) {
		return NULL;
	}
	memset(resp, 0, n);
	return (uint8_t *)resp;
}
#endif

// --- ping / info --------------------------------------------------------------------

static int cmd_ping(int argc, char **argv, char *resp, size_t resp_max) {
	(void)argc; (void)argv;   // extra tokens are tolerated on purpose (SPEC 2.4 leniency)
	const monitor_port_t *p = monitor_active_port();
	const char *name = (p && p->name) ? p->name : "monitor";
	mon_buf_t b;
	mon_buf_init(&b, resp, wire_max(resp_max));
	mon_put_str(&b, "monitor ");
	mon_put_u32(&b, MONITOR_PROTO_VERSION);
	mon_put_ch(&b, ' ');
	mon_put_str(&b, name);
	return b.over ? MONITOR_ERR_OVERFLOW : 0;   // never a cut name as OK (SPEC 2.3)
}

static int cmd_info(int argc, char **argv, char *resp, size_t resp_max) {
	(void)argc; (void)argv;   // extra tokens are tolerated on purpose (SPEC 2.4 leniency)
	const monitor_port_t *p = monitor_active_port();
	uint32_t up = (p && p->tick_ms) ? p->tick_ms() : 0;
	mon_buf_t b;
	mon_buf_init(&b, resp, resp_max);
	mon_put_str(&b, "up=");
	mon_put_u32(&b, up);
	mon_put_str(&b, " can=");
	mon_put_u32(&b, MON_CAN_BUSES);
	mon_put_str(&b, " mon=" MONITOR_VERSION);
	uint32_t dropped = monitor_tx_dropped();
	if (dropped != 0) {
		mon_put_str(&b, " txdrop=");
		mon_put_u32(&b, dropped);
	}
	char extra[64];
	extra[0] = '\0';
	// Hand the shim one byte less than the buffer and terminate the last byte
	// ourselves, in case a port fills all `max` bytes without a NUL.
	int extra_rc = mon_info_extra(extra, sizeof extra - 1);
	extra[sizeof extra - 1] = '\0';
	if (extra_rc == 0 && extra[0]) {
		mon_put_ch(&b, ' ');
		mon_put_str(&b, extra);
	}
	return 0;
}

// --- CAN ----------------------------------------------------------------------------

#ifndef MON_NO_CAN

static int cmd_can_tx(int argc, char **argv, char *resp, size_t resp_max) {
	(void)resp; (void)resp_max;
	// argv: can tx <id> <data|-> [flags]
	if (argc < 4 || argc > 5) {
		return MONITOR_ERR_BADARG;
	}
	mon_can_frame_t f;
	memset(&f, 0, sizeof f);
	f.bus = can_bus_of(argv[0]);
	if (f.bus == 0 || mon_parse_hex_u32(argv[2], &f.id) != 0) {
		return MONITOR_ERR_BADARG;
	}
	if (argc == 5) {
		if (parse_can_flags(argv[4], &f.ext, &f.rtr) != 0) {
			return MONITOR_ERR_BADARG;
		}
	}
	if (f.id > (f.ext ? 0x1FFFFFFFu : 0x7FFu)) {
		return MONITOR_ERR_BADARG;   // 11-bit standard id, 29-bit with the x flag
	}
	if (f.rtr) {
		// Data token is a single decimal DLC digit for RTR requests.
		uint32_t dlc;
		if (mon_parse_dec_u32(argv[3], &dlc) != 0 || dlc > 8) {
			return MONITOR_ERR_BADARG;
		}
		f.dlc = (uint8_t)dlc;
	} else if (strcmp(argv[3], "-") == 0) {
		f.dlc = 0;
	} else {
		size_t len;
		if (mon_hex_decode(argv[3], f.data, sizeof f.data, &len) != 0 || len > 8) {
			return MONITOR_ERR_BADARG;
		}
		f.dlc = (uint8_t)len;
	}
	return mon_can_tx(&f);
}

static int cmd_can_filter(int argc, char **argv, char *resp, size_t resp_max) {
	(void)resp; (void)resp_max;
	// argv: can filter all|none | can filter <id> <mask> [flags]
	uint8_t bus = can_bus_of(argv[0]);
	if (bus == 0) {
		return MONITOR_ERR_BADARG;
	}
	if (argc == 3) {
		if (strcmp(argv[2], "all") == 0) {
			g_filt[bus - 1].mode = FILT_ALL;
			return 0;
		}
		if (strcmp(argv[2], "none") == 0) {
			g_filt[bus - 1].mode = FILT_NONE;
			return 0;
		}
		return MONITOR_ERR_BADARG;
	}
	if (argc == 4 || argc == 5) {
		uint32_t id, mask;
		bool ext = false, rtr = false;
		if (mon_parse_hex_u32(argv[2], &id) != 0 ||
			mon_parse_hex_u32(argv[3], &mask) != 0) {
			return MONITOR_ERR_BADARG;
		}
		if (argc == 5 && parse_can_flags(argv[4], &ext, &rtr) != 0) {
			return MONITOR_ERR_BADARG;
		}
		// Filter matching is (rx_id & mask) == (id & mask) only, so there is
		// nowhere for an `r` flag to go; refuse it rather than silently no-op.
		if (rtr) {
			return MONITOR_ERR_BADARG;
		}
		g_filt[bus - 1].mode = FILT_MASK;
		g_filt[bus - 1].ext = ext;
		g_filt[bus - 1].id = id;
		g_filt[bus - 1].mask = mask;
		return 0;
	}
	return MONITOR_ERR_BADARG;
}

static int cmd_can_stat(int argc, char **argv, char *resp, size_t resp_max) {
	(void)argc;   // extra tokens are tolerated on purpose (SPEC 2.4 leniency)
	uint8_t bus = can_bus_of(argv[0]);
	if (bus == 0) {
		return MONITOR_ERR_BADARG;
	}
	uint32_t rx = 0, tx = 0, err = 0;
	const char *state = "active";
	int code = mon_can_stat(bus, &rx, &tx, &err, &state);
	if (code != 0) {
		return code;
	}
	if (state == NULL) {
		state = "active";   // a shim may answer 0 and leave a NULL behind
	}
	mon_buf_t b;
	mon_buf_init(&b, resp, wire_max(resp_max));
	mon_put_str(&b, "rx=");
	mon_put_u32(&b, rx);
	mon_put_str(&b, " tx=");
	mon_put_u32(&b, tx);
	mon_put_str(&b, " err=");
	mon_put_u32(&b, err);
	mon_put_str(&b, " state=");
	mon_put_str(&b, state);
	return b.over ? MONITOR_ERR_OVERFLOW : 0;   // never a cut state as OK (SPEC 2.3)
}

#endif // MON_NO_CAN

// --- I2C ----------------------------------------------------------------------------

#ifndef MON_NO_I2C

static int cmd_i2c_scan(int argc, char **argv, char *resp, size_t resp_max) {
	(void)argc; (void)argv;
	// 7-bit address sweep 0x08..0x77; zero-length probe ACK means present, NACK absent.
	// Any other probe result (NOSUP from the weak default, BUSERR, TIMEOUT, BUSY) means the
	// bus could not be probed, so the scan ends with that code rather than an empty OK.
	//
	// Clamp against the wire budget, not the caller's buffer: a list that merely
	// fits `resp` can still blow the line limit, and emit_ok would then answer
	// ERR 8 with no addresses at all. The case that produces a full list (SDA
	// stuck low, all 112 addresses ACK) is exactly the fault `i2c scan` is run to
	// diagnose, so a truncated whole-token list, marked with `...`, beats an empty error.
	resp_max = wire_max(resp_max);
	size_t pos = 0;
	for (uint8_t addr = 0x08; addr <= 0x77; addr++) {
		int code = mon_i2c_xfer(addr, NULL, 0, NULL, 0);
		if (code != 0 && code != MONITOR_ERR_NACK) {
			return code;
		}
		if (code == 0) {
			if ((pos == 0 ? 2u : 3u) >= resp_max - pos) {
				// The next token does not fit whole: end the list with a "..." token,
				// dropping whole addresses until the marker fits (SPEC 4, i2c scan).
				while (pos != 0 && pos + 5 > resp_max) {
					pos = pos >= 3 ? pos - 3 : 0;
				}
				if (pos + 4 <= resp_max) {
					memcpy(resp + pos, pos != 0 ? " ..." : "...", pos != 0 ? 5u : 4u);
				}
				break;
			}
			if (pos != 0) {
				resp[pos++] = ' ';
			}
			pos += mon_hex_encode(&addr, 1, resp + pos);
			resp[pos] = '\0';
		}
	}
	return 0;
}

static int cmd_i2c_wr(int argc, char **argv, char *resp, size_t resp_max) {
	(void)resp; (void)resp_max;
	if (argc != 4) {
		return MONITOR_ERR_BADARG;
	}
	uint32_t addr;
	uint8_t *wr = (uint8_t *)argv[3];   // decoded in place, into its own token
	size_t wr_len;
	if (mon_parse_hex_u32(argv[2], &addr) != 0 || addr > 0x7F) {
		return MONITOR_ERR_BADARG;
	}
	if (mon_hex_decode(argv[3], wr, MON_MAX_DATA, &wr_len) != 0) {
		return MONITOR_ERR_BADARG;
	}
	return mon_i2c_xfer((uint8_t)addr, wr, wr_len, NULL, 0);
}

static int cmd_i2c_rd(int argc, char **argv, char *resp, size_t resp_max) {
	if (argc != 4) {
		return MONITOR_ERR_BADARG;
	}
	uint32_t addr, n;
	if (mon_parse_hex_u32(argv[2], &addr) != 0 || addr > 0x7F) {
		return MONITOR_ERR_BADARG;
	}
	if (mon_parse_dec_u32(argv[3], &n) != 0 || n < 1 || n > 64) {
		return MONITOR_ERR_BADARG;
	}
	uint8_t *rd = read_into_resp(resp, resp_max, n);
	if (rd == NULL) {
		return MONITOR_ERR_OVERFLOW;
	}
	int code = mon_i2c_xfer((uint8_t)addr, NULL, 0, rd, n);
	if (code != 0) {
		return code;
	}
	hex_resp_in_place(resp, n);
	return 0;
}

static int cmd_i2c_wrrd(int argc, char **argv, char *resp, size_t resp_max) {
	if (argc != 5) {
		return MONITOR_ERR_BADARG;
	}
	uint32_t addr, n;
	uint8_t *wr = (uint8_t *)argv[3];   // decoded in place, see cmd_i2c_wr
	size_t wr_len;
	if (mon_parse_hex_u32(argv[2], &addr) != 0 || addr > 0x7F) {
		return MONITOR_ERR_BADARG;
	}
	if (mon_hex_decode(argv[3], wr, MON_MAX_DATA, &wr_len) != 0) {
		return MONITOR_ERR_BADARG;
	}
	if (mon_parse_dec_u32(argv[4], &n) != 0 || n < 1 || n > 64) {
		return MONITOR_ERR_BADARG;
	}
	uint8_t *rd = read_into_resp(resp, resp_max, n);
	if (rd == NULL) {
		return MONITOR_ERR_OVERFLOW;
	}
	int code = mon_i2c_xfer((uint8_t)addr, wr, wr_len, rd, n);
	if (code != 0) {
		return code;
	}
	hex_resp_in_place(resp, n);
	return 0;
}

#endif // MON_NO_I2C

// --- SPI ----------------------------------------------------------------------------

#ifndef MON_NO_SPI

static int cmd_spi_xfer(int argc, char **argv, char *resp, size_t resp_max) {
	if (argc != 4) {
		return MONITOR_ERR_BADARG;
	}
	uint8_t *tx = (uint8_t *)argv[3];   // decoded in place, into its own token
	size_t len;
	if (mon_hex_decode(argv[3], tx, MON_MAX_DATA, &len) != 0) {
		return MONITOR_ERR_BADARG;
	}
	uint8_t *rx = read_into_resp(resp, resp_max, len);   // separate from tx: argv is g_line
	if (rx == NULL) {
		return MONITOR_ERR_OVERFLOW;
	}
	int code = mon_spi_xfer(argv[2], tx, rx, len);
	if (code != 0) {
		return code;
	}
	hex_resp_in_place(resp, len);
	return 0;
}

#endif // MON_NO_SPI

// --- GPIO ---------------------------------------------------------------------------

#ifndef MON_NO_GPIO

static int cmd_gpio_set(int argc, char **argv, char *resp, size_t resp_max) {
	(void)resp; (void)resp_max;
	if (argc != 4) {
		return MONITOR_ERR_BADARG;
	}
	bool level;
	if (strcmp(argv[3], "0") == 0) {
		level = false;
	} else if (strcmp(argv[3], "1") == 0) {
		level = true;
	} else {
		return MONITOR_ERR_BADARG;
	}
	return mon_gpio_set(argv[2], level);
}

static int cmd_gpio_get(int argc, char **argv, char *resp, size_t resp_max) {
	if (argc != 3) {
		return MONITOR_ERR_BADARG;
	}
	bool level = false;
	int code = mon_gpio_get(argv[2], &level);
	if (code != 0) {
		return code;
	}
	mon_buf_t b;
	mon_buf_init(&b, resp, resp_max);
	mon_put_ch(&b, level ? '1' : '0');
	return 0;
}

#endif // MON_NO_GPIO

// --- ADC ----------------------------------------------------------------------------

#ifndef MON_NO_ADC

static int cmd_adc_read(int argc, char **argv, char *resp, size_t resp_max) {
	if (argc != 3) {
		return MONITOR_ERR_BADARG;
	}
	int32_t raw = 0, mv = INT32_MIN;
	int code = mon_adc_read(argv[2], &raw, &mv);
	if (code != 0) {
		return code;
	}
	mon_buf_t b;
	mon_buf_init(&b, resp, resp_max);
	mon_put_str(&b, "raw=");
	mon_put_s32(&b, raw);
	if (mv != INT32_MIN) {
		mon_put_str(&b, " mv=");
		mon_put_s32(&b, mv);
	}
	return 0;
}

#endif // MON_NO_ADC

// --- dispatch table -----------------------------------------------------------------

typedef struct {
	const char       *c1;   // first token (command family)
	const char       *c2;   // second token, or NULL for single-level commands
	monitor_handler_t fn;
} cmd_row_t;

// A row with c2 NULL matches on the first token alone: ping/info, and the one nosup row
// standing in for a family dropped at build time.
static const cmd_row_t g_cmds[] = {
	{"ping", NULL,     cmd_ping},
	{"info", NULL,     cmd_info},
#ifdef MON_NO_CAN
	{"can",  NULL,     cmd_nosup},
#else
	{"can",  "tx",     cmd_can_tx},
	{"can",  "filter", cmd_can_filter},
	{"can",  "stat",   cmd_can_stat},
#endif
#ifdef MON_NO_I2C
	{"i2c",  NULL,     cmd_nosup},
#else
	{"i2c",  "scan",   cmd_i2c_scan},
	{"i2c",  "wr",     cmd_i2c_wr},
	{"i2c",  "rd",     cmd_i2c_rd},
	{"i2c",  "wrrd",   cmd_i2c_wrrd},
#endif
#ifdef MON_NO_SPI
	{"spi",  NULL,     cmd_nosup},
#else
	{"spi",  "xfer",   cmd_spi_xfer},
#endif
#ifdef MON_NO_GPIO
	{"gpio", NULL,     cmd_nosup},
#else
	{"gpio", "set",    cmd_gpio_set},
	{"gpio", "get",    cmd_gpio_get},
#endif
#ifdef MON_NO_ADC
	{"adc",  NULL,     cmd_nosup},
#else
	{"adc",  "read",   cmd_adc_read},
#endif
};
#define CMD_COUNT (sizeof g_cmds / sizeof g_cmds[0])

// --- application command registry ---------------------------------------------------

#define MON_REG_SLOTS 8

static struct {
	const char       *name;
	monitor_handler_t fn;
} g_reg[MON_REG_SLOTS];
static int g_reg_count;

bool monitor_register(const char *name, monitor_handler_t fn) {
	if (name == NULL || fn == NULL) {
		return false;
	}
	for (int i = 0; i < g_reg_count; i++) {
		if (strcmp(g_reg[i].name, name) == 0) {
			return false;   // no duplicates
		}
	}
	if (g_reg_count >= MON_REG_SLOTS) {
		return false;
	}
	g_reg[g_reg_count].name = name;
	g_reg[g_reg_count].fn = fn;
	g_reg_count++;
	return true;
}

// A family token matches its table name exactly, or, for "can", with one digit
// appended. The digit's range is the handler's to check, so "can0" reaches
// cmd_can_* and answers badarg rather than badcmd.
static bool family_match(const char *tok, const char *family) {
	if (strcmp(tok, family) == 0) {
		return true;
	}
	return strcmp(family, "can") == 0 && strncmp(tok, "can", 3) == 0 &&
		   tok[3] >= '0' && tok[3] <= '9' && tok[4] == '\0';
}

int monitor_dispatch(int argc, char **argv, char *resp, size_t resp_max) {
	// Two-level builtins first (so "can tx" is not shadowed by anything).
	if (argc >= 2) {
		for (size_t i = 0; i < CMD_COUNT; i++) {
			if (g_cmds[i].c2 && family_match(argv[0], g_cmds[i].c1) &&
				strcmp(argv[1], g_cmds[i].c2) == 0) {
				return g_cmds[i].fn(argc, argv, resp, resp_max);
			}
		}
	}
	// Single-level builtins (ping/info, and the nosup row of a dropped family, which
	// must also take `can2`).
	for (size_t i = 0; i < CMD_COUNT; i++) {
		if (g_cmds[i].c2 == NULL && family_match(argv[0], g_cmds[i].c1)) {
			return g_cmds[i].fn(argc, argv, resp, resp_max);
		}
	}
	// Application commands: match on the first token only.
	for (int i = 0; i < g_reg_count; i++) {
		if (strcmp(argv[0], g_reg[i].name) == 0) {
			return g_reg[i].fn(argc, argv, resp, resp_max);
		}
	}
	return MONITOR_ERR_BADCMD;
}

// --- weak default shims ---------------------------------------------------------------
// A project overrides only the buses it has; everything else degrades to ERR 7 nosup.

MON_WEAK int mon_can_tx(const mon_can_frame_t *f) {
	(void)f;
	return MONITOR_ERR_NOSUP;
}
MON_WEAK int mon_can_stat(uint8_t bus, uint32_t *rx, uint32_t *tx, uint32_t *err,
						  const char **state) {
	(void)bus; (void)rx; (void)tx; (void)err; (void)state;
	return MONITOR_ERR_NOSUP;
}
MON_WEAK int mon_i2c_xfer(uint8_t addr7, const uint8_t *wr, size_t wr_len,
						  uint8_t *rd, size_t rd_len) {
	(void)addr7; (void)wr; (void)wr_len; (void)rd; (void)rd_len;
	return MONITOR_ERR_NOSUP;
}
MON_WEAK int mon_spi_xfer(const char *cs_name, const uint8_t *tx,
						  uint8_t *rx, size_t len) {
	(void)cs_name; (void)tx; (void)rx; (void)len;
	return MONITOR_ERR_NOSUP;
}
MON_WEAK int mon_gpio_set(const char *name, bool level) {
	(void)name; (void)level;
	return MONITOR_ERR_NOSUP;
}
MON_WEAK int mon_gpio_get(const char *name, bool *level) {
	(void)name; (void)level;
	return MONITOR_ERR_NOSUP;
}
MON_WEAK int mon_adc_read(const char *name, int32_t *raw, int32_t *mv) {
	(void)name; (void)raw; (void)mv;
	return MONITOR_ERR_NOSUP;
}
MON_WEAK int mon_info_extra(char *buf, size_t max) {
	(void)buf; (void)max;
	return MONITOR_ERR_NOSUP;
}
