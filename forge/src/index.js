// Dry Run: Forge backend for the issue panel and the Rovo actions.
//
// The plan lives on the work item as an entity property ("dry-run"), so it travels with the
// ticket and needs no storage of our own. Rehearsals run on the Dry Run runner through Forge
// Remote; Atlassian signs every call and the runner refuses anything unsigned.
import Resolver from '@forge/resolver';
import api, { route, invokeRemote } from '@forge/api';
import { DEMOS } from './demos.js';
import { describeChange } from './shared/labels.js';

const PROP = 'dry-run';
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

async function readState(issueKey) {
  const res = await api.asUser().requestJira(route`/rest/api/3/issue/${issueKey}/properties/${PROP}`);
  if (res.status === 404) {
    // Either no plan yet, or no such work item / no access. Tell those apart.
    const issue = await api.asUser().requestJira(route`/rest/api/3/issue/${issueKey}?fields=summary`);
    if (!issue.ok) throw new UserError(`cannot open ${issueKey}`);
    return {};
  }
  if (!res.ok) throw new UserError(`cannot read the Dry Run plan on ${issueKey} (${res.status})`);
  const data = await res.json();
  return data.value || {};
}

async function writeState(issueKey, state) {
  const res = await api.asUser().requestJira(route`/rest/api/3/issue/${issueKey}/properties/${PROP}`, {
    method: 'PUT',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(state),
  });
  if (!res.ok) throw new UserError(`cannot save on ${issueKey} (${res.status}); do you have edit access?`);
}

async function summaryOf(issueKey) {
  const res = await api.asUser().requestJira(route`/rest/api/3/issue/${issueKey}?fields=summary`);
  if (!res.ok) return '';
  const data = await res.json();
  return (data.fields && data.fields.summary) || '';
}

async function commentVerdict(issueKey, job) {
  const v = job.result.verdict;
  const first = (v.reasons && v.reasons[0]) || '';
  const text = (s) => ({ type: 'text', text: s });
  const body = {
    version: 1,
    type: 'doc',
    content: [
      { type: 'paragraph', content: [{ type: 'text', text: `Dry Run: ${v.status}. `, marks: [{ type: 'strong' }] }, text(first)] },
      { type: 'paragraph', content: [text(`Rollback ${v.rollback_ok ? 'proven' : 'not proven'}. Receipt ${job.result.receipt.slice(0, 16)}, rehearsed on a lab copy (${job.result.lab.name}).`)] },
    ],
  };
  await api.asApp().requestJira(route`/rest/api/3/issue/${issueKey}/comment`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ body }),
  });
}

// ---------- shared operations (panel and actions)
async function savePlan(issueKey, text) {
  if (typeof text !== 'string' || !text.trim()) throw new UserError('the plan is empty');
  const check = await runner('/v1/validate', 'POST', { text });
  const state = await readState(issueKey);
  await writeState(issueKey, { ...state, text, savedAt: Date.now(), last: null });
  return { ok: true, devices: check.devices, untestable: check.untestable, hasBackout: check.has_backout };
}

async function start(issueKey) {
  const state = await readState(issueKey);
  if (!state.text) throw new UserError(`${issueKey} has no Dry Run plan yet`);
  const job = await runner('/v1/rehearsals', 'POST', {
    text: state.text,
    ticket: { key: issueKey, summary: await summaryOf(issueKey) },
  });
  await writeState(issueKey, { ...state, last: { jobId: job.id, status: job.status, startedAt: Date.now() } });
  return job;
}

async function poll(issueKey, jobId) {
  const state = await readState(issueKey);
  const id = jobId || (state.last && state.last.jobId);
  if (!id) throw new UserError(`${issueKey} has not been rehearsed yet`);
  if (!JOB_RE.test(id)) throw new UserError('that is not a Dry Run job id');
  const job = await runner(`/v1/rehearsals/${id}`);
  const last = state.last || {};
  if (FINAL.has(job.status) && last.jobId === id && !FINAL.has(last.status)) {
    const v = job.result && job.result.verdict;
    await writeState(issueKey, {
      ...state,
      last: { ...last, status: job.status, verdict: v ? v.status : null, receipt: job.result ? job.result.receipt : null, finishedAt: Date.now() },
    });
    if (job.status === 'done') await commentVerdict(issueKey, job);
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
const issueOf = (req) => checkKey(req.context.extension.issue.key);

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
  const key = issueOf(req);
  const state = await readState(key);
  return { issueKey: key, text: state.text || '', last: state.last || null, demos: DEMOS.map(({ id, title }) => ({ id, title })) };
}));
resolver.define('savePlan', wrap(async (req) => savePlan(issueOf(req), req.payload.text)));
resolver.define('loadDemo', wrap(async (req) => {
  const demo = DEMOS.find((d) => d.id === req.payload.demoId);
  if (!demo) throw new UserError('no such demo');
  const key = issueOf(req);
  const state = await readState(key);
  await writeState(key, { ...state, text: demo.text, savedAt: Date.now(), last: null });
  return { text: demo.text };
}));
resolver.define('start', wrap(async (req) => ({ job: await start(issueOf(req)) })));
resolver.define('poll', wrap(async (req) => ({ job: await poll(issueOf(req), req.payload.jobId) })));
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
  const key = keyFrom(p);
  const state = await readState(key);
  return { issueKey: key, plan: state.text || null, lastRehearsal: state.last || null };
});
export const saveChangePlan = action(async (p) => savePlan(keyFrom(p), p.planText));
export const startRehearsal = action(async (p) => {
  const job = await start(keyFrom(p));
  return { ...brief(job), note: 'A rehearsal takes about two minutes. Ask for the result with this job id.' };
});
export const getRehearsal = action(async (p) => brief(await poll(keyFrom(p), p.jobId)));
