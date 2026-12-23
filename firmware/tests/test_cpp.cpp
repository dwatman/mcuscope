// test_cpp.cpp - a C++ application linked against the C monitor (Makefile `cpp`): API
// calls, a registered handler, a weak shim overridden from C++, and a port file built as
// C++. Without the extern "C" guard in monitor.h none of it links, or the override is lost.

#include "monitor.h"

#include <cstdio>
#include <cstring>

void monitor_port_init();   // the port template, compiled as C++

static char g_tx[1024];
static const char *g_rx = "";
static int g_total;
static int g_fail;

static size_t uart_read(uint8_t *buf, size_t max) {
	size_t n = std::strlen(g_rx);
	if (n > max) {
		n = max;
	}
	std::memcpy(buf, g_rx, n);
	g_rx += n;
	return n;
}

static bool uart_write(const uint8_t *buf, size_t len) {
	size_t used = std::strlen(g_tx);
	if (used + len >= sizeof g_tx) {
		return false;
	}
	std::memcpy(g_tx + used, buf, len);
	g_tx[used + len] = '\0';
	return true;
}

static uint32_t tick_ms() {
	return 7;
}

int mon_gpio_get(const char *name, bool *level) {
	*level = std::strcmp(name, "led") == 0;
	return 0;
}

static int cmd_hello(int, char **, char *resp, size_t resp_max) {
	std::snprintf(resp, resp_max, "cpp");
	return 0;
}

static void expect(const char *label, const char *want) {
	g_total++;
	if (std::strcmp(g_tx, want) != 0) {
		g_fail++;
		std::printf("FAIL %s\n  want: [%s]\n  got:  [%s]\n", label, want, g_tx);
	} else {
		std::printf("ok   %s\n", label);
	}
	g_tx[0] = '\0';
}

static void expect_cmd(const char *line, const char *want) {
	g_rx = line;
	monitor_poll();
	expect(line, want);
}

int main() {
	monitor_port_init();
	static const monitor_port_t port = {uart_read, uart_write, tick_ms, "cppmon"};
	monitor_init(&port);
	monitor_register("hello", cmd_hello);

	expect_cmd(">1 ping\n", "<1 OK monitor 1 cppmon\n");
	expect_cmd(">2 hello\n", "<2 OK cpp\n");
	expect_cmd(">3 gpio get led\n", "<3 OK 1\n");
	expect_cmd(">4 gpio set led 1\n", "<4 ERR 7 nosup\n");
	monitor_eventf("p %lu v=%d", 7ul, -3);
	expect("eventf", "!p 7 v=-3\n");
	monitor_mark("from cpp");
	expect("mark", "!m @7 from cpp\n");

	std::printf("\n%d/%d checks passed\n", g_total - g_fail, g_total);
	return g_fail == 0 ? 0 : 1;
}
