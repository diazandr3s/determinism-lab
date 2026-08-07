#!/usr/bin/env python3
"""Validate repository-owned Markdown links and stale references."""

from __future__ import annotations

import html
import pathlib
import re
import sys
import unicodedata
import urllib.parse


ROOT = pathlib.Path(__file__).resolve().parents[1]
EXCLUDED_PARTS = {".git", "build", "node_modules", "results", "__pycache__"}
EXCLUDED_PREFIXES = (pathlib.Path("external/hololink"),)

INLINE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
REFERENCE = re.compile(r"^\s*\[[^\]]+\]:\s*(\S+)", re.MULTILINE)
FENCE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
ATX_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")
SETEXT_UNDERLINE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
INLINE_LINK_TEXT = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
REFERENCE_LINK_TEXT = re.compile(r"!?\[([^\]]*)\]\[[^\]]*\]")
HTML_TAG = re.compile(r"<[^>]+>")

STALE = {
    "removed ptp notebook": re.compile(r"ptp/FINDINGS\.md"),
    "retired engine variable": re.compile(r"\bHOST_ENGINE\b"),
    "retired UI action": re.compile(r"\bStart Experiment\b"),
    "retired systemd unit": re.compile(r"\bucxx-(?:critical|ai|cam|depth)\b"),
    "wrong vendored operator path": re.compile(
        r"(?<!external/)operators/ucxx_send_receive/README\.md"
    ),
}
STALE_EXEMPT = {
    pathlib.Path("CHANGELOG.md"),
}

REQUIRED_RELEASE_TEXT = {
    pathlib.Path("AGENTS.md"): ("--approve-target-root-takeover",),
    pathlib.Path("agent/skills/determinism-lab-onboard/SKILL.md"): (
        "--approve-target-root-takeover", "--source <source>",
    ),
    pathlib.Path("agent/skills/determinism-lab-setup/SKILL.md"): (
        "--approve-target-root-takeover",
    ),
}


def command_contract_errors(path: pathlib.Path, text: str) -> list[str]:
    """Check copyable CLI examples that ordinary link checks deliberately ignore."""
    errors = []
    for number, line in enumerate(text.splitlines(), 1):
        if "labctl benchmark graphics" in line \
                and "--enable" not in line and "--disable" not in line:
            errors.append(f"line {number}: graphics command needs --enable or --disable")
        if "labctl benchmark validate-source" in line and "--source" not in line:
            errors.append(f"line {number}: source validation command needs --source")
        if "labctl" in line and " probe " in line and "--record" in line \
                and "--source" not in line:
            errors.append(f"line {number}: recorded physical probe needs explicit --source")
        if "determinism-lab-instrument-app/scripts/" in line and line.rstrip().endswith("\\"):
            errors.append(
                f"line {number}: instrument-app commands must be one-line Windows-compatible"
            )
    return errors


def markdown_files() -> list[pathlib.Path]:
    files = []
    for path in ROOT.rglob("*.md"):
        rel = path.relative_to(ROOT)
        if any(part in EXCLUDED_PARTS for part in rel.parts):
            continue
        if any(rel == prefix or prefix in rel.parents for prefix in EXCLUDED_PREFIXES):
            continue
        files.append(path)
    return sorted(files)


def destination(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("<") and ">" in raw:
        return raw[1:raw.index(">")]
    # Optional Markdown title follows whitespace. Repository paths intentionally contain no
    # unescaped spaces; angle brackets are required when they do.
    return raw.split(None, 1)[0]


def local_target(source: pathlib.Path, raw: str) -> pathlib.Path | None:
    reference = local_reference(source, raw)
    return reference[0] if reference is not None else None


def local_reference(
    source: pathlib.Path, raw: str, *, root: pathlib.Path = ROOT
) -> tuple[pathlib.Path, str] | None:
    value = destination(raw)
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme or parsed.netloc or value.startswith("mailto:"):
        return None
    decoded = urllib.parse.unquote(parsed.path)
    target = source.resolve() if not decoded else (
        (root / decoded.lstrip("/")) if decoded.startswith("/")
        else (source.parent / decoded)
    ).resolve()
    return target, urllib.parse.unquote(parsed.fragment)


def heading_slug(value: str) -> str:
    """Normalize rendered heading text using GitHub-style Markdown anchor rules."""
    value = INLINE_LINK_TEXT.sub(r"\1", value)
    value = REFERENCE_LINK_TEXT.sub(r"\1", value)
    value = HTML_TAG.sub("", value)
    value = html.unescape(value).strip().lower()
    slug = []
    for character in value:
        if character in "-_":
            slug.append(character)
        elif character.isspace():
            slug.append("-")
        elif unicodedata.category(character)[0] not in {"P", "S"}:
            slug.append(character)
    return "".join(slug)


def heading_anchors(text: str) -> set[str]:
    """Return normalized anchors, including GitHub-style suffixes for duplicate headings."""
    lines = FENCE.sub("", text).splitlines()
    headings: list[str] = []
    for index, line in enumerate(lines):
        match = ATX_HEADING.match(line)
        if match:
            headings.append(match.group(1))
        elif (index and SETEXT_UNDERLINE.match(line)
              and lines[index - 1].strip()):
            headings.append(lines[index - 1].strip())

    anchors: set[str] = set()
    counters: dict[str, int] = {}
    for heading in headings:
        base = heading_slug(heading)
        if not base:
            continue
        candidate = base
        while candidate in anchors:
            counters[base] = counters.get(base, 0) + 1
            candidate = f"{base}-{counters[base]}"
        anchors.add(candidate)
    return anchors


def local_link_error(
    source: pathlib.Path,
    raw: str,
    *,
    root: pathlib.Path = ROOT,
    anchor_cache: dict[pathlib.Path, set[str]] | None = None,
) -> str | None:
    reference = local_reference(source, raw, root=root)
    if reference is None:
        return None
    target, fragment = reference
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return f"local link escapes repository: {raw}"
    if not target.exists():
        return f"dead local link {raw}"
    if fragment and target.is_file() and target.suffix.lower() in {".md", ".markdown"}:
        cache = anchor_cache if anchor_cache is not None else {}
        if target not in cache:
            cache[target] = heading_anchors(target.read_text(encoding="utf-8"))
        if fragment not in cache[target]:
            return f"dead local heading #{fragment} in {raw}"
    return None


def main() -> int:
    errors = []
    files = markdown_files()
    anchor_cache: dict[pathlib.Path, set[str]] = {}
    for path in files:
        rel = path.relative_to(ROOT)
        text = path.read_text(encoding="utf-8")
        without_fences = FENCE.sub("", text)
        for raw in (*INLINE.findall(without_fences), *REFERENCE.findall(without_fences)):
            error = local_link_error(path, raw, anchor_cache=anchor_cache)
            if error:
                errors.append(f"{rel}: {error}")
        if rel not in STALE_EXEMPT:
            for label, pattern in STALE.items():
                if pattern.search(without_fences):
                    errors.append(f"{rel}: {label}: {pattern.pattern}")
        for error in command_contract_errors(rel, text):
            errors.append(f"{rel}: {error}")

    for rel, required in REQUIRED_RELEASE_TEXT.items():
        path = ROOT / rel
        if not path.is_file():
            errors.append(f"{rel}: required release document is missing")
            continue
        text = path.read_text(encoding="utf-8")
        for value in required:
            if value not in text:
                errors.append(f"{rel}: missing required release text {value!r}")

    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        print(f"documentation check failed: {len(errors)} issue(s)", file=sys.stderr)
        return 1
    print(f"documentation check passed: {len(files)} Markdown files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
