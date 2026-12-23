# Host-compiled unit tests for the portable monitor module (SPEC 5 acceptance).
#
# `make` builds and is ready to run; `make run` (or the pytest wrapper) executes the
# binary. The monitor core must compile clean under -Wall -Wextra -Werror.
#
# Cross-compile sanity: the same sources must also compile for the target. We do not
# require an ARM toolchain to be installed, but if it is you can syntax-check with:
#
#   make arm-check    # arm-none-eabi-gcc on PATH, or ARM_CC=<path>; compile-only, no link
#
# The ARM flags below mirror a Cortex-M4F build (adjust -mcpu/-mfpu for your part).

CC      ?= gcc
CXX     ?= g++
CSTD    := -std=c99
WARN    := -Wall -Wextra -Werror
BUSES   := -DMON_CAN_BUSES=2   # two buses, so can<n> is testable
CFLAGS  := $(CSTD) $(WARN) -O2 -g -I.. $(BUSES)

MONITOR_SRC := ../monitor/monitor.c ../monitor/monitor_cmds.c
TEST_SRC    := fake_shims.c test_monitor.c
SRC         := $(MONITOR_SRC) $(TEST_SRC)

BIN := test_monitor

ARM_CC    ?= arm-none-eabi-gcc
ARM_FLAGS := $(CSTD) $(WARN) -O2 -mcpu=cortex-m4 -mthumb \
             -mfloat-abi=hard -mfpu=fpv4-sp-d16 -ffreestanding -I..

SAN_BIN   := test_monitor_asan
SAN_FLAGS := $(CSTD) $(WARN) -O1 -g -I.. -fsanitize=address,undefined \
             -fno-sanitize-recover=all -fno-omit-frame-pointer $(BUSES)

# The opt-in MON_NO_<FAMILY> flags: test_families.c built once per flag and once with all
# five. `families-asan` is the same set under the sanitizers.
FAMILIES   := CAN I2C SPI GPIO ADC ALL
FAM_ALL    := -DMON_NO_CAN -DMON_NO_I2C -DMON_NO_SPI -DMON_NO_GPIO -DMON_NO_ADC
FAM_SRC    := $(MONITOR_SRC) fake_shims.c test_families.c

.PHONY: all run asan arm-check clean families families-asan port-template cpp

all: $(BIN)

$(BIN): $(SRC) ../monitor/monitor.h
	$(CC) $(CFLAGS) -o $@ $(SRC)

run: $(BIN)
	./$(BIN)

# The same suite under AddressSanitizer + UBSan. The parser is fed untrusted UART bytes,
# so an out-of-bounds read here is a real defect on the target, not a test artifact - and
# two such reads (a plot body ending at its type separator, and an over-reporting
# uart_read shim) were invisible to the plain -O2 build because they read adjacent memory
# without faulting. Kept a separate target so the default build stays dependency-free.
$(SAN_BIN): $(SRC) ../monitor/monitor.h
	$(CC) $(SAN_FLAGS) -o $@ $(SRC)

asan: $(SAN_BIN)
	./$(SAN_BIN)

families: $(FAM_SRC) ../monitor/monitor.h
	@set -e; for f in $(FAMILIES); do \
		$(CC) $(CFLAGS) $$(if [ $$f = ALL ]; then echo "$(FAM_ALL)"; else echo -DMON_NO_$$f; fi) \
			-o test_families_$$f $(FAM_SRC); \
		echo "== MON_NO_$$f"; ./test_families_$$f; \
	done

families-asan: $(FAM_SRC) ../monitor/monitor.h
	@set -e; for f in $(FAMILIES); do \
		$(CC) $(SAN_FLAGS) $$(if [ $$f = ALL ]; then echo "$(FAM_ALL)"; else echo -DMON_NO_$$f; fi) \
			-o test_families_asan_$$f $(FAM_SRC); \
		echo "== MON_NO_$$f"; ./test_families_asan_$$f; \
	done

# The port template with every shim block enabled, copied beside monitor.h as monitor_port.c
# the way INTEGRATION.md says and built from there, then the same checks over the weak
# defaults alone. -Wmissing-prototypes catches a shim the template still
# defines after monitor.h dropped it.
TPL_SRC   := ../monitor/port_template/monitor_port.c.txt
TPL_DIR   := port_build
TPL_FLAGS := $(CSTD) $(WARN) -Wmissing-prototypes -O2

port-template: $(MONITOR_SRC) $(TPL_SRC) test_port_template.c ../monitor/monitor.h
	rm -rf $(TPL_DIR)
	mkdir $(TPL_DIR)
	cp ../monitor/monitor.h $(MONITOR_SRC) $(TPL_DIR)/
	cp $(TPL_SRC) $(TPL_DIR)/monitor_port.c
	$(CC) $(TPL_FLAGS) -DMON_TEMPLATE_ALL -o test_port_template $(TPL_DIR)/monitor.c \
		$(TPL_DIR)/monitor_cmds.c $(TPL_DIR)/monitor_port.c test_port_template.c
	./test_port_template
	$(CC) $(TPL_FLAGS) -o test_port_weak $(MONITOR_SRC) test_port_template.c
	./test_port_weak

# A C++ application against the C module: it calls the API, registers a handler and
# overrides a weak shim. The port template is built as C++ too, as an Arduino port must be.
CXXFLAGS := -std=c++11 $(WARN) -O2 -I../monitor

cpp: $(MONITOR_SRC) $(TPL_SRC) test_cpp.cpp ../monitor/monitor.h
	$(CC) $(CSTD) $(WARN) -O2 -c ../monitor/monitor.c -o cpp_monitor.o
	$(CC) $(CSTD) $(WARN) -O2 -c ../monitor/monitor_cmds.c -o cpp_monitor_cmds.o
	$(CXX) $(CXXFLAGS) -x c++ -c $(TPL_SRC) -o cpp_monitor_port.o
	$(CXX) $(CXXFLAGS) -c test_cpp.cpp -o cpp_test.o
	$(CXX) -o test_cpp cpp_test.o cpp_monitor.o cpp_monitor_cmds.o cpp_monitor_port.o
	./test_cpp

# Compile-only check that the portable core builds for the target (no linking, no libc).
arm-check:
	$(ARM_CC) $(ARM_FLAGS) -c $(MONITOR_SRC)
	$(ARM_CC) $(ARM_FLAGS) -I../monitor -DMON_TEMPLATE_ALL -x c -c $(TPL_SRC) -o monitor_port.o
	@rm -f monitor.o monitor_cmds.o monitor_port.o
	@echo "arm-none-eabi compile check passed"

clean:
	rm -f $(BIN) $(SAN_BIN) test_families_* test_port_template test_port_weak test_cpp *.o
	rm -rf $(TPL_DIR)
