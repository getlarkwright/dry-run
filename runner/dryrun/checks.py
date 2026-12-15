"""Read the lab and turn what it says into a snapshot: a flat dict of check name to value.

Check names (the ticket's `may_change` patterns match these):
    reach:web1->db1           True if web1 can ping db1
    reach:noc1->spine1        True if the management host can ping a router's loopback
    mtu:web1->db1             True if a full 1500-byte packet gets through with don't-fragment set
    bgp:leaf3~spine1          the BGP session state: Established, Down or Shutdown
                              (the neighbour by name when the lab knows it, else its address)
    rib:leaf1~10.1.3.0/24     how many working next hops the router has for that prefix (IPv4 and
                              IPv6, every prefix: a new default route shows up too)

Values are normalised so a healthy lab gives the same snapshot every time: a BGP session that is
flapping between Active and Connect is just Down. Two kinds of route are left out because they
are not part of the network under test: the lab's management network, and IPv6 link-local
(fe80::/10, which every interface has).

`config_state` is read separately, before the change and after the backout: each router's running
config and its interfaces' MTU and up/down state. A backout only counts as proven when those match
too, so config a backout forgot to remove is caught even when it changes nothing the pings see.
"""
import concurrent.futures
import ipaddress
import json
from typing import Protocol

MGMT_NET = ipaddress.ip_network("172.31.254.0/24")
LINK_LOCAL6 = ipaddress.ip_network("fe80::/10")
PING_COUNT, PING_WAIT_S = "2", "1"
MTU_PAYLOAD = "1472"          # 1472 + 8 ICMP + 20 IP = 1500


class Driver(Protocol):
    def exec(self, node: str, argv: list[str], timeout: float = 20) -> tuple[int, str]:
        """Run argv inside a lab node (never through a shell). Returns (exit code, output)."""


def bgp_states(summary_json: str) -> dict[str, str]:
    """`show bgp summary json` -> {peer: Established | Down | Shutdown}.

    IPv4 unicast peers are keyed by address alone (the names the lab knows); peers of any other
    address family get "/<family>" after the address, so an IPv6 or EVPN session is seen too."""
    try:
        data = json.loads(summary_json or "{}")
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for family, block in sorted(data.items()):
        peers = (block or {}).get("peers") if isinstance(block, dict) else None
        if not isinstance(peers, dict):
            continue
        for peer, info in peers.items():
            info = info if isinstance(info, dict) else {}
            state = str(info.get("state", ""))
            if state == "Established":
                value = "Established"
            elif info.get("peerState") == "Admin" or "Admin" in state:
                value = "Shutdown"
            else:
                value = "Down"
            out[peer if family == "ipv4Unicast" else f"{peer}/{family}"] = value
    return out


def _ignored(net) -> bool:
    for skip in (MGMT_NET, LINK_LOCAL6):
        if net.version == skip.version and net.subnet_of(skip):
            return True
    return False


def rib(route_json: str) -> dict[str, int]:
    """`show ip route json` or `show ipv6 route json` -> {prefix: number of installed next hops}."""
    try:
        data = json.loads(route_json or "{}")
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for prefix, entries in data.items():
        try:
            if _ignored(ipaddress.ip_network(prefix)):
                continue
        except (ValueError, TypeError):
            continue
        for entry in entries:
            if not entry.get("selected"):
                continue
            hops = [h for h in entry.get("nexthops", []) if h.get("fib") or h.get("directlyConnected")]
            out[prefix] = max(out.get(prefix, 0), len(hops))
    return out


def _router(driver: Driver, router: str, peer_names: dict[str, str]) -> dict:
    snap = {}
    _, summary = driver.exec(router, ["vtysh", "-c", "show bgp summary json"])
    for peer, state in bgp_states(summary).items():
        addr, _, family = peer.partition("/")
        name = peer_names.get(addr, addr)
        snap[f"bgp:{router}~{name}/{family}" if family else f"bgp:{router}~{name}"] = state
    for cmd in ("show ip route json", "show ipv6 route json"):
        _, routes = driver.exec(router, ["vtysh", "-c", cmd])
        for prefix, hops in rib(routes).items():
            snap[f"rib:{router}~{prefix}"] = hops
    return snap


def _ping(driver: Driver, src: str, dst_ip: str, mtu: bool) -> bool:
    argv = ["ping", "-c", PING_COUNT, "-W", PING_WAIT_S, "-q"]
    if mtu:
        # A host remembers a smaller path MTU for 10 minutes after it hears "fragmentation
        # needed", so after a correct backout the ping would still fail from the host's memory.
        # Flush that memory first: we measure the path, not the host's cache of it. (The lab's
        # ping is iputils 20200428, which has no "-M probe"; checked on the VM 12-15.)
        driver.exec(src, ["ip", "route", "flush", "cache"], timeout=5)
        argv += ["-M", "do", "-s", MTU_PAYLOAD]
    code, _ = driver.exec(src, argv + [dst_ip], timeout=10)
    return code == 0


def plan_pings(inventory: dict) -> list[tuple[str, str, str, bool]]:
    """(check name, source host, destination ip, mtu test?) for every ping the snapshot runs."""
    hosts = inventory["hosts"]
    jobs = []
    for src in sorted(hosts):
        for dst in sorted(hosts):
            if src != dst:
                jobs.append((f"reach:{src}->{dst}", src, hosts[dst], False))
                jobs.append((f"mtu:{src}->{dst}", src, hosts[dst], True))
    mgmt = inventory["mgmt_host"]
    for router, lo in sorted(inventory["loopbacks"].items()):
        jobs.append((f"reach:{mgmt}->{router}", mgmt, lo, False))
    return jobs


def snapshot(driver: Driver, inventory: dict, workers: int = 8) -> dict:
    """Everything the verdict compares, read from the lab right now."""
    snap = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        peers = inventory.get("peers", {})
        routers = {pool.submit(_router, driver, r, peers.get(r, {})): r for r in inventory["routers"]}
        pings = {pool.submit(_ping, driver, src, ip, mtu): key
                 for key, src, ip, mtu in plan_pings(inventory)}
        for fut in routers:
            snap.update(fut.result())
        for fut, key in pings.items():
            snap[key] = fut.result()
    return dict(sorted(snap.items()))


UNREADABLE = "<could not read>"
# Lines of `show running-config` that say nothing about the configuration itself.
_CONFIG_NOISE = ("Building configuration", "Current configuration", "frr version", "end")


def running_config(text: str) -> list[str]:
    return [l.rstrip() for l in text.splitlines()
            if l.strip() and l.strip() != "!" and not l.strip().startswith(_CONFIG_NOISE)]


def links(ip_link_text: str) -> dict[str, str]:
    """`ip -o link show` -> {iface: "mtu N up|down"} for the lab's data ports (not eth0)."""
    out = {}
    for line in ip_link_text.splitlines():
        parts = line.split()
        if len(parts) < 5 or not parts[0].rstrip(":").isdigit():
            continue
        name = parts[1].rstrip(":").split("@")[0]
        if name == "eth0" or not (name.startswith("eth") or name == "lo"):
            continue
        flags = parts[2].strip("<>").split(",")
        mtu = parts[parts.index("mtu") + 1] if "mtu" in parts else "?"
        out[name] = f"mtu {mtu} {'up' if 'UP' in flags else 'down'}"
    return out


def config_state(driver: Driver, inventory: dict) -> dict:
    """{router: {"config": [lines], "links": {iface: "mtu N up|down"}}} for every router."""
    def one(router):
        code, text = driver.exec(router, ["vtysh", "-c", "show running-config"])
        lcode, ltext = driver.exec(router, ["ip", "-o", "link", "show"])
        return router, {"config": running_config(text) if code == 0 else [UNREADABLE],
                        "links": links(ltext) if lcode == 0 else {"?": "could not read"}}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        return dict(sorted(pool.map(one, inventory["routers"])))


def config_diff(before: dict, after: dict) -> list[dict]:
    """What a backout left behind: config lines added or missing, and interfaces that differ."""
    out = []
    for router in sorted(set(before) | set(after)):
        b, a = before.get(router, {}), after.get(router, {})
        bc, ac = b.get("config", []), a.get("config", [])
        added = [l for l in ac if l not in bc]
        removed = [l for l in bc if l not in ac]
        ifaces = sorted(k for k in set(b.get("links", {})) | set(a.get("links", {}))
                        if b.get("links", {}).get(k) != a.get("links", {}).get(k))
        unreadable = UNREADABLE in bc or UNREADABLE in ac or "?" in b.get("links", {}) \
            or "?" in a.get("links", {})
        if unreadable:
            added = added or [UNREADABLE]
        if added or removed or ifaces or (bc != ac) or unreadable:
            out.append({"device": router, "added": added[:20], "removed": removed[:20],
                        "links": {k: [b.get("links", {}).get(k), a.get("links", {}).get(k)]
                                  for k in ifaces},
                        "reordered": not added and not removed and bc != ac})
    return out


def healthy(snap: dict, inventory: dict) -> list[str]:
    """What is wrong with a baseline: every session up and every ping answering. [] = healthy."""
    problems = [k for k, v in snap.items() if k.startswith("bgp:") and v != "Established"]
    problems += [k for k, v in snap.items() if k.startswith(("reach:", "mtu:")) and v is not True]
    if not any(k.startswith("bgp:") for k in snap):
        problems.append("no BGP sessions seen")
    return problems
