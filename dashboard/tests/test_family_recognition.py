"""What a machine is allowed to be recognised AS, and -- more importantly -- what it is not.

Getting this wrong is quiet and expensive. A family is not a label: it carries the SM count the
green-context split is computed from, whether K1's real-time path means anything, and which GPU
architecture the TensorRT engines must be built for. A box registered as the wrong family inherits
all three, and every one of them looks plausible until a measurement is nonsense.

The bug that produced this file: "rtx pro 6000" was a T7000 detection token, because the dGPU is
the one thing a T5000 does not have. True, and irrelevant -- the card also ships in x86
workstations, so onboarding one registered it as an IGX Thor. Nobody was told; the Type column
simply said "IGX Thor T7000".

So the rule these tests pin is: a GPU token may only name a family if that silicon ships in exactly
one platform. Returning None is a good answer -- an unknown platform is usable, with K3 off and
conservative sizing, which is honest about what we do not know.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))
import platform_profile as pp  # noqa: E402

bad = 0


def check(cond, msg):
    global bad
    if not cond:
        print(f"  MISMATCH  {msg}")
        bad = 1


def rec(compatible="", product="", model="", gpus=""):
    return pp.recognise({"compatible": compatible, "product": product, "model": model,
                         "gpus": gpus})

# --- the machines we DO know, by the signals that actually identify a board ---------------------
check(rec(compatible="nvidia,p3740-0002+p3701-0008") == "igx-thor-t7000",
      "the T7000's board SKU must identify it")
check(rec(compatible="nvidia,p4071-0008") == "igx-thor-t5000",
      "the T5000's board SKU must identify it")
check(rec(product="NVIDIA IGX Thor Developer Kit") == "igx-thor-t7000",
      "the T7000's product string, for a machine whose device tree is unreadable")
check(rec(product="NVIDIA IGX Thor Developer Kit Mini") == "igx-thor-t5000",
      "LONGEST match, not first: the Mini's string CONTAINS the T7000's as a prefix")
check(rec(product="NVIDIA_DGX_Spark") == "dgx-spark",
      "the Spark is ACPI-booted with no device tree, so the product string is all there is")
check(rec(gpus="NVIDIA GB10") == "dgx-spark",
      "GB10 ships in exactly one platform, so it may name a family on its own")
print("ok  every known platform is still identified by board SKU, product string or unique silicon")

# --- and the machines we do NOT ------------------------------------------------------------------
#
# Each of these carries a card that a Determinism Lab platform also carries. None of them is that
# platform, and "unrecognised" is the only honest answer.
for label, probe in [
    ("an x86 workstation with the same dGPU as a T7000",
     dict(product="CUSTOM", gpus="NVIDIA RTX PRO 6000 Blackwell Workstation Edition")),
    ("a named x86 workstation with an RTX PRO 6000",
     dict(product="Precision 7960 Tower", gpus="NVIDIA RTX PRO 6000 Blackwell")),
    ("a server with two of them",
     dict(product="PowerEdge R760", gpus="NVIDIA RTX PRO 6000\nNVIDIA RTX PRO 6000")),
    ("a bare box that reports nothing at all", dict()),
    ("a machine whose GPU we have never heard of", dict(product="CUSTOM", gpus="NVIDIA L40S")),
]:
    got = rec(**probe)
    check(got is None, f"{label}: expected unrecognised, got {got!r}")
print("ok  a machine that merely shares a GPU with a lab platform is NOT that platform")

# --- the invariant behind all of the above, stated once ------------------------------------------
#
# Checking the tokens directly rather than only their effects: a future family added with a
# non-exclusive GPU token would pass every test above (its own probes still resolve) while
# reintroducing exactly this bug for some machine nobody has tried yet.
SHARED_SILICON = ("rtx pro 6000", "rtx 6000", "a6000", "l40", "h100", "rtx 4090", "rtx 5090")
for slug, fam in pp.FAMILIES.items():
    for token in fam.detect_gpu:
        check(not any(s in token for s in SHARED_SILICON),
              f"{slug}: detect_gpu={token!r} is silicon that ships in more than one platform -- "
              f"it will mislabel every other machine carrying that card")
print("ok  no family claims a GPU that ships in more than one platform")

# Green Context is a finite application-validated set, never a range inferred from geometry.
expected_splits = {
    "igx-thor-t7000": (16, 47, 94, 141),
    "igx-thor-t5000": tuple(range(2, 20, 2)),
    "dgx-spark": (4, 12, 16, 24),
}
for slug, expected in expected_splits.items():
    check(pp.FAMILIES[slug].greenctx.validated_critical == expected,
          f"{slug}: exact validated Green Context choices drifted")
check(32 not in pp.FAMILIES["dgx-spark"].greenctx.validated_critical,
      "Spark must not infer the unvalidated reversed 32/16 split")
print("ok  known platforms expose only exact application-validated Green Context pairs")

# --- an unrecognised host is USABLE, not broken ---------------------------------------------------
# The point of returning None: the machine still onboards. It just gets no green context, no
# real-time claim, and its own reported name rather than a borrowed one.
import tempfile  # noqa: E402
pp.REGISTRY_PATH = pathlib.Path(tempfile.mkdtemp()) / "registry.json"
pp.save_registry([pp.HostEntry(1, "x86 Workstation", "10.0.0.9", "", "sim",
                               reported_product="CUSTOM")])
ui = pp.PROFILES[1].ui_dict()
check(ui["device_family"] == "CUSTOM",
      f"an unknown box shows what it called ITSELF, not a family it is not: {ui['device_family']!r}")
check(not ui.get("greenctx"), "K3 must be off on a platform whose SM geometry we have not measured")
print("ok  an unrecognised host onboards, with its own name and no borrowed capabilities")

print("\nall family-recognition checks passed" if not bad
      else "\nfamily-recognition checks FAILED")
if __name__ == "__main__":
    sys.exit(bad)
if bad:
    raise AssertionError("family-recognition checks failed")
