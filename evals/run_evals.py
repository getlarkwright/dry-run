"""Run every planted case on the real lab and score Dry Run against the answer key.

    cd runner && .venv/bin/python ../evals/run_evals.py [case-name-prefix ...]

Each case file says what the right verdict is (# EXPECT:) and why (# WHY:). Results go to
evals/runs/<UTC time>/: one JSON per case plus summary.md. A lab error counts as a miss, never
as a pass.
"""
import json
import pathlib
import re
import signal
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))

from dryrun.change import ChangeError, parse_text  # noqa: E402
from dryrun.lab import ContainerLab, LabError  # noqa: E402
from dryrun.rehearse import rehearse  # noqa: E402


def meta(text: str) -> dict:
    found = dict(re.findall(r"^# (EXPECT|TITLE): (.+)$", text, re.M))
    why = " ".join(l[2:].strip().removeprefix("WHY:").strip() for l in text.splitlines()
                   if l.startswith("# WHY:") or (l.startswith("#  ") and "WHY" not in l))
    return {"expect": found["EXPECT"].strip(), "title": found["TITLE"].strip(), "why": why}


def _stop(signum, frame):
    raise KeyboardInterrupt        # so the rehearsal's cleanup runs and the lab is destroyed


def main(prefixes: list[str]) -> int:
    # A job started in the background from a script ignores SIGINT; make both signals a clean stop.
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    cases = sorted((ROOT / "evals" / "cases").glob("*.txt"))
    if prefixes:
        cases = [c for c in cases if any(c.stem.startswith(p) for p in prefixes)]
    out = ROOT / "evals" / "runs" / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out.mkdir(parents=True)
    lab = ContainerLab(sudo=False)
    rows, hits = [], 0
    for case in cases:
        text = case.read_text()
        m = meta(text)
        start = time.monotonic()
        try:
            result = rehearse(parse_text(text), lab)
            got = result["verdict"]["status"]
            (out / f"{case.stem}.json").write_text(json.dumps(result, indent=2, sort_keys=True))
            detail = "; ".join(result["verdict"]["reasons"])[:160]
        except (ChangeError, LabError) as e:
            got, detail = f"ERROR ({type(e).__name__})", str(e)[:160]
        secs = round(time.monotonic() - start)
        ok = got == m["expect"]
        hits += ok
        rows.append((case.stem, m["expect"], got, ok, secs, detail))
        print(f"{'PASS' if ok else 'MISS'}  {case.stem:32} expect {m['expect']:13} got {got:13} {secs:4d}s",
              flush=True)
    lines = [f"# Dry Run eval, {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}", "",
             f"**{hits} of {len(rows)} verdicts match the answer key.**", "",
             "| Case | Expected | Dry Run | Match | Time | What Dry Run said |",
             "|---|---|---|---|---|---|"]
    for stem, exp, got, ok, secs, detail in rows:
        lines.append(f"| {stem} | {exp} | {got} | {'yes' if ok else '**no**'} | {secs}s | "
                     f"{detail.replace('|', '/')} |")
    (out / "summary.md").write_text("\n".join(lines) + "\n")
    print(f"\n{hits}/{len(rows)} match. Summary: {out / 'summary.md'}")
    return 0 if hits == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
