"""No function or CSS rule may be defined twice across the dashboard's front-end.

JavaScript keeps the LAST function declaration of a given name, silently. So a duplicated block --
the usual way one arrives is a scripted edit that inserts a new version without removing the old --
leaves the stale copy live while every other check passes, because duplicates are perfectly valid
JavaScript. That happened here: a whole config-panel block was duplicated, the old per-row-Save
version was the one running, and the full test suite was green.

It was caught by grepping for duplicate declarations. That grep belongs in the suite rather than in
somebody's head, which is what this file is.

Also checks CSS selectors, for the weaker version of the same problem: two rules for one selector
are not wrong, but they are almost always an edit that landed twice, and the later one silently
wins on any property they share.

Pure text analysis: no browser, no dependencies.
"""
import pathlib
import re
import sys

WEB = pathlib.Path(__file__).resolve().parents[1] / "web"
bad = 0


def check_file(path):
    global bad
    s = path.read_text()
    js = "".join(m.group(1) for m in re.finditer(r"<script>(.*?)</script>", s, re.S)) \
        if path.suffix == ".html" else (s if path.suffix == ".js" else "")
    css = "".join(m.group(1) for m in re.finditer(r"<style>(.*?)</style>", s, re.S)) \
        if path.suffix == ".html" else (s if path.suffix == ".css" else "")

    # Top-level declarations only. An inner helper may legitimately share a name with one in
    # another function's scope, and this is not a scope analyser.
    names = re.findall(r"^(?:async )?function (\w+)\s*\(", js, re.M)
    for n in sorted({n for n in names if names.count(n) > 1}):
        print(f"  MISMATCH  {path.name}: function {n}() declared {names.count(n)} times — "
              f"JavaScript keeps the LAST one, so an older copy may be what actually runs")
        bad = 1

    names = re.findall(r"^(?:const|let|var) (\w+)\s*=", js, re.M)
    for n in sorted({n for n in names if names.count(n) > 1}):
        print(f"  MISMATCH  {path.name}: top-level `{n}` declared {names.count(n)} times")
        bad = 1

    # CSS: one selector, one rule. Comments stripped first so a selector quoted in prose does not
    # count -- this file explains itself a lot.
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    # Drop @-blocks (@keyframes, @media) ENTIRELY before scanning. Their nested braces
    # desynchronise a flat rule scan, and an earlier version of this check silently stopped
    # parsing at the first @keyframes -- reporting "no duplicates" for the two thirds of the file
    # it never read. A check that quietly covers less than it claims is worse than no check.
    css = re.sub(r"@[\w-]+[^{]*\{(?:[^{}]|\{[^{}]*\})*\}", "", css, flags=re.S)
    rules = {}
    for sel, body in re.findall(r"([^{}]+?)\s*\{([^{}]*)\}", css):
        sel = " ".join(sel.split())
        if not sel:
            continue
        props = {p.split(":", 1)[0].strip() for p in body.split(";") if ":" in p}
        rules.setdefault(sel, []).append(props)
    # Two rules for one selector are only a HAZARD when they set the same property -- then the
    # later silently wins and one of them is dead. Splitting a selector across rules that touch
    # different properties is ordinary CSS, and flagging it would make this check noise.
    for sel, occurrences in sorted(rules.items()):
        if len(occurrences) < 2:
            continue
        clash = set()
        for i, a in enumerate(occurrences):
            for b in occurrences[i + 1:]:
                clash |= a & b
        if clash:
            print(f"  MISMATCH  {path.name}: `{sel}` is declared {len(occurrences)} times and they "
                  f"both set {', '.join(sorted(clash))} — the later silently wins, so one is dead")
            bad = 1


files = sorted(list(WEB.glob("*.html")) + list(WEB.glob("**/*.js")) + list(WEB.glob("**/*.css")))
for f in files:
    check_file(f)

if bad:
    print("\nduplicate-definition checks FAILED")
    sys.exit(1)
print(f"ok  no duplicate function, top-level binding or CSS selector across "
      f"{len(files)} front-end file(s)")
print("\nall duplicate-definition checks passed")
