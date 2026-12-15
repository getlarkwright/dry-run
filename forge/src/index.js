// Dry Run: Forge backend for the issue panel and the Rovo actions.
//
// The plan and its last rehearsal live in the app's own storage (Forge KVS), keyed by the work
// item's id. Not in an issue property: anyone with edit access can rewrite those through the
// REST API, and a forged "last rehearsal" could put GO next to a plan that never ran (review
// 12-15). A result is only shown or posted when the runner says it was for this ticket and for
// this exact plan text (sha256). Rehearsals run on the Dry Run runner through Forge Remote;
// Atlassian signs every call and the runner refuses anything unsigned.
import Resolver from '@forge/resolver';
import api, { route, invokeRemote } from '@forge/api';
import { kvs } from '@forge/kvs';
import { createHash } from 'node:crypto';
import { DEMOS } from './demos.js';
import { describeChange } from './shared/labels.js';

const STATUSES = new Set(['GO', 'NO-GO', 'NEEDS REVIEW']);
const KEY_RE = /^[A-Z][A-Z0-9_]{0,19}-[0-9]{1,9}$/;
const JOB_RE = /^[a-f0-9]{24}$/;
const FINAL = new Set(['done', 'error']);

class UserError extends Error {}

// ---------- runner
async function runner(path, method = 'GET', body) {
  const res = await invokeRemote('runner', {
    path,
    method,
    headers: { 'content-type': 'application/json' },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  let data = {};
  try {
    data = await res.json();
  } catch (e) {
    data = {};
  }
  if (!res.ok) {
    const msg = data && data.error ? data.error : `the Dry Run lab answered ${res.status}`;
    throw new UserError(msg);
  }
  return data;
}

// ---------- the work item
function checkKey(key) {
  if (!KEY_RE.test(String(key || ''))) throw new UserError('give a Jira work item key, like CHG-12');
  return key;
}

const sha256 = (text) => createHash('sha256').update(text, 'utf8').digest('hex');
// The short id people see in the panel and in every comment, so a verdict can be matched to
// the exact plan it was for.
const planId = (text) => sha256(text).slice(0, 8);

// As the user: proves they can see the work item, and gives its stable id.
async function issueOf(issueKey) {
  const res = await api.asUser().requestJira(route`/rest/api/3/issue/${checkKey(issueKey)}?fields=summary`);
  if (!res.ok) throw new UserError(`cannot open ${issueKey}`);
  const data = await res.json();
  return { id: String(data.id), key: data.key || issueKey, summary: (data.fields && data.fields.summary) || '' };
}

// Saving a plan or starting a rehearsal (which posts a comment) needs edit access to the item.
async function requireEdit(issue) {
  const res = await api.asUser().requestJira(
    route`/rest/api/3/mypermissions?issueKey=${issue.key}&permissions=EDIT_ISSUES`);
  const data = res.ok ? await res.json() : {};
  const edit = data.permissions && data.permissions.EDIT_ISSUES;
  if (!edit || !edit.havePermission) throw new UserError(`you need edit access to ${issue.key} to do that`);
}

const stateKey = (issue) => `dry-run-plan-${issue.id}`;
const readState = async (issue) => (await kvs.get(stateKey(issue))) || {};
const writeState = (issue, state) => kvs.set(stateKey(issue), state);

async function postComment(issue, content) {
  await api.asApp().requestJira(route`/rest/api/3/issue/${issue.key}/comment`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ body: { version: 1, type: 'doc', content } }),
  });
}

// Comments are posted as the app, so they carry only fixed words, numbers and hex ids: no text
// from the plan or from the router's replies.
async function commentVerdict(issue, job, planText) {
  const v = job.result.verdict;
  const status = STATUSES.has(v.status) ? v.status : 'UNKNOWN';
  const n = (list) => (Array.isArray(list) ? list.length : 0);
  const receipt = String(job.result.receipt || '').replace(/[^a-f0-9]/g, '').slice(0, 16);
  const text = (s) => ({ type: 'text', text: s });
  const body = {
    version: 1,
    type: 'doc',
    content: [
      { type: 'paragraph', content: [{ type: 'text', text: `Dry Run: ${status}. `, marks: [{ type: 'strong' }] },
        text(`${n(v.unexpected)} unexpected change(s), ${n(v.failed_assertions)} must-hold check(s) failed. `
          + `Rollback ${v.rollback_ok === true ? 'proven' : 'not proven'}.`)] },
      { type: 'paragraph', content: [text(`Plan ${planId(planText)}, receipt ${receipt}. Rehearsed on a lab copy of the `
          + 'network; open the Dry Run panel for the evidence. If the plan changes, this verdict no longer applies.')] },
    ],
  };
  await postComment(issue, body.content);
}

// When a plan that already has a verdict is replaced, say so on the ticket, so an old GO comment
// is never read as approval of the new plan.
async function commentPlanChanged(issue, oldText) {
  await postComment(issue, [{ type: 'paragraph', content: [
    { type: 'text', text: 'Dry Run: plan changed. ', marks: [{ type: 'strong' }] },
    { type: 'text', text: `The verdict for plan ${planId(oldText)} no longer applies; the new plan has not been rehearsed yet.` },
  ] }]);
}

// ---------- shared operations (panel and actions)
// `replace`: the panel's Save is a person's own click, so it replaces. The agent must say so
// explicitly, after asking the person, or an existing plan is left alone.
async function savePlan(issueKey, text, { replace = true, via = 'panel', accountId = null } = {}) {
  if (typeof text !== 'string' || !text.trim()) throw new UserError('the plan is empty');
  const issue = await issueOf(issueKey);
  await requireEdit(issue);
  const state = await readState(issue);
  if (state.text && state.text !== text && replace !== true) {
    throw new UserError(`${issue.key} already has a Dry Run plan. Show the person both plans and ask `
      + 'before replacing it; then call again with replace set to true.');
  }
  const check = await runner('/v1/validate', 'POST', { text });
  await writeState(issue, { text, savedAt: Date.now(), savedVia: via, savedBy: accountId, last: null });
  const hadVerdict = state.last && state.last.status === 'done' && state.text && state.text !== text;
  if (hadVerdict) await commentPlanChanged(issue, state.text);
  return { ok: true, planId: planId(text), devices: check.devices, untestable: check.untestable, hasBackout: check.has_backout };
}

async function start(issueKey) {
  const issue = await issueOf(issueKey);
  await requireEdit(issue);
  const state = await readState(issue);
  if (!state.text) throw new UserError(`${issue.key} has no Dry Run plan yet`);
  const job = await runner('/v1/rehearsals', 'POST', {
    text: state.text,
    ticket: { key: issue.key, summary: issue.summary },
  });
  // Re-read before writing: if the plan was replaced meanwhile, this job is for the old one.
  const now = await readState(issue);
  if (now.text === state.text) {
    await writeState(issue, { ...now, last: { jobId: job.id, textSha256: sha256(state.text), status: job.status, startedAt: Date.now() } });
  }
  return job;
}

// A result counts only for the ticket it was run for and the exact plan text now saved.
function belongs(job, issue, state) {
  return Boolean(job && job.ticket && job.ticket.key === issue.key && typeof state.text === 'string'
    && job.text_sha256 === sha256(state.text));
}

async function poll(issueKey, jobId) {
  const issue = await issueOf(issueKey);
  const state = await readState(issue);
  const last = state.last || {};
  const id = jobId || last.jobId;
  if (!id) throw new UserError(`${issue.key} has not been rehearsed yet`);
  if (!JOB_RE.test(id)) throw new UserError('that is not a Dry Run job id');
  const job = await runner(`/v1/rehearsals/${id}`);
  if (!belongs(job, issue, state)) {
    throw new UserError(`that rehearsal was for another ticket or an older version of this plan; rehearse ${issue.key} again`);
  }
  if (FINAL.has(job.status) && last.jobId === id && !FINAL.has(last.status)) {
    const v = job.result && job.result.verdict;
    const now = await readState(issue);              // re-read: never undo a plan saved meanwhile
    const nowLast = now.last || {};
    if (now.text === state.text && nowLast.jobId === id && !FINAL.has(nowLast.status)) {
      await writeState(issue, {
        ...now,
        last: { ...nowLast, status: job.status, verdict: v ? v.status : null, receipt: job.result ? job.result.receipt : null, finishedAt: Date.now() },
      });
      if (job.status === 'done') await commentVerdict(issue, job, state.text);
    }
  }
  return job;
}

function brief(job) {
  // What the agent needs, without the full snapshots.
  const out = { jobId: job.id, status: job.status, step: job.step, position: job.position };
  if (job.error) out.error = job.error;
  if (job.result) {
    const v = job.result.verdict;
    out.verdict = v.status;
    out.reasons = v.reasons;
    out.unexpectedChanges = v.unexpected.slice(0, 12).map(describeChange);
    out.expectedChanges = v.expected.length;
    out.failedChecks = v.failed_assertions;
    out.rollbackRestoredStart = v.rollback_ok;
    out.rollbackDifferences = v.rollback_diff.slice(0, 12).map(describeChange);
    out.untestable = job.result.untestable;
    out.receipt = job.result.receipt;
    out.timings = job.result.timings;
  }
  return out;
}

// ---------- panel
const resolver = new Resolver();
const keyOf = (req) => checkKey(req.context.extension.issue.key);

function wrap(fn) {
  return async (req) => {
    try {
      return { ok: true, ...(await fn(req)) };
    } catch (e) {
      if (e instanceof UserError) return { ok: false, error: e.message };
      console.error('panel error', e && e.message);
      return { ok: false, error: 'something went wrong; try again' };
    }
  };
}

resolver.define('getState', wrap(async (req) => {
  const issue = await issueOf(keyOf(req));
  const state = await readState(issue);
  return { issueKey: issue.key, text: state.text || '', planId: state.text ? planId(state.text) : null, last: state.last || null, demos: DEMOS.map(({ id, title }) => ({ id, title })) };
}));
const by = (req) => ({ replace: true, via: 'panel', accountId: req.context.accountId || null });
resolver.define('savePlan', wrap(async (req) => savePlan(keyOf(req), req.payload.text, by(req))));
resolver.define('loadDemo', wrap(async (req) => {
  const demo = DEMOS.find((d) => d.id === req.payload.demoId);
  if (!demo) throw new UserError('no such demo');
  const saved = await savePlan(keyOf(req), demo.text, by(req));
  return { text: demo.text, planId: saved.planId };
}));
resolver.define('start', wrap(async (req) => ({ job: await start(keyOf(req)) })));
resolver.define('poll', wrap(async (req) => ({ job: await poll(keyOf(req), req.payload.jobId) })));
resolver.define('lab', wrap(async () => ({ lab: await runner('/v1/lab') })));

export const panelHandler = resolver.getDefinitions();

// ---------- Rovo actions (also the MCP tools)
function keyFrom(payload) {
  const ctx = (payload && payload.context && payload.context.jira) || {};
  return checkKey(payload.issueKey || ctx.issueKey);
}

function action(fn) {
  return async (payload) => {
    try {
      return await fn(payload || {});
    } catch (e) {
      if (e instanceof UserError) return { error: e.message };
      console.error('action error', e && e.message);
      return { error: 'Dry Run hit an error; try again' };
    }
  };
}

const PLAN_GUIDE = [
  'Write plans as text with these sections:',
  'APPLY <router>  then FRR config lines (router bgp ..., neighbor ..., interface ..., ip ...).',
  '  Interface changes: "link eth1 mtu 1400" or "link eth1 down".',
  'BACKOUT <router>  then the exact undo lines.',
  'MAY CHANGE  then comma-separated checks the change is meant to affect, wildcards allowed:',
  '  bgp:<router>~<neighbour>, rib:<router>~<prefix>, reach:<host>-><host>, mtu:<host>-><host>.',
  'MUST HOLD  then lines like "reach:noc1->web1 = true".',
  'Anything that changes and is not under MAY CHANGE makes the verdict NO-GO.',
].join('\n');

export const getLab = action(async () => ({ ...(await runner('/v1/lab')), howToWritePlans: PLAN_GUIDE }));
export const getChangePlan = action(async (p) => {
  const issue = await issueOf(keyFrom(p));
  const state = await readState(issue);
  return { issueKey: issue.key, plan: state.text || null, lastRehearsal: state.last || null };
});
export const saveChangePlan = action(async (p) => savePlan(keyFrom(p), p.planText, { replace: p.replace === true || p.replace === 'true', via: 'agent' }));
export const startRehearsal = action(async (p) => {
  const job = await start(keyFrom(p));
  return { ...brief(job), note: 'A rehearsal takes about two minutes. Ask for the result with this job id.' };
});
export const getRehearsal = action(async (p) => brief(await poll(keyFrom(p), p.jobId)));
