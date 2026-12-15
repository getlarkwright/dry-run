"""A change plan, as it sits on the ticket, and the rules it must meet before it touches a lab.

Shape (JSON):
    {
      "apply":   {"leaf3": {"vtysh": ["router bgp 65103", " neighbor 10.255.1.4 shutdown"],
                            "links": [{"iface": "eth1", "mtu": 1400}]}},
      "backout": {"leaf3": {"vtysh": ["router bgp 65103", " no neighbor 10.255.1.4 shutdown"]}},
      "expect":  {"may_change": ["bgp:leaf3~*", "rib:*"],
                  "after": [{"check": "reach:noc1->web1", "value": true}]}
    }

Nothing here runs anything. Commands only ever reach a device as an argument list (no shell), and
each config line must start with a word on the allowlist, so a ticket cannot reach a shell.
"""
import dataclasses
import fnmatch
import ipaddress
import re

MAX_DEVICES = 10
MAX_LINES_PER_DEVICE = 200
MAX_LINE_CHARS = 200
MAX_LINKS_PER_DEVICE = 8

# The first word of every vtysh config line. Anything else (start-shell, write, copy, do, run,
# show, clear, debug, terminal, configure file, end ...) is refused before the lab is touched.
# ("end" is out because it leaves config mode; the runner also checks vtysh reached the last
# line, so extra "exit" lines that would leave vtysh early are caught too.)
VTYSH_ALLOWED_FIRST_WORDS = frozenset({
    "router", "neighbor", "network", "address-family", "exit-address-family", "exit",
    "interface", "ip", "ipv6", "no", "route-map", "match", "set", "on-match", "continue", "call",
    "bgp", "redistribute", "description", "shutdown", "aggregate-address", "maximum-paths",
    "timers", "distance", "table-map", "bfd", "link-detect", "multicast", "bandwidth",
    "access-list", "!",
})
IFACE_RE = re.compile(r"^(eth(?:[1-9]|[1-9][0-9])|lo)$")     # never eth0: that is the lab's management port
# The lab's management network. A plan may not name it, its port (eth0) or any address in it:
# that is the only way out of the lab, so routes, neighbours and sources through it are refused.
MGMT_NET = ipaddress.ip_network("172.31.254.0/24")
_ADDR_TOKEN_RE = re.compile(r"^[0-9a-fA-F:.]+(/[0-9]{1,3})?$")
DEVICE_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
PRINTABLE_RE = re.compile(r"^[\x20-\x7e]*$")
CHECK_KEY_RE = re.compile(r"^(reach|mtu|bgp|rib):[A-Za-z0-9./:*?~>\-\[\]]{1,80}$")
GLOB_CHARS = set("*?[")
MTU_MIN, MTU_MAX = 576, 9600         # the lab's links start at 9500 (containerlab's default)


class ChangeError(ValueError):
    """The plan is malformed or asks for something the lab will not do."""


@dataclasses.dataclass(frozen=True)
class LinkOp:
    iface: str
    mtu: int | None = None
    state: str | None = None          # "up" or "down"


@dataclasses.dataclass(frozen=True)
class DeviceOps:
    vtysh: tuple[str, ...] = ()
    links: tuple[LinkOp, ...] = ()


@dataclasses.dataclass(frozen=True)
class Assertion:
    check: str
    value: object


@dataclasses.dataclass(frozen=True)
class Change:
    apply: dict[str, DeviceOps]
    backout: dict[str, DeviceOps]
    may_change: tuple[str, ...] = ()
    after: tuple[Assertion, ...] = ()

    def devices(self) -> set[str]:
        return set(self.apply) | set(self.backout)

    def expected(self, key: str) -> bool:
        """True if the ticket said this check may change."""
        return any(fnmatch.fnmatchcase(key, pattern) for pattern in self.may_change)


def _ops(device: str, raw: object, where: str) -> DeviceOps:
    if not isinstance(raw, dict):
        raise ChangeError(f"{where}.{device} must be an object")
    unknown = set(raw) - {"vtysh", "links"}
    if unknown:
        raise ChangeError(f"{where}.{device} has unknown keys: {', '.join(sorted(unknown))}")
    lines = raw.get("vtysh", [])
    if isinstance(lines, str):
        lines = lines.splitlines()
    if not isinstance(lines, list) or not all(isinstance(x, str) for x in lines):
        raise ChangeError(f"{where}.{device}.vtysh must be a list of lines")
    lines = [x.rstrip() for x in lines if x.strip()]
    if len(lines) > MAX_LINES_PER_DEVICE:
        raise ChangeError(f"{where}.{device} has {len(lines)} lines; the limit is {MAX_LINES_PER_DEVICE}")
    for n, line in enumerate(lines, 1):
        if len(line) > MAX_LINE_CHARS or not PRINTABLE_RE.match(line):
            raise ChangeError(f"{where}.{device} line {n} is too long or has non-printable characters")
        first = line.split()[0].lower()
        if first not in VTYSH_ALLOWED_FIRST_WORDS:
            raise ChangeError(f"{where}.{device} line {n} starts with '{first}', which the lab does not "
                              f"run. Config lines only (router, neighbor, interface, ip, no, ...)")
        if _touches_mgmt(line):
            raise ChangeError(f"{where}.{device} line {n} names the lab's management port or network "
                              f"(eth0 or {MGMT_NET}), which plans may not use")
    links_raw = raw.get("links", [])
    if not isinstance(links_raw, list) or len(links_raw) > MAX_LINKS_PER_DEVICE:
        raise ChangeError(f"{where}.{device}.links must be a list of at most {MAX_LINKS_PER_DEVICE}")
    links = []
    for item in links_raw:
        if not isinstance(item, dict) or set(item) - {"iface", "mtu", "state"}:
            raise ChangeError(f"{where}.{device}.links entries take iface, mtu and state only")
        iface = item.get("iface")
        if not isinstance(iface, str) or not IFACE_RE.match(iface):
            raise ChangeError(f"{where}.{device}.links iface must look like eth1")
        mtu, state = item.get("mtu"), item.get("state")
        if mtu is None and state is None:
            raise ChangeError(f"{where}.{device}.links {iface}: give an mtu or a state")
        if mtu is not None and (not isinstance(mtu, int) or isinstance(mtu, bool)
                                or not MTU_MIN <= mtu <= MTU_MAX):
            raise ChangeError(f"{where}.{device}.links {iface}: mtu must be {MTU_MIN} to {MTU_MAX}")
        if state is not None and state not in ("up", "down"):
            raise ChangeError(f"{where}.{device}.links {iface}: state must be up or down")
        links.append(LinkOp(iface=iface, mtu=mtu, state=state))
    return DeviceOps(vtysh=tuple(lines), links=tuple(links))


def _touches_mgmt(line: str) -> bool:
    for token in line.replace(",", " ").split():
        if token.lower() == "eth0":
            return True
        if _ADDR_TOKEN_RE.match(token) and ("." in token or ":" in token):
            try:
                net = ipaddress.ip_network(token, strict=False)
            except ValueError:
                continue
            if net.version == MGMT_NET.version and net.subnet_of(MGMT_NET):
                return True
    return False


def _may_change_ok(pattern: str) -> bool:
    """reach: and mtu: patterns must name at least one host: 'reach:*->db1' is fine, but
    'reach:*' would wave through a change that cuts off every host."""
    family, _, rest = pattern.partition(":")
    if family not in ("reach", "mtu"):
        return True
    src, arrow, dst = rest.partition("->")
    if not arrow:
        return False
    return not (GLOB_CHARS & set(src)) or not (GLOB_CHARS & set(dst))


def _section(raw: object, where: str, known_devices: set[str]) -> dict[str, DeviceOps]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ChangeError(f"{where} must be an object of device name to commands")
    if len(raw) > MAX_DEVICES:
        raise ChangeError(f"{where} names {len(raw)} devices; the limit is {MAX_DEVICES}")
    out = {}
    for device, ops in raw.items():
        if not isinstance(device, str) or not DEVICE_RE.match(device):
            raise ChangeError(f"{where}: '{device}' is not a valid device name")
        out[device] = _ops(device, ops, where)
    return out


def parse(raw: object, known_devices: set[str]) -> tuple[Change, list[str]]:
    """Validate a plan. Returns the change and the devices it names that the lab does not have.

    Devices missing from the lab are not an error: the verdict becomes NEEDS REVIEW, because the
    lab could not test that part.
    """
    if not isinstance(raw, dict):
        raise ChangeError("the change plan must be a JSON object")
    unknown = set(raw) - {"apply", "backout", "expect"}
    if unknown:
        raise ChangeError(f"unknown keys: {', '.join(sorted(unknown))}")
    apply = _section(raw.get("apply"), "apply", known_devices)
    backout = _section(raw.get("backout"), "backout", known_devices)
    if not apply:
        raise ChangeError("the plan has nothing to apply")
    expect = raw.get("expect") or {}
    if not isinstance(expect, dict) or set(expect) - {"may_change", "after"}:
        raise ChangeError("expect takes may_change and after only")
    may = expect.get("may_change", [])
    if not isinstance(may, list) or not all(isinstance(x, str) and CHECK_KEY_RE.match(x) for x in may):
        raise ChangeError("expect.may_change must be a list of check names like reach:web1->db1 or rib:leaf1~*")
    broad = [x for x in may if not _may_change_ok(x)]
    if broad:
        raise ChangeError(f"'{broad[0]}' is too broad: reach and mtu checks must name at least one "
                          f"host, like reach:*->db1")
    after_raw = expect.get("after", [])
    if not isinstance(after_raw, list):
        raise ChangeError("expect.after must be a list")
    after = []
    for item in after_raw:
        if (not isinstance(item, dict) or set(item) != {"check", "value"}
                or not isinstance(item["check"], str) or not CHECK_KEY_RE.match(item["check"])
                or "*" in item["check"] or not isinstance(item["value"], (bool, int, str))):
            raise ChangeError("expect.after entries look like {\"check\": \"reach:noc1->web1\", \"value\": true}")
        after.append(Assertion(item["check"], item["value"]))
    change = Change(apply=apply, backout=backout, may_change=tuple(may), after=tuple(after))
    missing = sorted(change.devices() - known_devices)
    return change, missing


# ---------------------------------------------------------------------------------------------
# The text form people type into the ticket. It turns into the JSON shape above.
#
#     APPLY leaf3
#     router bgp 65103
#      neighbor 10.255.1.4 shutdown
#     link eth1 mtu 1400
#
#     BACKOUT leaf3
#     router bgp 65103
#      no neighbor 10.255.1.4 shutdown
#
#     MAY CHANGE
#     bgp:leaf3~spine1, bgp:spine1~leaf3
#
#     MUST HOLD
#     reach:noc1->web1 = true
#
# Section words are not case sensitive. Lines starting with # are notes. "link <iface> mtu N"
# and "link <iface> up|down" are interface changes; every other line is router config.
MAX_TEXT_CHARS = 32_000
_HEADER_RE = re.compile(r"^(apply|backout)\s+([A-Za-z0-9_-]+)\s*:?\s*$", re.I)
_LINK_RE = re.compile(r"^link\s+(\S+)\s+(?:(mtu)\s+(\S+)|(up|down))\s*$", re.I)
_ASSERT_RE = re.compile(r"^(\S+)\s*=\s*(\S+)$")


def _value(text: str):
    low = text.lower()
    if low in ("true", "yes", "up"):
        return True
    if low in ("false", "no"):
        return False
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return text


def parse_text(text: object) -> dict:
    """Text plan -> the JSON plan `parse` takes. Raises ChangeError with the line number."""
    if not isinstance(text, str):
        raise ChangeError("the plan text must be a string")
    if len(text) > MAX_TEXT_CHARS:
        raise ChangeError(f"the plan is longer than {MAX_TEXT_CHARS} characters")
    raw: dict = {"apply": {}, "backout": {}, "expect": {"may_change": [], "after": []}}
    section, device = None, None
    for n, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        header = _HEADER_RE.match(stripped)
        if header:
            section, device = header.group(1).lower(), header.group(2)
            raw[section].setdefault(device, {"vtysh": [], "links": []})
            continue
        upper = stripped.upper().rstrip(":")
        if upper in ("MAY CHANGE", "MUST HOLD"):
            section, device = upper, None
            continue
        if section is None:
            raise ChangeError(f"line {n}: start with a section, e.g. 'APPLY leaf1'")
        if section == "MAY CHANGE":
            raw["expect"]["may_change"] += [x.strip() for x in stripped.split(",") if x.strip()]
        elif section == "MUST HOLD":
            m = _ASSERT_RE.match(stripped.replace(" = ", "="))
            if not m:
                raise ChangeError(f"line {n}: write checks to hold as 'reach:noc1->web1 = true'")
            raw["expect"]["after"].append({"check": m.group(1), "value": _value(m.group(2))})
        else:
            link = _LINK_RE.match(stripped)
            ops = raw[section][device]
            if link:
                iface, mtu, state = link.group(1), link.group(3), link.group(4)
                if mtu is not None:
                    if not mtu.isdigit():
                        raise ChangeError(f"line {n}: mtu must be a number")
                    ops["links"].append({"iface": iface, "mtu": int(mtu)})
                else:
                    ops["links"].append({"iface": iface, "state": state.lower()})
            elif stripped.lower().startswith("link "):
                raise ChangeError(f"line {n}: write interface changes as 'link eth1 mtu 1400' or 'link eth1 down'")
            else:
                ops["vtysh"].append(line.rstrip())
    for section in ("apply", "backout"):
        for dev, ops in raw[section].items():
            if not ops["links"]:
                del ops["links"]
    if not raw["backout"]:
        del raw["backout"]
    return raw


def to_text(raw: dict) -> str:
    """The JSON plan back to text (for showing a plan the agent or the demo wrote)."""
    out = []
    for section in ("apply", "backout"):
        for dev, ops in (raw.get(section) or {}).items():
            out.append(f"{section.upper()} {dev}")
            lines = ops.get("vtysh", [])
            out += lines.splitlines() if isinstance(lines, str) else list(lines)
            for link in ops.get("links", []):
                out.append(f"link {link['iface']} mtu {link['mtu']}" if link.get("mtu") is not None
                           else f"link {link['iface']} {link['state']}")
            out.append("")
    expect = raw.get("expect") or {}
    if expect.get("may_change"):
        out += ["MAY CHANGE", ", ".join(expect["may_change"]), ""]
    if expect.get("after"):
        out.append("MUST HOLD")
        out += [f"{a['check']} = {str(a['value']).lower()}" for a in expect["after"]]
        out.append("")
    return "\n".join(out).rstrip() + "\n"
