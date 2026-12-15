# Dry Run

Rehearse a network change on a lab copy before the change window. Dry Run is a Jira app (Atlassian
Forge) for the engineer with a Saturday maintenance window and the change board that has to
approve it on Thursday.

> Work in progress for Atlassian Codegeist 2026. This page grows as the build does.

## What it does

On a change ticket you write the plan the way you would anyway: the config lines, the backout,
and what you expect to change. Then you press **Rehearse on a lab copy**. Dry Run:

1. starts a fresh copy of the network (real FRR routers in containerlab, not a simulator),
2. waits for it to settle and records a baseline: every BGP session, every route's working paths,
   host-to-host reachability, and full-size packets with don't-fragment set,
3. applies the change, waits for the network to settle, and records it again,
4. runs your backout and checks the network came back to the baseline,
5. gives a verdict, and posts it on the ticket with a receipt (a SHA-256 of the whole run).

| Verdict | When |
|---|---|
| **GO** | only the things the ticket said would change did change, and the backout restored the start |
| **NO-GO** | something changed that the ticket did not mention, a line was refused, a "must hold" check failed, or the backout did not restore the start |
| **NEEDS REVIEW** | the lab could not test part of it (a device it has no copy of, or no backout to prove) |

The verdict is plain code (`runner/dryrun/verdict.py`). No language model decides it. The Rovo
agent drafts plans from plain English and explains results, and it is told never to state a
verdict that did not come from a rehearsal.

## What the lab adds over a careful read

We tested that, and the honest answer is narrower than we first thought.

A reader with no lab (a fresh Claude Opus 5.5) was given every router's starting config, the
exact verdict rules and the first 20 planted tickets, with our answers stripped
(`evals/baseline/`). **It matched our answer key on all 20**, including the hard one below. So on
textbook cases, a careful expert reading the full configs finds most problems too.

The hard one: "drain spine1 from leaf3" reads exactly like the safe "drain spine1 from leaf1",
but leaf3 is the management leaf, and with eBGP loop prevention nothing else can carry spine1's
loopback to it. The NOC goes blind to spine1 for the whole window.

Then the lab proved our own answer key wrong on one case, and the reader with it. Case 07 raises
a fabric link to MTU 9100 and "rolls back" to 1500. We, and the reader, called it safe. But the
lab's links start at 9500, which no router config shows, so the backout leaves the fabric smaller
than it found it. Nothing pings differently, so a ping check would miss it too. We changed that
answer to NO-GO, with the reason and date in the case file, and re-scored the reader: 19 of 20.

What the lab gives that a read does not:

- **Evidence, not an opinion.** The change board gets the measured before, after and
  after-rollback state of every session, route and path, plus a receipt. It does not get a
  prediction.
- **The backout is run, not read.** The rollback counts as proven only when every check is
  back and stays back. Each router's running config and interface MTU and up/down state must
  match the start too. A rollback plan is the part people check least.
- **Nobody has to hold five router configs in their head.** A real change ticket does not carry
  them. Our reader had all of them, the exact rules, and the paired tickets side by side.
- **Real systems surprise you.** Building this, the real lab caught things our own reasoning
  had missed:
  - The lab links' real MTU (above).
  - The hosts' 10-minute path-MTU cache made a correct MTU rollback look broken.
  - FRR prints "% Configuration applied with notes" after a good commit, which our first runner
    read as a refusal.
  - vtysh quits silently, with exit code 0, after one `exit` too many, and stops at the first
    refused line. Either way, the rest of the plan never runs.
  - containerlab puts firewall ACCEPT rules above ours on every deploy.

  None of that shows up on paper.

## Results

21 planted change requests, each with a known right answer and the reason (`evals/cases`), run
on the real lab with `evals/run_evals.py`. Every run's summary is kept in `evals/results/`,
misses included.

| Runner | Cases | Match the answer key | Notes |
|---|---|---|---|
| 0.1.0 | 20 | 19 | case 13 miss: FRR's "applied with notes" read as a refusal |
| 0.2.0 | 21 | 21 | after the first security review's fixes |
| 0.2.1 | 21 | 21 | after the second review's fixes; the version deployed |
| reading only, no lab | 20 | 19 | full configs and exact rules, see above |

About 70 seconds per rehearsal: a fresh lab, baseline, change, backout, proof, teardown.

The cases are ours, written before the runs, so they test what we thought of. The first time
the lab disagreed with us (case 07), the lab was right.

## Layout

- `forge/`: the Forge app: issue panel (UI Kit), Rovo agent, five actions, and the same actions
  as MCP tools (`rovo:mcp`).
- `runner/`: the rehearsal service the app calls through Forge Remote. Python, Starlette.
- `lab/`: the lab copy. `gen_lab.py` writes the containerlab topology and FRR configs from one
  table.
- `evals/`: planted change requests with known right answers.

## Safety

Two independent reviews (12-15) went over the runner, the service and the app. Every finding is
fixed or listed under known limits below.

- The runner accepts only calls signed by Atlassian (Forge Invocation Token, checked against
  Atlassian's keys, our app id and issuer). Unsigned calls get 401. Results are visible only to
  the Jira site that asked for them.
- Plans can only hold router config lines whose first word is on an allowlist, and interface MTU
  or up/down changes. They may not name the lab's management port (eth0) or network. Nothing
  reaches a shell; every command is an argument list.
- Each rehearsal gets a fresh lab that is destroyed after. Lab nodes have no route out. The lab's
  management bridge has a fixed name, and the VM's firewall drops anything forwarded off it or
  sent from it to the VM. We tested this from inside a lab, including with a route added by hand
  and with a lab loopback as the source.
- The plan and its last result live in the app's own storage, which Jira users cannot edit. A
  result is shown or posted only if it was for this ticket and this exact plan text (sha256).
  Every comment names the plan id. Replacing a plan that had a verdict posts "plan changed".
- Comments posted as the app carry fixed words, counts and hex ids only. Errors never include
  host details.
- Per site: 2 runs open at once and 30 a day. Request bodies are capped at 64 KB.

## Known limits

- The lab is a copy. A GO means the rehearsal passed on the copy, not that the change cannot
  fail on the real network, and devices the lab does not have make the verdict NEEDS REVIEW.
- Route checks count working next hops per prefix. They do not record which next hops, so a
  change that swaps one path for another with the same count is only seen through pings and
  the rollback config check.
- The shared queue holds 25 runs. Enough separate Jira sites could fill it; each site is capped,
  but the queue is not shared out fairly between sites.
- The agent's "replace the saved plan" guard depends on the agent asking first, and on the
  `replace` flag it sends.

## Run it yourself

You need a Linux box with Docker and [containerlab](https://containerlab.dev) (we use 0.83), and a
user in the `docker` and `clab_admins` groups. Rehearsals need no Atlassian account:

```
python3 lab/gen_lab.py                       # writes lab/acme-dc/ from the table in gen_lab.py
cd runner && uv venv .venv && uv pip install --python .venv/bin/python starlette uvicorn "pyjwt[crypto]" httpx
.venv/bin/python -m dryrun.cli ../evals/cases/02-drain-spine1-from-leaf3.txt   # one rehearsal, about a minute
.venv/bin/python ../evals/run_evals.py       # all 21 cases, about 25 minutes
```

Running the lab firewall (`runner/deploy/lab-firewall.sh`, as root) first is strongly advised: it
keeps lab traffic off your network.

The service that the Jira app calls is `python -m dryrun.server`. It needs `DRYRUN_APP_ID` (your
Forge app id) and runs as the systemd unit in `runner/deploy/`. The Forge app is in `forge/`: point
`remotes.runner.baseUrl` in `manifest.yml` at your service, then `forge register`, `forge deploy`
and `forge install`.

## Tests

```
cd runner && uv venv .venv && uv pip install --python .venv/bin/python starlette uvicorn "pyjwt[crypto]" httpx
.venv/bin/python -m unittest discover -s tests -t .
```

## License

MIT
