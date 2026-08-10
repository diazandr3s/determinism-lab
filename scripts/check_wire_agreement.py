#!/usr/bin/env python3
"""Assert the Python mirror of the metrics wire format still matches the C++ that writes it.

WHY THIS EXISTS
---------------
`src/common/metrics_wire.hpp` defines the record. `labctl/metrics_wire.py` mirrors it so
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
  * the fixed record size, against the C++ static_assert
  * field COUNT and ORDER of the record, so adding a field without updating the mirror fails here

Run it from anywhere:  python3 scripts/check_wire_agreement.py
Exit status is 0 when they agree, 1 when they do not, so it can gate a commit or a deploy.
"""

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
HPP = ROOT / "src" / "common" / "metrics_wire.hpp"
PY = ROOT / "labctl" / "metrics_wire.py"
SCRIPTS = ROOT / "scripts"


def _load_from_source(path):
    """Execute the mirror's SOURCE in a fresh namespace, bypassing __pycache__ entirely.

    A plain `import` would consult the bytecode cache, and Python validates that cache on
    (mtime, size). An edit that changes neither -- `VERSION = 3` to `VERSION = 2` is the same
    length -- can leave a stale .pyc in place, and then this check would compare the C++ against
    bytecode nobody wrote. Found exactly that way: a restored file read as its pre-restore value.
    Worth knowing that the DASHBOARD would load the same stale .pyc, so this is not only a
    testing artefact.
    """
    ns = {"__name__": "metrics_wire_src", "__file__": str(path)}
    exec(compile(path.read_text(), str(path), "exec"), ns)  # noqa: S102
    return ns


py = type("Mirror", (), _load_from_source(PY))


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

    # --- sizes, taken from the C++ static_asserts ---------------------------------------------
    # Reading the assertions rather than sizeof() is deliberate: they are the SAME statements the
    # compiler enforces, so this cannot disagree with a build that succeeded.
    for struct_name, py_size in (("MetricsRecord", py.RECORD_SIZE),):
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

    # --- the Source enum ------------------------------------------------------------------------
    # A NAME, not a layout: `source` is one byte either way, so a mismatch here does not walk off
    # alignment -- it mislabels. That is quieter and arguably worse. A run recorded by a front-end
    # the mirror has never heard of shows up as "?" in the dashboard and as an unlabelled row in
    # every exported table, and nothing anywhere says why.
    #
    # Checked by VALUE, not by name, because the two spellings differ on purpose (kRoce / "roce").
    # Values must also be APPEND-ONLY: inserting one in the middle renumbers every front-end after
    # it, which turns every run file already on disk into a lie about which sensor produced it.
    m = re.search(r"enum class Source\s*:\s*\w+\s*\{(.*?)\}", src, re.S)
    if not m:
        bad |= fail("enum class Source not found in metrics_wire.hpp")
    else:
        cpp_sources = {int(v): n for n, v in re.findall(r"k(\w+)\s*=\s*(\d+)", m.group(1))}
        missing = sorted(set(cpp_sources) - set(py.SOURCE_NAMES))
        extra = sorted(set(py.SOURCE_NAMES) - set(cpp_sources))
        if missing:
            bad |= fail("SOURCE_NAMES is missing " + ", ".join(
                f"{v} (C++ k{cpp_sources[v]})" for v in missing))
        if extra:
            bad |= fail("SOURCE_NAMES has values the C++ enum does not define: "
                        + ", ".join(f"{v} ('{py.SOURCE_NAMES[v]}')" for v in extra))

    # --- stale bytecode -------------------------------------------------------------------------
    # The source is authoritative above; this asks whether an ordinary `import` -- what the
    # dashboard and every script actually do -- would see something DIFFERENT. It can, because the
    # .pyc cache is validated on (mtime, size) and an edit that changes neither slips through.
    sys.path.insert(0, str(ROOT))
    try:
        from labctl import metrics_wire as imported
        if (imported.VERSION, imported.RECORD_SIZE) != (py.VERSION, py.RECORD_SIZE):
            bad |= fail(
                f"STALE BYTECODE: {PY.name} on disk is v{py.VERSION}/{py.RECORD_SIZE}B, but "
                f"`from labctl import metrics_wire` yields "
                f"v{imported.VERSION}/{imported.RECORD_SIZE}B. "
                f"Delete {PY.parent / '__pycache__'} -- readers are using the cached version.")
    except Exception as e:  # noqa: BLE001 - an unimportable mirror is itself the finding
        bad |= fail(f"the mirror does not import: {type(e).__name__}: {e}")

    # --- duplicate first-party decoders --------------------------------------------------------
    # A second spelling of the format is a second ABI that will eventually drift. Scalar uses of
    # struct (for example ROI float bit-casts) are fine; only a complete record Struct is banned.
    duplicate_layout = re.compile(
        r"struct\s*\.\s*Struct\s*\(\s*[rubfRUBF]*[\"']<Qq{5}\s*Qq[\"']\s*\)"
    )
    for path in sorted(SCRIPTS.rglob("*.py")):
        if path == pathlib.Path(__file__).resolve():
            continue
        if duplicate_layout.search(path.read_text(encoding="utf-8")):
            bad |= fail(
                f"duplicate critical record layout in {path.relative_to(ROOT)}; "
                "import RECORD/read_critical_records from the canonical mirror"
            )

    if bad:
        print("\nThe Python mirror no longer matches the C++ that writes the records.")
        print("Fix labctl/metrics_wire.py, and bump kMetricsVersion if the LAYOUT")
        print("changed -- the version is what stops a reader silently misinterpreting a run.")
        return 1

    print(f"record-file ABI agrees: v{cpp_version}, record {py.RECORD_SIZE} B, "
          f"layout '{cpp_codes}' "
          f"({', '.join(n for _, n in fields)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
