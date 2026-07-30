"""Every element that starts `hidden` must survive its own CSS.

An author `display:` rule BEATS the user-agent stylesheet's `[hidden] { display: none }`. So a
panel written as

    <div id="thing" hidden></div>
    #thing { display: flex; ... }

is not hidden at all -- it is on screen from the moment the page loads. When that element is a
modal scrim with `position: fixed; inset: 0`, the entire dashboard is covered and nothing responds.
That is exactly what shipped with the Source row's override panel, and it is invisible to the
JavaScript tests: they run the page's script in a `vm` with a stub DOM and never resolve a style.

The page already carried the correct pattern (`#settings-scrim[hidden] { display: none; }`) -- the
new panel simply did not copy it, which is the kind of omission a rule catches and review does not.

Pure text analysis: no browser, no dependencies.
"""
import pathlib
import re
import sys

WEB = pathlib.Path(__file__).resolve().parents[1] / "web"
# Markup and CSS now live in different files, so both are read: the `hidden` attribute is in
# index.html and the `display:` rule that can defeat it is in css/. Checking one without the other
# would be checking nothing.
s = (WEB / "index.html").read_text() + "\n" + "\n".join(
    f.read_text() for f in sorted(WEB.glob("css/*.css")))

# Ids that the markup declares as initially hidden.
hidden_ids = set(re.findall(r'<[^>]*\bid="([\w-]+)"[^>]*\bhidden\b[^>]*>', s))
hidden_ids |= set(re.findall(r'<[^>]*\bhidden\b[^>]*\bid="([\w-]+)"[^>]*>', s))

# Ids given an author `display:` -- the only property that can defeat [hidden].
displayed = set()
for sel, body in re.findall(r'#([\w-]+)\s*(?:,[^{]*)?\{([^}]*)\}', s):
    if re.search(r'(^|;)\s*display\s*:', body):
        displayed.add(sel)

# ...and the ids that neutralise it again.
guarded = set(re.findall(r'#([\w-]+)\[hidden\]', s))

bad = sorted((hidden_ids & displayed) - guarded)
for i in bad:
    print(f"  MISMATCH  #{i} starts hidden but has an author `display:` and no "
          f"`#{i}[hidden] {{ display: none; }}` -- it will be visible on load")

if bad:
    print("\nhidden-override checks FAILED")
    sys.exit(1)

checked = sorted(hidden_ids & displayed)
print(f"ok  {len(hidden_ids)} initially-hidden element(s); "
      f"{len(checked)} with an author display: rule, all guarded"
      + (f" ({', '.join('#' + c for c in checked)})" if checked else ""))
print("\nall hidden-override checks passed")
