#!/bin/sh
# Keep lab traffic inside the lab. The lab's management subnet (see lab/gen_lab.py) may talk to
# itself and to this VM, never be forwarded anywhere else. Safe to run more than once.
set -eu
LAB_MGMT="172.31.254.0/24"
rule() { iptables -C DOCKER-USER "$@" 2>/dev/null || iptables -I DOCKER-USER "$@"; }
rule -s "$LAB_MGMT" ! -d "$LAB_MGMT" -j DROP
rule -d "$LAB_MGMT" ! -s "$LAB_MGMT" -m conntrack ! --ctstate RELATED,ESTABLISHED -j DROP
echo "lab firewall rules in place for $LAB_MGMT"
