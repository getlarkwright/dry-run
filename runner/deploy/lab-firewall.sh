#!/bin/sh
# Keep lab traffic inside the lab. Safe to run more than once.
#
# The lab's management network (lab/gen_lab.py) sits on its own Linux bridge, dryrun-br0. Rules
# match that bridge by name, not by address: a router in the lab can be told to send from any
# address it owns (10.0.0.x loopbacks and so on), so source-address rules alone can be dodged
# (security review 12-15). The plan rules also refuse eth0 and the management subnet, so this is
# the second wall, not the only one.
#   1. nothing from the bridge is forwarded anywhere else (the VM's LAN, the internet)
#   2. nothing new from outside is forwarded onto the bridge
#   3. nothing from the bridge reaches services on this VM itself
set -eu
BRIDGE="dryrun-br0"
LAB_MGMT="172.31.254.0/24"
fwd() { iptables -C DOCKER-USER "$@" 2>/dev/null || iptables -I DOCKER-USER "$@"; }
inp() { iptables -C INPUT "$@" 2>/dev/null || iptables -I INPUT "$@"; }
fwd -i "$BRIDGE" ! -o "$BRIDGE" -j DROP
fwd -o "$BRIDGE" ! -i "$BRIDGE" -m conntrack ! --ctstate RELATED,ESTABLISHED -j DROP
fwd -s "$LAB_MGMT" ! -d "$LAB_MGMT" -j DROP
fwd -d "$LAB_MGMT" ! -s "$LAB_MGMT" -m conntrack ! --ctstate RELATED,ESTABLISHED -j DROP
inp -i "$BRIDGE" -j DROP
echo "lab firewall rules in place for $BRIDGE ($LAB_MGMT)"
