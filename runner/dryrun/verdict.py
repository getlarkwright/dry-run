"""Snapshots, their differences, and the verdict. Plain code: no model decides anything here.

A snapshot is a flat dict of check name to value, for example
    {"reach:web1->db1": True, "mtu:web1->db1": True, "bgp:leaf1~10.255.1.0": "Established",
     "rib:leaf1~10.1.3.0/24": 2}
"""
import dataclasses

GO, NO_GO, NEEDS_REVIEW = "GO", "NO-GO", "NEEDS REVIEW"


def diff(before: dict, after: dict) -> list[dict]:
    """Every check whose value differs, including checks that appear or disappear."""
    out = []
    for key in sorted(set(before) | set(after)):
        a, b = before.get(key), after.get(key)
        if a != b:
            out.append({"check": key, "before": a, "after": b})
    return out


@dataclasses.dataclass
class Verdict:
    status: str
    reasons: list[str]
    unexpected: list[dict]
    expected: list[dict]
    failed_assertions: list[dict]
    rollback_ok: bool
    rollback_diff: list[dict]

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def same(a, b) -> bool:
    """Equal in value and in kind: a check that is True is not the number 1."""
    return type(a) is type(b) and a == b


def decide(change, baseline: dict, after_change: dict, after_backout: dict | None,
           apply_errors: list[str], backout_errors: list[str], untestable: list[str],
           change_settled: bool = True, backout_settled: bool | None = True,
           config_left: list[dict] | None = None, settle_s: float = 75) -> Verdict:
    """The verdict for one rehearsal.

    NO-GO        a line was refused, something changed that the ticket did not expect, an `after`
                 assertion failed, the network was still changing when the wait ran out, or the
                 backout did not bring the lab back to the baseline (every check, held steady,
                 plus the routers' running config and interfaces).
    NEEDS REVIEW the lab could not test part of the change (devices it does not have, or no
                 backout plan to prove), and nothing above went wrong.
    GO           only expected things changed, every assertion held, and the rollback is proven.
    """
    changes = diff(baseline, after_change)
    unexpected = [d for d in changes if not change.expected(d["check"])]
    expected = [d for d in changes if change.expected(d["check"])]
    failed = []
    for a in change.after:
        got = after_change.get(a.check)
        if not same(got, a.value):
            failed.append({"check": a.check, "wanted": a.value, "got": got})

    reasons = []
    if apply_errors:
        reasons.append(f"{len(apply_errors)} line(s) of the change were refused by the device: "
                       + "; ".join(apply_errors[:3]))
    if unexpected:
        reasons.append(f"{len(unexpected)} thing(s) changed that the ticket did not expect, e.g. "
                       + ", ".join(d["check"] for d in unexpected[:4]))
    if failed:
        reasons.append(f"{len(failed)} expected result(s) did not happen, e.g. "
                       + ", ".join(f["check"] for f in failed[:3]))
    if not change_settled:
        reasons.append(f"the network was still changing {settle_s:.0f} s after the change, so it "
                       f"did not settle")

    config_left = config_left or []
    unsettled_backout = after_backout is not None and backout_settled is False
    if after_backout is None:
        rollback_ok, rollback_diff = False, []
        if not change.backout:
            reasons.append("there is no backout plan, so the rollback could not be proven")
    else:
        rollback_diff = diff(baseline, after_backout)
        rollback_ok = not (rollback_diff or backout_errors or unsettled_backout or config_left)
        if backout_errors:
            reasons.append(f"{len(backout_errors)} line(s) of the backout were refused: "
                           + "; ".join(backout_errors[:3]))
        if rollback_diff:
            reasons.append(f"the backout did not restore {len(rollback_diff)} check(s), e.g. "
                           + ", ".join(d["check"] for d in rollback_diff[:4]))
        elif unsettled_backout:
            reasons.append("after the backout the lab touched its starting state but did not stay "
                           "there")
        if config_left:
            what = []
            if any(c.get("added") or c.get("removed") or c.get("reordered") for c in config_left):
                what.append("config")
            if any(c.get("links") for c in config_left):
                what.append("interfaces (MTU or up/down)")
            reasons.append(f"the backout left the routers' {' and '.join(what) or 'config'} different "
                           f"from the start, on " + ", ".join(c["device"] for c in config_left[:4]))

    if untestable:
        reasons.append("the lab has no copy of: " + ", ".join(untestable))

    reach_checks = [k for k in baseline if k.startswith("reach:")]
    blanket = bool(reach_checks) and all(change.expected(k) for k in reach_checks)
    if blanket:
        reasons.append("the ticket allows every host path to change, so the lab cannot tell this "
                       "change from an outage")

    broken = bool(apply_errors or unexpected or failed or backout_errors or not change_settled
                  or (after_backout is not None and not rollback_ok))
    if broken:
        status = NO_GO
    elif untestable or not change.backout or blanket:
        status = NEEDS_REVIEW
    else:
        status = GO
        if changes:
            reasons.append("only the expected checks changed, and the backout restored the baseline")
        else:
            reasons.append("nothing the lab measures changed, and the backout restored the "
                           "baseline and the config")
    return Verdict(status=status, reasons=reasons, unexpected=unexpected, expected=expected,
                   failed_assertions=failed, rollback_ok=rollback_ok, rollback_diff=rollback_diff)
