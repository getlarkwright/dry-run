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

## Why the lab and not a reading of the plan

Two changes from the answer key (`evals/cases/`) look the same on paper:

- drain spine1 from **leaf1** for a cable swap: GO
- drain spine1 from **leaf3** for a cable swap: NO-GO, because leaf3 is the management leaf and,
  with eBGP loop prevention, nothing else can carry spine1's loopback to it. The NOC goes blind
  to spine1 for the whole window.

Reading the plan does not tell you that. Running it does.

## Layout

- `forge/`: the Forge app: issue panel (UI Kit), Rovo agent, five actions, and the same actions
  as MCP tools (`rovo:mcp`).
- `runner/`: the rehearsal service the app calls through Forge Remote. Python, Starlette.
- `lab/`: the lab copy. `gen_lab.py` writes the containerlab topology and FRR configs from one
  table.
- `evals/`: planted change requests with known right answers.

## Safety

- The runner accepts only calls signed by Atlassian (Forge Invocation Token, checked against
  Atlassian's keys, our app id and issuer). Unsigned calls get 401.
- Plans can only hold router config lines whose first word is on an allowlist, and interface MTU
  or up/down changes. Nothing reaches a shell; every command is an argument list.
- Each rehearsal gets a fresh lab that is destroyed after. Lab nodes have no route out, and the
  VM's firewall drops anything forwarded from the lab's management network.
- Results are visible only to the Jira site that asked for them.

## Tests

```
cd runner && uv venv .venv && uv pip install --python .venv/bin/python starlette uvicorn "pyjwt[crypto]" httpx
.venv/bin/python -m unittest discover -s tests -t .
```

## License

MIT
