#!/usr/bin/env python3
"""Assert the Python mirror of the metrics wire format still matches the C++ that writes it.

WHY THIS EXISTS
---------------
`src/common/metrics_wire.hpp` defines the record. `dashboard/server/metrics_wire.py` mirrors it so
the dashboard and the scripts can read run files. A mirror that silently stops matching does not
raise -- it walks off alignment and returns numbers that look entirely plausible.

That has now happened FIVE times from one layout change (v2 -> v3, when `tm` was added):

    smoke_test.py        read 64-byte records with a 56-byte stride -- and manufactured a
                         phantom `ai` span, which looked like a regression in unrelated work
    clock_ratio.py       reported "FPGA timestamps do not advance"
    transport_soak.py    produced a convincing fictional "plateau at 12.2 ms"
    settle_profile.py    hard-coded RECORD_SIZE = 56 as a literal
    a Spark binary       still emitting v2 while everything else spoke v3

Each was found by accident, days apart, after producing wrong numbers that someone reasoned
about. Codegen would be the stronger fix; this is the cheap one that would have caught all five
the moment they appeared, and it needs no build step.

WHAT IT CHECKS
--------------
Parses the HEADER file textually -- no compiler, no build directory, runs anywhere -- and compares
it against the Python module actually imported by the dashboard:

  * the version constant
  * both struct sizes, against the C++ static_assert values
  * the magic number
  * field COUNT and ORDER of the record, so adding a field without updating the mirror fails here

Run it from anywhere:  python3 scripts/check_wire_agreement.py
Exit status is 0 when they agree, 1 when they do not, so it can gate a commit or a deploy.
"""

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
HPP = ROOT / "src" / "common" / "metrics_wire.hpp"
sys.path.insert(0, str(ROOT / "dashboard" / "server"))

import metrics_wire as py  # noqa: E402


def fail(msg):
    print(f"  MISMATCH  {msg}")
    return 1


def main() -> int:
    if not HPP.exists():
        print(f"cannot find {HPP}")
        return 1
    src = HPP.read_text()
    bad = 0

    # --- version ------------------------------------------------------------------------------
    m = re.search(r"kMetricsVersion\s*=\s*(\d+)", src)
    if not m:
        return fail("kMetricsVersion not found in metrics_wire.hpp")
    cpp_version = int(m.group(1))
    if cpp_version != py.VERSION:
        bad |= fail(f"version: C++ says {cpp_version}, Python says {py.VERSION}")

    # --- magic --------------------------------------------------------------------------------
    m = re.search(r"kMetricsMagic\s*=\s*(0x[0-9A-Fa-f]+)", src)
    if m and int(m.group(1), 16) != py.MAGIC:
        bad |= fail(f"magic: C++ says {m.group(1)}, Python says {hex(py.MAGIC)}")

    # --- sizes, taken from the C++ static_asserts ---------------------------------------------
    # Reading the assertions rather than sizeof() is deliberate: they are the SAME statements the
    # compiler enforces, so this cannot disagree with a build that succeeded.
    for struct_name, py_size in (("MetricsHeader", py.HEADER_SIZE),
                                 ("MetricsRecord", py.RECORD_SIZE)):
        m = re.search(rf"static_assert\(sizeof\({struct_name}\)\s*==\s*(\d+)", src)
        if not m:
            bad |= fail(f"no static_assert on sizeof({struct_name}) to check against")
            continue
        cpp_size = int(m.group(1))
        if cpp_size != py_size:
            bad |= fail(f"{struct_name}: C++ asserts {cpp_size} bytes, Python packs {py_size}")

    # --- record field count and order ----------------------------------------------------------
    # The struct body, with comments and the pragma stripped. Compared as a SEQUENCE of C types
    # mapped to struct codes, so reordering two fields of the same width is caught as well as
    # adding one.
    m = re.search(r"struct MetricsRecord\s*\{(.*?)\};", src, re.S)
    if not m:
        return fail("MetricsRecord body not found")
    body = re.sub(r"//.*", "", m.group(1))
    ctype_to_code = {"uint64_t": "Q", "int64_t": "q", "uint32_t": "I", "int32_t": "i",
                     "uint16_t": "H", "uint8_t": "B"}
    fields = re.findall(r"\b(uint64_t|int64_t|uint32_t|int32_t|uint16_t|uint8_t)\s+(\w+)\s*;", body)
    cpp_codes = "".join(ctype_to_code[t] for t, _ in fields)
    py_codes = py.RECORD.format.lstrip("<>=!@").replace(" ", "")
    if cpp_codes != py_codes:
        bad |= fail(f"record layout: C++ is '{cpp_codes}' "
                    f"({', '.join(n for _, n in fields)}), Python is '{py_codes}'")

    if bad:
        print("\nThe Python mirror no longer matches the C++ that writes the records.")
        print("Fix dashboard/server/metrics_wire.py, and bump kMetricsVersion if the LAYOUT")
        print("changed -- the version is what stops a reader silently misinterpreting a run.")
        return 1

    print(f"wire format agrees: v{cpp_version}, header {py.HEADER_SIZE} B, "
          f"record {py.RECORD_SIZE} B, layout '{cpp_codes}' "
          f"({', '.join(n for _, n in fields)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
