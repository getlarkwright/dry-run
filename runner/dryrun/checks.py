"""Read the lab and turn what it says into a snapshot: a flat dict of check name to value.

Check names (the ticket's `may_change` patterns match these):
    reach:web1->db1           True if web1 can ping db1
    reach:noc1->spine1        True if the management host can ping a router's loopback
    mtu:web1->db1             True if a full 1500-byte packet gets through with don't-fragment set
    bgp:leaf3~spine1          the BGP session state: Established, Down or Shutdown
                              (the neighbour by name when the lab knows it, else its address)
    rib:leaf1~10.1.3.0/24     how many working next hops the router has for that prefix

Values are normalised so a healthy lab gives the same snapshot every time: a BGP session that is
flapping between Active and Connect is just Down, and only 10.0.0.0/8 routes count (the lab's
management network is not part of the change).
"""
import concurrent.futures
import ipaddress
import json
from typing import Protocol

LAB_NET = ipaddress.ip_network("10.0.0.0/8")
PING_COUNT, PING_WAIT_S = "2", "1"
MTU_PAYLOAD = "1472"          # 1472 + 8 ICMP + 20 IP = 1500


class Driver(Protocol):
    def exec(self, node: str, argv: list[str], timeout: float = 20) -> tuple[int, str]:
        """Run argv inside a lab node (never through a shell). Returns (exit code, output)."""


def bgp_states(summary_json: str) -> dict[str, str]:
    """`show bgp summary json` -> {peer ip: Established | Down | Shutdown}."""
    try:
        data = json.loads(summary_json or "{}")
    except json.JSONDecodeError:
        return {}
    peers = (data.get("ipv4Unicast") or {}).get("peers") or {}
    out = {}
    for peer, info in peers.items():
        state = str(info.get("state", ""))
        if state == "Established":
            out[peer] = "Established"
        elif info.get("peerState") == "Admin" or "Admin" in state:
            out[peer] = "Shutdown"
        else:
            out[peer] = "Down"
    return out


def rib(route_json: str) -> dict[str, int]:
    """`show ip route json` -> {prefix: number of installed next hops}, lab prefixes only."""
    try:
        data = json.loads(route_json or "{}")
    except json.JSONDecodeError:
        return {}
    out = {}
    for prefix, entries in data.items():
        try:
            if not ipaddress.ip_network(prefix).subnet_of(LAB_NET):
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
        snap[f"bgp:{router}~{peer_names.get(peer, peer)}"] = state
    _, routes = driver.exec(router, ["vtysh", "-c", "show ip route json"])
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


def healthy(snap: dict, inventory: dict) -> list[str]:
    """What is wrong with a baseline: every session up and every ping answering. [] = healthy."""
    problems = [k for k, v in snap.items() if k.startswith("bgp:") and v != "Established"]
    problems += [k for k, v in snap.items() if k.startswith(("reach:", "mtu:")) and v is not True]
    if not any(k.startswith("bgp:") for k in snap):
        problems.append("no BGP sessions seen")
    return problems
