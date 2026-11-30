"""Run the formal checks with a pinned TLC.  Needs Java 11+ and Python 3.

    python3 tools/verify.py check [model ...]   run models/<model>.cfg (default: all)
    python3 tools/verify.py reach                every witness in models/reach.txt must be reachable
    python3 tools/verify.py mutate [label ...]   every bug in mutations.txt must be caught

TLC is tla2tools.jar of the TLA+ release v1.7.4, downloaded once to tools/tla2tools.jar and
checked against its SHA-256.  Output goes to results/.  Environment: TLC_WORKERS (default 8),
TLC_HEAP (default 6g), and TMPDIR for TLC's state files (run B needs about 1 GB).
"""

import hashlib
import time
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JAR = ROOT / "tools" / "tla2tools.jar"
URL = "https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar"
SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
RESULTS = ROOT / "results"


def jar():
    if not JAR.is_file():
        print(f"downloading {URL}", file=sys.stderr)
        urllib.request.urlretrieve(URL, JAR)
    digest = hashlib.sha256(JAR.read_bytes()).hexdigest()
    if digest != SHA256:
        sys.exit(f"{JAR}: sha256 {digest}, expected {SHA256}")
    return JAR


def module_of(cfg_text):
    m = re.search(r"^\\\* module: (\w+)", cfg_text, re.M)
    return m.group(1) if m else "MC"


def clean(out):
    """TLC output without machine-specific lines (paths, process ids, host)."""
    drop = ("Parsing file", "Semantic processing", "Running breadth-first", "Running Random",
            "Starting...", "Finished in", "Progress(", "Checkpointing", "Computing initial states",
            "Finished computing initial", "Implied-temporal", "Checking temporal")
    lines = [l for l in out.splitlines() if not l.startswith(drop)]
    return "\n".join(re.sub(r"(/[^\s:]+)+/(?=\w+\.tla)", "", l) for l in lines) + "\n"


PROGRESS = ("Progress(", "Checking temporal", "Finished checking temporal", "Finished computing initial",
            "Implied-temporal", "Model checking completed", "Error:")


def stream(cmd):
    """Run TLC, echo its progress lines to stderr as they come (with elapsed time), and return its
    whole output.  The timing lines separate state exploration from liveness checking."""
    start = time.time()
    lines = []
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1) as proc:
        for line in proc.stdout:
            lines.append(line)
            if line.startswith(PROGRESS):
                print(f"    [{time.time() - start:7.1f}s] {line.rstrip()[:160]}", file=sys.stderr, flush=True)
    lines.append(f"Elapsed {time.time() - start:.1f}s\n")
    return "".join(lines)


def timing(out):
    """Seconds spent in total and checking temporal properties, from TLC's own lines."""
    total = re.search(r"^Elapsed ([\d.]+)s", out, re.M)
    live = sum(float(x) for x in re.findall(r"Finished checking temporal properties in (\d+)s", out))
    return (float(total.group(1)) if total else 0.0), live


def tlc(cfg_text, extra_modules=None, deadlock=True, mutate=None):
    """Run TLC on a copy of specs/ and models/ with the given cfg; return (ok, states, output)."""
    with tempfile.TemporaryDirectory(prefix="entelia-tlc-") as tmp:
        work = Path(tmp)
        for d in ("specs", "models"):
            for f in (ROOT / d).glob("*.tla"):
                shutil.copy(f, work / f.name)
        if mutate:
            path, old, new = mutate
            target = work / Path(path).name
            text = target.read_text()
            if text.count(old) != 1:
                raise SystemExit(f"mutation text occurs {text.count(old)} times in {path}, want 1:\n{old}")
            target.write_text(text.replace(old, new))
        for name, text in (extra_modules or {}).items():
            (work / f"{name}.tla").write_text(text)
        (work / "run.cfg").write_text(cfg_text)
        module = module_of(cfg_text)
        cmd = ["java", "-XX:+UseParallelGC", f"-Xmx{os.environ.get('TLC_HEAP', '6g')}", "-cp", str(jar()),
               "tlc2.TLC", "-workers", os.environ.get("TLC_WORKERS", "8"), "-metadir", str(work / "states"),
               "-config", str(work / "run.cfg"), str(work / f"{module}.tla")]
        if not deadlock:
            cmd.insert(cmd.index("-workers"), "-deadlock")
        out = stream(cmd)
    out = clean(out)
    found = re.findall(r"([\d,]+) distinct states found", out)
    states = int(found[-1].replace(",", "")) if found else 0
    return "No error has been found" in out, states, out


def check(names):
    cfgs = sorted((ROOT / "models").glob("*.cfg")) if not names else [ROOT / "models" / f"{n}.cfg" for n in names]
    RESULTS.mkdir(exist_ok=True)
    failed = 0
    for cfg in cfgs:
        text = cfg.read_text()
        ok, states, out = tlc(text)
        (RESULTS / f"{cfg.stem}.txt").write_text(out)
        what = re.search(r"^\\\* (?!module)[^:]+: (.*)$", text, re.M)
        total, live = timing(out)
        when = f"{total:6.0f}s" + (f" (liveness {live:.0f}s)" if live else "")
        print(f"{'PASS' if ok else 'FAIL'} {cfg.stem:10} {states:>10,} states {when:>22}  {what.group(1) if what else ''}",
              flush=True)
        if not ok:
            failed += 1
            print("\n".join(l for l in out.splitlines() if l.startswith("Error") or "violated" in l)[:2000])
    print(f"SUMMARY {len(cfgs) - failed} of {len(cfgs)} models passed")
    return failed


def only(cfg_text, prop, kind):
    """The model's cfg checking just one property (kind: INVARIANT or PROPERTY)."""
    body = [l for l in cfg_text.splitlines() if not l.startswith(("INVARIANTS", "PROPERTIES"))]
    return "\n".join(body + [f"{kind} {prop}"]) + "\n"


def kind_of(cfg_text, prop):
    for line in cfg_text.splitlines():
        if line.startswith("INVARIANTS") and prop in line.split()[1:]:
            return "INVARIANT"
        if line.startswith("PROPERTIES") and prop in line.split()[1:]:
            return "PROPERTY"
    return None


def reached(op, text, mutate=None):
    """Whether TLC finds a state satisfying op in the model (cfg text), optionally mutated."""
    module = module_of(text)
    wrapper = f"---- MODULE Reach ----\nEXTENDS {module}\nNotReached == ~{op}\n====\n"
    body = [l for l in text.splitlines() if not l.startswith(("INVARIANTS", "PROPERTIES", "\\* module"))]
    cfg = "\\* module: Reach\n" + "\n".join(body) + "\nINVARIANT NotReached\n"
    _, _, out = tlc(cfg, {"Reach": wrapper}, deadlock=False, mutate=mutate)
    return "Invariant NotReached is violated" in out, out


def reach():
    failed = 0
    for line in (ROOT / "models" / "reach.txt").read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        op, model = line.split()[:2]
        text = (ROOT / "models" / f"{model}.cfg").read_text()
        hit, out = reached(op, text)
        depth = len(re.findall(r"^State \d+:", out, re.M))
        print(f"{'PASS' if hit else 'FAIL'} reach {op:22} in {model:8} " + (f"witness of {depth} states" if hit else "never reached"))
        failed += not hit
    return failed


def mutations():
    items, cur = [], None
    for line in (ROOT / "mutations.txt").read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        key, _, rest = line.partition(" ")
        if key == "mutation":
            cur = {"label": rest.strip(), "old": [], "new": []}
            items.append(cur)
        elif key in ("file", "model", "detects"):
            cur[key] = rest.strip()
        elif key in ("-", "+"):
            cur["old" if key == "-" else "new"].append(rest)
        else:
            sys.exit(f"mutations.txt: unknown line: {line}")
    return items


def mutate(labels):
    items = [m for m in mutations() if not labels or any(l in m["label"] for l in labels)]
    failed = 0
    for m in items:
        text = (ROOT / "models" / f"{m['model']}.cfg").read_text()
        mut = (m["file"], "\n".join(m["old"]), "\n".join(m["new"]))
        if m["detects"].startswith("reach:"):
            hit, _ = reached(m["detects"][6:], text, mut)
            print(f"{'DETECTED' if not hit else 'MISSED  '} {m['detects']:24} {m['model']:8} {m['label']}")
            failed += hit
            continue
        if m["detects"] == "deadlock":
            # The bug leaves the system stuck: check for deadlock only (no properties).
            body = "\n".join(l for l in text.splitlines() if not l.startswith(("INVARIANTS", "PROPERTIES")))
            ok, _, out = tlc(body + "\n", mutate=mut, deadlock=True)
            caught = not ok and "Deadlock reached" in out
        else:
            kind = kind_of(text, m["detects"])
            if kind is None:
                sys.exit(f"{m['label']}: model {m['model']} does not check {m['detects']}")
            # Only a violation of the named property counts; deadlocks are not checked.
            ok, _, out = tlc(only(text, m["detects"], kind), mutate=mut, deadlock=False)
            caught = not ok and re.search(r"is violated|were violated", out)
        print(f"{'DETECTED' if caught else 'MISSED  '} {m['detects']:24} {m['model']:8} {m['label']}")
        if not caught:
            failed += 1
            print("\n".join(l for l in out.splitlines() if l.startswith("Error"))[:1500])
    checked = set()
    for cfg in (ROOT / "models").glob("*.cfg"):
        for line in cfg.read_text().splitlines():
            if line.startswith(("INVARIANTS", "PROPERTIES")):
                checked |= set(line.split()[1:])
    if not labels:
        for prop in sorted(checked - {m["detects"] for m in items}):
            print(f"UNCOVERED {prop}")
            failed += 1
    print(f"SUMMARY {len(items) - min(failed, len(items))} of {len(items)} mutations detected")
    return failed


if __name__ == "__main__":
    cmd, args = (sys.argv[1], sys.argv[2:]) if len(sys.argv) > 1 else ("check", [])
    sys.exit(1 if {"check": check, "reach": lambda _: reach(), "mutate": mutate}[cmd](args) else 0)
