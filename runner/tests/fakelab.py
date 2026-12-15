"""A stand-in for the containerlab lab: same exec() interface, FRR-shaped JSON answers.

State is kept in check-name form. `effects` maps a config line (stripped) or "link:<dev>:<iface>:<x>"
to the state changes it causes, so a test describes the network's reaction in one place.
"""
import json

import pathlib

LAB_DIR = pathlib.Path(__file__).resolve().parents[2] / "lab" / "acme-dc"
INVENTORY = json.loads((LAB_DIR / "inventory.json").read_text())
VERSION = "FRRouting 10.7.1_git (fake) on Linux(6.8.0).\nCopyright 1996-2005 Kunihiro Ishiguro, et al."
ENTERS = ("router", "interface", "route-map")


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

    def __init__(self, effects=None, bad_lines=(), warmup_polls=0, flap=None, notes=False):
        self.inventory = INVENTORY
        self.effects = effects or {}
        self.bad_lines = set(bad_lines)
        self.flap = flap or {}          # check -> list of values it cycles through on each read
        self.notes = notes              # print FRR 10's "applied with notes" after a commit
        self.stderr_for = {}            # config line -> what vtysh prints on stderr for it
        self.state = {}
        self.config = {}
        self.ifaces = {}
        self.deployed = self.destroyed = 0
        self.warmup = warmup_polls
        self.calls = []

    # -- lab lifecycle
    def deploy(self):
        self.deployed += 1
        self.state = healthy_state()
        self.config = {r: [l.rstrip() for l in (LAB_DIR / f"{r}.frr.conf").read_text().splitlines()
                           if l.strip() and l.strip() != "!"] for r in INVENTORY["routers"]}
        # containerlab's veth default, as seen on the lab 12-15 (not 1500)
        self.ifaces = {r: {f"eth{i}": [9500, "up"] for i in (1, 2, 3)} for r in INVENTORY["routers"]}
        self.reads = 0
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
        if self.flap:
            view = dict(self.state)
            for key, values in self.flap.items():
                view[key] = values[self.reads % len(values)]
            return view
        return self.state

    def exec_split(self, node, argv, timeout=20):
        code, out = self.exec(node, argv, timeout)
        err = ""
        if argv[:3] == ["vtysh", "-c", "configure terminal"]:
            err = "\n".join(self.stderr_for.get(l.strip(), "") for l in argv[4::2] if l.strip() in self.stderr_for)
        return code, out, err

    def exec(self, node, argv, timeout=20):
        self.calls.append((node, tuple(argv)))
        view = self._view()
        if argv[:3] == ["vtysh", "-c", "show bgp summary json"]:
            if node == "spine1":
                self.warmup = max(0, self.warmup - 1)
                self.reads += 1
            ip_of = {name: ip for ip, name in INVENTORY["peers"][node].items()}
            peers = {ip_of[k.split("~")[1]]: v for k, v in view.items() if k.startswith(f"bgp:{node}~")}
            out = {"ipv4Unicast": {"peers": {
                p: ({"state": "Established", "peerState": "OK"} if v == "Established" else
                    {"state": "Idle", "peerState": "Admin"} if v == "Shutdown" else
                    {"state": "Active", "peerState": "OK"}) for p, v in peers.items()}}}
            return 0, json.dumps(out)
        if argv[:3] == ["vtysh", "-c", "show ip route json"]:
            routes = {"172.31.254.0/24": [{"selected": True, "nexthops": [{"directlyConnected": True}]}]}
            for k, v in view.items():
                if k.startswith(f"rib:{node}~"):
                    routes[k.split("~")[1]] = [{"selected": True, "nexthops": [{"fib": True}] * v}]
            return 0, json.dumps(routes)
        if argv[:3] == ["vtysh", "-c", "show ipv6 route json"]:
            # every interface has a link-local route; the snapshot must ignore them
            return 0, json.dumps({"fe80::/64": [{"selected": True, "nexthops": [{"fib": True}] * 3}],
                                  **{k.split("~")[1]: [{"selected": True, "nexthops": [{"fib": True}] * v}]
                                     for k, v in view.items() if k.startswith(f"rib:{node}~") and ":" in k.split("~")[1]}})
        if argv[:3] == ["vtysh", "-c", "show running-config"]:
            return 0, "Building configuration...\n\nCurrent configuration:\n!\nfrr version 10.7.1\n" + \
                "\n".join(self.config.get(node, [])) + "\n!\nend\n"
        if argv == ["ip", "-o", "link", "show"]:
            rows = ["1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 qdisc noqueue state UNKNOWN",
                    "2: eth0@if90: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue state UP"]
            for i, (name, (mtu, st)) in enumerate(sorted(self.ifaces.get(node, {}).items()), 3):
                flags = "BROADCAST,MULTICAST,UP,LOWER_UP" if st == "up" else "BROADCAST,MULTICAST"
                rows.append(f"{i}: {name}@if{100 + i}: <{flags}> mtu {mtu} qdisc noqueue state "
                            f"{'UP' if st == 'up' else 'DOWN'}")
            return 0, "\n".join(rows)
        if argv[0] == "ping":
            dst = argv[-1]
            name = next((h for h, ip in {**INVENTORY["hosts"], **INVENTORY["loopbacks"]}.items()
                         if ip == dst), None)
            kind = "mtu" if "-M" in argv else "reach"
            return (0 if view.get(f"{kind}:{node}->{name}") is True else 1), ""
        if argv[:3] == ["vtysh", "-c", "configure terminal"]:
            assert argv[-4:] == ["-c", "end", "-c", "show version"], argv[-4:]
            lines = [argv[i + 1].strip() for i in range(3, len(argv) - 4, 2)]
            out, depth = [], 0             # 0 = config mode, -1 = left config mode
            for line in lines:
                word = line.split()[0]
                if word == "exit":
                    if depth < 0:
                        return 0, "\n".join(out)        # vtysh quits: the rest never runs
                    depth -= 1
                    continue
                if depth < 0 or line in self.bad_lines:
                    out.append(f"% Unknown command: {line}")
                    return 1, "\n".join(out)            # real vtysh stops at the first refusal
                if word in ENTERS:
                    depth = 1
                elif word == "address-family":
                    depth = 2
                elif word == "exit-address-family":
                    depth = 1
                self.state.update(self.effects.get(line, {}))
                cfg = self.config.setdefault(node, [])
                if word == "no":
                    target = line[3:].strip()
                    cfg[:] = [c for c in cfg if c.strip() != target]
                elif word not in ENTERS and word not in ("address-family", "exit-address-family") \
                        and line not in (c.strip() for c in cfg):
                    cfg.append(" " + line)
            if self.notes:
                out.append("% Configuration applied with notes:")
                out.append("No changes found to be committed!")
            out.append(VERSION)
            return (1 if any(l.startswith("% Unknown") for l in out) else 0), "\n".join(out)
        if argv == ["ip", "route", "flush", "cache"]:
            return 0, ""
        if argv[:4] == ["ip", "link", "set", "dev"]:
            key = f"link:{node}:{argv[4]}:{argv[-1]}"
            self.state.update(self.effects.get(key, {}))
            iface = self.ifaces.setdefault(node, {}).setdefault(argv[4], [9500, "up"])
            if "mtu" in argv:
                iface[0] = int(argv[argv.index("mtu") + 1])
            if argv[-1] in ("up", "down"):
                iface[1] = argv[-1]
            return 0, ""
        return 127, f"fake lab cannot run {argv}"
