"""Run the firmware monitor's host-compiled C test suite from pytest.

This shells out to `make -C firmware/tests run`, which builds monitor.c/monitor_cmds.c
plus the fake shims and the test driver (gcc, -Wall -Wextra -Werror) and executes the
binary, and then to `make asan` for the same suite under AddressSanitizer + UBSan;
`make families` does the same for each MON_NO_<FAMILY> build. The C driver returns
non-zero if any check fails. Skipped cleanly when no C compiler or make is
available (e.g. a bare Windows box without a toolchain), so the Python suite still passes
there.

`make port-template` builds the shipped port template with every shim block enabled, from a
copy beside monitor.h; `make cpp` links a C++ application against the module.

`make arm-check` is deliberately not run here: it needs arm-none-eabi-gcc, which no developer
box is required to have, so a pytest case would skip on nearly every machine. CI's
`firmware-arm` job runs it.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from mcuscope import __version__
from tests.support import CHILD_TEXT

REPO_ROOT = Path(__file__).resolve().parents[2]
MONITOR = REPO_ROOT / "firmware" / "monitor"
FW_TESTS = REPO_ROOT / "firmware" / "tests"

# Same flags firmware/tests/Makefile's asan target uses, for the can-we-even-link probe.
SAN_FLAGS = ["-fsanitize=address,undefined", "-fno-sanitize-recover=all"]


def _cc() -> str | None:
    """An available C compiler, or None. Not `cc` unconditionally: the symlink may not exist."""
    if shutil.which("make") is None:
        return None
    return next((c for c in ("cc", "gcc", "clang") if shutil.which(c)), None)


CC = _cc()
CXX = next((c for c in ("c++", "g++", "clang++") if shutil.which(c)), None)
needs_toolchain = pytest.mark.skipif(CC is None, reason="no C compiler / make on PATH")


_SUMMARY_RE = re.compile(r"^(\d+)/(\d+) checks passed$", re.MULTILINE)


def _make(target: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["make", "-C", str(FW_TESTS), target, f"CC={CC}", f"CXX={CXX}"],
        capture_output=True,
        **CHILD_TEXT,
    )


def _assert_all_checks_ran(
    proc: subprocess.CompletedProcess[str], what: str, runs: int = 1
) -> None:
    """Fail unless each of `runs` C drivers printed a summary saying every check passed.

    Make's exit code alone is not enough: a `make` that decides the binary is up to date, a
    driver that exits before reaching main's checks, or an empty suite all exit 0. Mirrors
    the count guard in test_webui_js.py.
    """
    out = f"{proc.stdout}\n{proc.stderr}"
    if proc.returncode != 0:
        pytest.fail(f"{what} failed:\n{out}")
    matches = _SUMMARY_RE.findall(proc.stdout)
    if len(matches) != runs:
        pytest.fail(f"{what}: {len(matches)} of {runs} '<n>/<n> checks passed' summaries:\n{out}")
    for passed, total in matches:
        if int(total) == 0 or passed != total:
            pytest.fail(f"{what}: {passed}/{total} checks passed:\n{out}")


@needs_toolchain
def test_firmware_monitor_c_suite() -> None:
    _assert_all_checks_ran(_make("run"), "firmware monitor C tests")


def _skip_without_sanitizers(tmp_path: Path) -> None:
    probe = tmp_path / "probe.c"
    probe.write_text("int main(void) { return 0; }\n", newline="")
    linkable = subprocess.run(
        [CC, *SAN_FLAGS, str(probe), "-o", str(tmp_path / "probe")],
        capture_output=True,
    )
    if linkable.returncode != 0:
        pytest.skip(f"{CC} cannot link a sanitized build (MinGW-w64 ships no ASan runtime)")


@needs_toolchain
def test_firmware_monitor_c_suite_under_sanitizers(tmp_path: Path) -> None:
    # The parser is fed untrusted UART bytes, so an out-of-bounds read here is a defect on
    # the target rather than a test artifact - and two of them read adjacent memory without
    # faulting, so the plain -O2 build saw nothing (firmware/tests/Makefile records both).
    _skip_without_sanitizers(tmp_path)
    _assert_all_checks_ran(_make("asan"), "firmware monitor C tests under ASan/UBSan")


# MON_NO_CAN, _I2C, _SPI, _GPIO, _ADC, and all five together.
FAMILY_BUILDS = 6


@needs_toolchain
def test_firmware_family_flags() -> None:
    _assert_all_checks_ran(_make("families"), "MON_NO_<FAMILY> builds", runs=FAMILY_BUILDS)


@needs_toolchain
def test_firmware_family_flags_under_sanitizers(tmp_path: Path) -> None:
    _skip_without_sanitizers(tmp_path)
    _assert_all_checks_ran(
        _make("families-asan"), "MON_NO_<FAMILY> builds under ASan/UBSan", runs=FAMILY_BUILDS
    )


@needs_toolchain
def test_port_template_matches_the_shim_contract() -> None:
    # The template with all six shim blocks enabled, then the weak defaults alone.
    _assert_all_checks_ran(_make("port-template"), "port template build check", runs=2)


def test_port_template_enables_every_shim_the_header_declares() -> None:
    # `make port-template` compiles only what MON_TEMPLATE_ALL enables, so a block guarded any
    # other way, or a shim missing from the template, would pass it unchecked.
    header = (REPO_ROOT / "firmware" / "monitor" / "monitor.h").read_text()
    shims = header.split("// --- bus shims", 1)[1].split("// --- internal interface", 1)[0]
    declared = set(re.findall(r"^\w[\w ]*?\b(mon_\w+)\(", shims, re.MULTILINE))
    template = (
        MONITOR / "port_template" / "monitor_port.c.txt"
    ).read_text()
    defined = set(re.findall(r"^\w[\w ]*?\b(mon_\w+)\(", template, re.MULTILINE))
    assert declared and defined == declared
    guards = re.findall(r"^#\s*if.*$", template, re.MULTILINE)
    assert len(guards) == 6, guards
    assert all(g.startswith("#ifdef MON_TEMPLATE_ALL ") for g in guards), guards


def test_a_build_of_every_c_file_compiles_only_the_monitor() -> None:
    # CubeIDE and Arduino compile every source below the copied directory: a template they
    # picked up would define monitor_port_init() a second time.
    sources = {p.name for p in MONITOR.rglob("*") if p.suffix in (".c", ".cc", ".cpp", ".s", ".S")}
    assert sources == {"monitor.c", "monitor_cmds.c"}


@needs_toolchain
@pytest.mark.skipif(CXX is None, reason="no C++ compiler on PATH")
def test_the_module_links_into_a_cpp_application() -> None:
    _assert_all_checks_ran(_make("cpp"), "C++ application")


def test_monitor_version_is_the_package_version() -> None:
    # A copied monitor names its release from this define (`info` mon=), so it moves with
    # __version__ (docs/RELEASING.md).
    header = (MONITOR / "monitor.h").read_text(encoding="utf-8")
    assert re.findall(r'^#define MONITOR_VERSION "([^"]*)"$', header, re.MULTILINE) == [__version__]


VAR_DRIVER = """
#include "monitor.h"
#include <stdint.h>
static int32_t kp_milli = 1250, limit_ma = 1200;
%s
#include <assert.h>
static char out[512];
static const char *in;
static size_t rd(uint8_t *b, size_t max) {
    size_t n = strlen(in) < max ? strlen(in) : max;
    memcpy(b, in, n);
    in += n;
    return n;
}
static bool wr(const uint8_t *b, size_t n) {
    assert(strlen(out) + n < sizeof out);
    strncat(out, (const char *)b, n);
    return true;
}
int main(void) {
    static const monitor_port_t port = {rd, wr, NULL, "t"};
    static const char *const lines[] = {
        ">1 var\\n", ">2 var kp 3000\\n", ">3 var kp\\n", ">4 var kp 99999\\n", ">5 var nope 1\\n",
        ">6 var kp 3x\\n", ">7 var lim -500\\n", ">8 var kp 1 2\\n", ">9 var\\n",
    };
    monitor_init(&port);
    assert(monitor_register("var", cmd_var));
    for (size_t i = 0; i < sizeof lines / sizeof lines[0]; i++) {
        in = lines[i];
        monitor_poll();
    }
    fputs(out, stdout);
    return 0;
}
"""


@needs_toolchain
def test_the_var_recipe_in_the_guide_builds_and_answers(tmp_path: Path) -> None:
    guide = (MONITOR / "INTEGRATION.md").read_text(encoding="utf-8")
    section = guide.split("### Change variables while running", 1)[1]
    recipe = section.split("```c\n", 1)[1].split("```", 1)[0]
    src = tmp_path / "var.c"
    src.write_text(VAR_DRIVER % recipe, encoding="utf-8", newline="")
    exe = tmp_path / "var.exe"
    built = subprocess.run(
        [CC, "-std=c99", "-Wall", "-Wextra", "-Werror", f"-I{MONITOR}", str(src),
         str(MONITOR / "monitor.c"), str(MONITOR / "monitor_cmds.c"), "-o", str(exe)],
        capture_output=True,
        **CHILD_TEXT,
    )
    assert built.returncode == 0, built.stderr
    ran = subprocess.run([str(exe)], capture_output=True, **CHILD_TEXT)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.splitlines() == [
        "<1 OK kp=1250 lim=1200", "<2 OK kp=3000", "<3 OK kp=3000", "<4 ERR 2 badarg",
        "<5 ERR 2 badarg", "<6 ERR 2 badarg", "<7 OK lim=-500", "<8 ERR 2 badarg",
        "<9 OK kp=3000 lim=-500",
    ]


def _compile_eventf_call(tmp_path: Path, call: str) -> subprocess.CompletedProcess[str]:
    src = tmp_path / "eventf.c"
    src.write_text(
        '#include "monitor/monitor.h"\n'
        f"void f(unsigned int tick) {{ {call}; }}\n",
        newline="",
    )
    return subprocess.run(
        [CC, "-std=c99", "-fsyntax-only", "-Wformat", "-Werror",
         f"-I{REPO_ROOT / 'firmware'}", str(src)],
        capture_output=True,
        **CHILD_TEXT,
    )


@needs_toolchain
def test_monitor_eventf_arguments_are_format_checked(tmp_path: Path) -> None:
    # An integer passed to %s is a HardFault on target; MON_PRINTF makes it a build error.
    bad = _compile_eventf_call(tmp_path, 'monitor_eventf("p %s", tick)')
    assert bad.returncode != 0 and "format" in bad.stderr, bad.stderr
    # Positive control: the same call, correctly cast, compiles under the same flags.
    good = _compile_eventf_call(tmp_path, 'monitor_eventf("p %lu", (unsigned long)tick)')
    assert good.returncode == 0, good.stderr


def test_integration_notes_state_the_can_ring_memory_model() -> None:
    # The SPSC ring example is single-core Cortex-M only; the guide must say what else needs.
    text = (REPO_ROOT / "firmware" / "monitor" / "INTEGRATION.md").read_text(encoding="utf-8")
    assert "single-core Cortex-M" in text
    assert "non-cacheable" in text
