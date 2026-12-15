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


def decide(change, baseline: dict, after_change: dict, after_backout: dict | None,
           apply_errors: list[str], backout_errors: list[str], untestable: list[str]) -> Verdict:
    """The verdict for one rehearsal.

    NO-GO        a line was refused, something changed that the ticket did not expect, an `after`
                 assertion failed, or the backout did not bring the lab back to the baseline.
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
        if got != a.value:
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

    if after_backout is None:
        rollback_ok, rollback_diff = False, []
        if not change.backout:
            reasons.append("there is no backout plan, so the rollback could not be proven")
    else:
        rollback_diff = diff(baseline, after_backout)
        rollback_ok = not rollback_diff and not backout_errors
        if backout_errors:
            reasons.append(f"{len(backout_errors)} line(s) of the backout were refused: "
                           + "; ".join(backout_errors[:3]))
        if rollback_diff:
            reasons.append(f"the backout did not restore {len(rollback_diff)} check(s), e.g. "
                           + ", ".join(d["check"] for d in rollback_diff[:4]))

    if untestable:
        reasons.append("the lab has no copy of: " + ", ".join(untestable))

    broken = bool(apply_errors or unexpected or failed or backout_errors
                  or (after_backout is not None and rollback_diff))
    if broken:
        status = NO_GO
    elif untestable or not change.backout:
        status = NEEDS_REVIEW
    else:
        status = GO
        reasons.append("only the expected checks changed, and the backout restored the baseline")
    return Verdict(status=status, reasons=reasons, unexpected=unexpected, expected=expected,
                   failed_assertions=failed, rollback_ok=rollback_ok, rollback_diff=rollback_diff)
