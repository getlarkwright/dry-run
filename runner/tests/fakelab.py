"""A stand-in for the containerlab lab: same exec() interface, FRR-shaped JSON answers.

State is kept in check-name form. `effects` maps a config line (stripped) or "link:<dev>:<iface>:<x>"
to the state changes it causes, so a test describes the network's reaction in one place.
"""
import json

import pathlib

INVENTORY = json.loads((pathlib.Path(__file__).resolve().parents[2] / "lab" / "acme-dc" /
                        "inventory.json").read_text())


def healthy_state() -> dict:
    s = {}
    leaves = {"leaf1": 1, "leaf2": 2, "leaf3": 3}
    for router, peers in INVENTORY["peers"].items():
        for name in peers.values():
            s[f"bgp:{router}~{name}"] = "Established"
    for leaf, li in leaves.items():
        s[f"rib:{leaf}~10.1.{li}.0/24"] = 1
        for other, oi in leaves.items():
            if other != leaf:
                s[f"rib:{leaf}~10.1.{oi}.0/24"] = 2
    for spine in ("spine1", "spine2"):
        for leaf, li in leaves.items():
            s[f"rib:{spine}~10.1.{li}.0/24"] = 1
    hosts = INVENTORY["hosts"]
    for a in hosts:
        for b in hosts:
            if a != b:
                s[f"reach:{a}->{b}"] = True
                s[f"mtu:{a}->{b}"] = True
    for r in INVENTORY["routers"]:
        s[f"reach:noc1->{r}"] = True
    return s


class FakeLab:
    name = "acme-dc"

    def __init__(self, effects=None, bad_lines=(), warmup_polls=0):
        self.inventory = INVENTORY
        self.effects = effects or {}
        self.bad_lines = set(bad_lines)
        self.state = {}
        self.deployed = self.destroyed = 0
        self.warmup = warmup_polls
        self.calls = []

    # -- lab lifecycle
    def deploy(self):
        self.deployed += 1
        self.state = healthy_state()
        if self.warmup:
            self._cold = {k: ("Down" if k.startswith("bgp:") else v) for k, v in self.state.items()}

    def destroy(self):
        self.destroyed += 1

    def versions(self):
        return {"containerlab": "fake", "frr": "FRRouting fake"}

    # -- exec
    def _view(self):
        if self.warmup > 0:
            return self._cold
        return self.state

    def exec(self, node, argv, timeout=20):
        self.calls.append((node, tuple(argv)))
        view = self._view()
        if argv[:3] == ["vtysh", "-c", "show bgp summary json"]:
            if node == "spine1":
                self.warmup = max(0, self.warmup - 1)
            ip_of = {name: ip for ip, name in INVENTORY["peers"][node].items()}
            peers = {ip_of[k.split("~")[1]]: v for k, v in view.items() if k.startswith(f"bgp:{node}~")}
            out = {"ipv4Unicast": {"peers": {
                p: ({"state": "Established", "peerState": "OK"} if v == "Established" else
                    {"state": "Idle", "peerState": "Admin"} if v == "Shutdown" else
                    {"state": "Active", "peerState": "OK"}) for p, v in peers.items()}}}
            return 0, json.dumps(out)
        if argv[:3] == ["vtysh", "-c", "show ip route json"]:
            routes = {"172.20.20.0/24": [{"selected": True, "nexthops": [{"fib": True}]}]}
            for k, v in view.items():
                if k.startswith(f"rib:{node}~"):
                    routes[k.split("~")[1]] = [{"selected": True, "nexthops": [{"fib": True}] * v}]
            return 0, json.dumps(routes)
        if argv[0] == "ping":
            dst = argv[-1]
            name = next((h for h, ip in {**INVENTORY["hosts"], **INVENTORY["loopbacks"]}.items()
                         if ip == dst), None)
            kind = "mtu" if "-M" in argv else "reach"
            return (0 if view.get(f"{kind}:{node}->{name}") is True else 1), ""
        if argv[:3] == ["vtysh", "-c", "configure terminal"]:
            lines = [argv[i + 1].strip() for i in range(3, len(argv) - 2, 2)]
            out = []
            for line in lines:
                if line in self.bad_lines:
                    out.append(f"% Unknown command: {line}")
                    continue
                self.state.update(self.effects.get(line, {}))
            return (1 if out else 0), "\n".join(out)
        if argv == ["ip", "route", "flush", "cache"]:
            return 0, ""
        if argv[:4] == ["ip", "link", "set", "dev"]:
            key = f"link:{node}:{argv[4]}:{argv[-1]}"
            self.state.update(self.effects.get(key, {}))
            return 0, ""
        return 127, f"fake lab cannot run {argv}"
