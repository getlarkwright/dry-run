"""One rehearsal: fresh lab, baseline, change, after, backout, back to baseline?, verdict, receipt.

    baseline       the lab must come up healthy and steady, or the run stops with a lab error
    after change   wait until the lab is steady (no change for `quiet_s`), up to `change_max_s`.
                   Still changing by then is a NO-GO: the change left the network unsettled.
    after backout  wait until the lab matches the baseline and STAYS there for `quiet_s`, up to
                   `backout_max_s`. Then the routers' running config and interfaces must match
                   the baseline's too. Anything short of that means the rollback is not proven:
                   waiting never hides a failure, it only gives slow protocols time.
"""
import dataclasses
import hashlib
import json
import time

from . import checks, verdict as vd
from .change import Change, DeviceOps, parse
from .lab import LabError

ERROR_MARKERS = ("% ", "%Unknown", "%Invalid", "%Ambiguous", "%Command")
# FRR 10 prints this after a successful commit that had nothing new in it (seen on the lab 12-15,
# eval case 13). It is a note, not a refusal.
INFO_MARKERS = ("% Configuration applied with notes",)
# Run after the plan's lines. If its answer is missing, vtysh stopped early: on the lab (12-15)
# three "exit" lines quit vtysh with exit code 0 and no message, and the lines after them never
# ran. FRR 10.7 has no "echo" command, so the marker is the first line of `show version`. A plan
# line cannot fake it: FRR starts every echo of a bad line with "% ".
SENTINEL_CMD = "show version"
SENTINEL_PREFIX = "FRRouting "
RUNNER_VERSION = "0.2.1"


@dataclasses.dataclass
class Timing:
    poll_s: float = 3.0
    quiet_s: float = 12.0
    baseline_max_s: float = 150.0
    change_max_s: float = 75.0
    backout_max_s: float = 90.0


def _apply(lab, ops: dict[str, DeviceOps], skip: set[str]) -> tuple[list[dict], list[str]]:
    """Push config lines and link changes. Returns (log, errors). Never raises on a bad line."""
    log, errors = [], []
    for device in sorted(ops):
        if device in skip:
            log.append({"device": device, "skipped": "not in the lab"})
            continue
        entry = {"device": device, "vtysh": list(ops[device].vtysh), "links": [], "output": ""}
        if ops[device].vtysh:
            argv = ["vtysh", "-c", "configure terminal"]
            for line in ops[device].vtysh:
                argv += ["-c", line]
            argv += ["-c", "end", "-c", SENTINEL_CMD]
            code, stdout, stderr = lab.exec_split(device, argv, timeout=30)
            lines = stdout.splitlines()
            marker = next((i for i, l in enumerate(lines) if l.startswith(SENTINEL_PREFIX)), None)
            reached_end = marker is not None
            said = (lines[:marker] if reached_end else lines) + stderr.splitlines()
            entry["output"] = "\n".join(said).strip()[-2000:]
            bad = [l.strip() for l in said
                   if l.strip().startswith(ERROR_MARKERS) and not l.strip().startswith(INFO_MARKERS)]
            # Anything else on stderr (e.g. "ospfd is not running") is treated as a refusal too:
            # a false NO-GO costs a look; a false GO costs an outage.
            bad += [l.strip() for l in stderr.splitlines()
                    if l.strip() and not l.strip().startswith(ERROR_MARKERS + INFO_MARKERS)]
            if not reached_end and bad:
                # Seen on the lab 12-15: vtysh stops at the first refused line.
                bad.append("the router stopped at that line, so the rest of the plan never ran")
            elif not reached_end:
                bad.append("vtysh stopped early with no error (too many 'exit' lines?), so the "
                           "rest of the plan never ran")
            elif code != 0 and not bad:
                bad = [f"vtysh exited {code}"]
            errors += [f"{device}: {b}" for b in bad]
        for link in ops[device].links:
            argv = ["ip", "link", "set", "dev", link.iface]
            if link.mtu is not None:
                argv += ["mtu", str(link.mtu)]
            if link.state is not None:
                argv += [link.state]
            code, out = lab.exec(device, argv, timeout=15)
            entry["links"].append({"iface": link.iface, "mtu": link.mtu, "state": link.state,
                                   "ok": code == 0, "output": out.strip()[-300:]})
            if code != 0:
                errors.append(f"{device}: ip link {link.iface}: {out.strip()[-200:]}")
        log.append(entry)
    return log, errors


def _settle(snap_fn, timing: Timing, max_s: float, sleep, clock, target: dict | None = None):
    """Poll until the lab has not changed for quiet_s (and, if a target is given, equals it the
    whole time). Returns (last snapshot, settled?). One matching read is not enough: a lab that
    touches the target and then moves away again is not restored."""
    start = clock()
    last = snap_fn()
    same_since = clock()
    while True:
        if clock() - same_since >= timing.quiet_s and (target is None or last == target):
            return last, True
        if clock() - start >= max_s:
            return last, False
        sleep(timing.poll_s)
        now = snap_fn()
        if now != last:
            same_since = clock()
        last = now


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def change_hash(raw: dict) -> str:
    return hashlib.sha256(canonical(raw).encode()).hexdigest()


def rehearse(raw_change: dict, lab, progress=lambda step: None, timing: Timing | None = None,
             sleep=time.sleep, clock=time.monotonic, wall=time.time) -> dict:
    """Run the whole rehearsal. Raises ChangeError for a bad plan (before touching the lab) and
    LabError if the lab itself fails. Always destroys the lab it deployed."""
    timing = timing or Timing()
    inventory = lab.inventory
    change, missing = parse(raw_change, set(inventory["routers"]))
    skip = set(missing)
    snap_fn = lambda: checks.snapshot(lab, inventory)
    times, t = {}, clock()
    started_at = wall()

    def mark(name):
        nonlocal t
        now = clock()
        times[name] = round(now - t, 1)
        t = now

    progress("Starting a fresh copy of the lab")
    lab.deploy()
    try:
        mark("deploy_s")
        versions = lab.versions()
        progress("Waiting for the lab to come up and settle")
        deadline = clock() + timing.baseline_max_s
        while True:
            baseline, steady = _settle(snap_fn, timing, max(0.0, deadline - clock()), sleep, clock)
            problems = checks.healthy(baseline, inventory)
            if steady and not problems:
                break
            if clock() >= deadline:
                raise LabError("the lab did not come up healthy: "
                               + ", ".join(problems[:5] or ["it never settled"]))
            sleep(timing.poll_s)
        baseline_config = checks.config_state(lab, inventory)
        mark("baseline_s")

        progress("Applying the change")
        apply_log, apply_errors = _apply(lab, change.apply, skip)
        progress("Checking the lab after the change")
        after_change, change_steady = _settle(snap_fn, timing, timing.change_max_s, sleep, clock)
        mark("change_s")

        after_backout, backout_log, backout_errors, backout_steady = None, [], [], None
        config_left = []
        if change.backout:
            progress("Running the backout plan")
            backout_log, backout_errors = _apply(lab, change.backout, skip)
            progress("Checking the lab is back to where it started")
            after_backout, backout_steady = _settle(snap_fn, timing, timing.backout_max_s, sleep,
                                                    clock, target=baseline)
            config_left = checks.config_diff(baseline_config, checks.config_state(lab, inventory))
            mark("backout_s")
    finally:
        try:
            progress("Removing the lab copy")
        except Exception:               # e.g. a full disk: never let it skip the destroy
            pass
        lab.destroy()

    v = vd.decide(change, baseline, after_change, after_backout, apply_errors, backout_errors, missing,
                  change_settled=change_steady, backout_settled=backout_steady,
                  config_left=config_left, settle_s=timing.change_max_s)
    result = {
        "runner": RUNNER_VERSION, "lab": {"name": lab.name, **versions},
        "change_hash": change_hash(raw_change), "change": raw_change,
        "started_at": round(started_at, 3), "finished_at": round(wall(), 3), "timings": times,
        "baseline": baseline, "after_change": after_change, "after_backout": after_backout,
        "apply_log": apply_log, "backout_log": backout_log, "config_left": config_left,
        "untestable": missing, "verdict": v.as_dict(),
    }
    result["receipt"] = hashlib.sha256(canonical(result).encode()).hexdigest()
    return result
