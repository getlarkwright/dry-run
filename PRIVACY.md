# Dry Run privacy notice

Dry Run is a hackathon project by Larkwright (Atlassian Codegeist 2026). This page says what data the app touches.

## What the app keeps inside Atlassian

In the app's own Forge storage, per Jira work item:
- the change plan text you save
- when it was saved, and whether it came from the panel or the Rovo agent
- the Atlassian account ID of the person who saved it
- the id and status of the last rehearsal

The app also posts comments on the work item with each verdict.

## What leaves Atlassian

When you press "Rehearse on a lab copy" (or ask the Rovo agent to), the app sends the plan text, the work item key
and the work item summary to the Dry Run runner at dryrun.larkwright.com. The runner applies the plan to a
throwaway lab network made of made-up devices, then sends back the result.

The runner keeps finished rehearsals (plan, key, summary, result) for up to 75 days, or until 3,000 newer ones push
them out, so the panel can show the evidence. It does not get your account ID, email or name. It does not touch
your real network and has no access to your Jira data beyond what is listed here.

## What we don't do

No analytics, no tracking, no selling or sharing of data, no ads.

## Removing data

Uninstalling the app removes its Forge storage. To have runner records deleted sooner, open an issue at
https://github.com/getlarkwright/dry-run/issues with your site name (don't post plan contents there).

This is a demo for a hackathon, not a commercial service. Don't put secrets or real passwords in a change plan.
