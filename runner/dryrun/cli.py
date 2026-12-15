"""Run one rehearsal from the command line, straight against the lab (no web service).

    python -m dryrun.cli ../evals/cases/02-drain-spine1-from-leaf3.txt [--out result.json] [--sudo]
"""
import argparse
import json
import sys
import time

from .change import ChangeError, parse_text
from .lab import ContainerLab, LabError
from .rehearse import rehearse


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("plan", help="a plan in Dry Run text format")
    ap.add_argument("--out", help="write the full result JSON here")
    ap.add_argument("--sudo", action="store_true", help="run containerlab through sudo -n")
    args = ap.parse_args(argv)
    start = time.monotonic()
    say = lambda step: print(f"[{time.monotonic() - start:6.1f}s] {step}", flush=True)
    try:
        raw = parse_text(open(args.plan).read())
        result = rehearse(raw, ContainerLab(sudo=args.sudo), progress=say)
    except ChangeError as e:
        print(f"plan not valid: {e}", file=sys.stderr)
        return 2
    except LabError as e:
        print(f"lab error: {e}", file=sys.stderr)
        return 3
    v = result["verdict"]
    print(f"\nVERDICT: {v['status']}")
    for reason in v["reasons"]:
        print(f"  - {reason}")
    for d in v["unexpected"]:
        print(f"  unexpected  {d['check']}: {d['before']} -> {d['after']}")
    for d in v["expected"]:
        print(f"  expected    {d['check']}: {d['before']} -> {d['after']}")
    for d in v["rollback_diff"]:
        print(f"  not restored {d['check']}: {d['before']} -> {d['after']}")
    print(f"rollback ok: {v['rollback_ok']}  checks: {len(result['baseline'])}  "
          f"timings: {result['timings']}  receipt: {result['receipt'][:16]}")
    if args.out:
        with open(args.out, "w") as f:
            json.dump(result, f, indent=2, sort_keys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
