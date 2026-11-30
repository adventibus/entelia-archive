"""Write results/numbers.tex from the TLC output in results/*.txt (the report \\input's it).

Every number in the report comes from a PASS or SUMMARY line the plugin's runners printed."""

import re
import sys
from pathlib import Path

RESULTS = Path(__file__).resolve().parent / "results"
SAFETY = {"A": "NumA", "B": "NumB", "B1": "NumBone", "C1": "NumCone", "C2": "NumCtwo",
          "D": "NumD", "Ds": "NumDs", "D2": "NumDtwo", "M": "NumM",
          "C1t": "NumCoT", "C1o": "NumCoO", "C1to": "NumCoTO"}
LIVENESS = {"A": "NumLA", "C1": "NumLCone", "C2": "NumLCtwo", "Dlive": "NumLD",
            "C1t": "NumLCoT", "C1o": "NumLCoO"}
WORKSPACE = {"one-fault": "NumWone", "two-faults": "NumWtwo"}
PASS = re.compile(r"^PASS (\w+) (\S+) .*?([\d,]+) distinct states found")
MUT = re.compile(r"^SUMMARY (\d+) of (\d+) mutations detected")


def text(name):
    path = RESULTS / name
    if not path.is_file():
        sys.exit(f"missing {path}: run `make check mutations` first")
    return path.read_text().splitlines()


def tex_int(n):
    return f"{n:,}".replace(",", "{,}")


macros, failed = {}, False
for spec, table in (("Execution", SAFETY), ("Recovery", LIVENESS), ("Composition", None),
                    ("Workspace", WORKSPACE)):
    lines = text(f"{spec}.matrix.txt")
    failed |= any(line.startswith("FAIL") for line in lines)
    for line in lines:
        m = PASS.match(line)
        if not m or m.group(1) != spec:
            continue
        n = int(m.group(3).replace(",", ""))
        if table is None:
            macros["NumComp"] = n
        elif m.group(2) in table:
            macros[table[m.group(2)]] = n
missing = [v for v in [*SAFETY.values(), *LIVENESS.values(), *WORKSPACE.values(), "NumComp"]
           if v not in macros]
if missing:
    sys.exit(f"no PASS line for {', '.join(missing)}")

detected = total = 0
for spec in ("Execution", "Recovery", "Composition", "Workspace"):
    found = [MUT.match(line) for line in text(f"{spec}.mutations.txt")]
    found = [m for m in found if m]
    if not found:
        sys.exit(f"no mutation SUMMARY in results/{spec}.mutations.txt")
    detected += int(found[-1].group(1))
    total += int(found[-1].group(2))

out = ["% Written by numbers.py from results/*.txt; do not edit."]
out += [rf"\newcommand{{\{k}}}{{{tex_int(v)}}}" for k, v in sorted(macros.items())]
out += [rf"\newcommand{{\NumMutDetected}}{{{detected}}}", rf"\newcommand{{\NumMutTotal}}{{{total}}}",
        r"\newcommand{\NumSafetyProps}{26}",
        rf"\newcommand{{\VerdictAll}}{{{'see results' if failed or detected != total else 'all pass'}}}"]
(RESULTS / "numbers.tex").write_text("\n".join(out) + "\n")
print(f"results/numbers.tex: {len(macros)} runs, {detected} of {total} mutations detected")
