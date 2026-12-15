import React, { useEffect, useRef, useState } from 'react';
import ForgeReconciler, {
  Box,
  Button,
  ButtonGroup,
  CodeBlock,
  DynamicTable,
  Heading,
  Inline,
  LoadingButton,
  Lozenge,
  ProgressBar,
  SectionMessage,
  Spinner,
  Stack,
  Strong,
  Text,
  TextArea,
} from '@forge/react';
import { invoke } from '@forge/bridge';
import { label, show } from '../shared/labels.js';

const STEPS = [
  'Waiting for the lab',
  'Starting a fresh copy of the lab',
  'Waiting for the lab to come up and settle',
  'Applying the change',
  'Checking the lab after the change',
  'Running the backout plan',
  'Checking the lab is back to where it started',
  'Removing the lab copy',
];
const POLL_MS = 4000;
const VERDICT = {
  GO: { lozenge: 'success', box: 'success', title: 'GO: the rehearsal matched the ticket' },
  'NO-GO': { lozenge: 'removed', box: 'error', title: 'NO-GO: the change did something the ticket did not say' },
  'NEEDS REVIEW': { lozenge: 'moved', box: 'warning', title: 'NEEDS REVIEW: the lab could not test all of it' },
};
const PLAN_HELP =
  'APPLY <router>, then config lines. BACKOUT <router>, then the undo. ' +
  'MAY CHANGE, then the checks this change is meant to affect (wildcards allowed). ' +
  'Interface changes: "link eth3 mtu 1400". Anything else that changes makes it NO-GO.';

function seconds(s) {
  if (s === undefined || s === null) return '';
  const m = Math.floor(s / 60);
  return m ? `${m} min ${Math.round(s % 60)} s` : `${Math.round(s)} s`;
}

function ChangesTable({ caption, rows, expectedColumn }) {
  const head = {
    cells: [
      { key: 'check', content: 'Check' },
      { key: 'before', content: 'Before' },
      { key: 'after', content: 'After' },
      ...(expectedColumn ? [{ key: 'expected', content: 'In the ticket?' }] : []),
    ],
  };
  const body = rows.map((d, i) => {
    const kind = String(d.check).split(':')[0];
    return {
      key: `${d.check}-${i}`,
      cells: [
        { key: 'check', content: label(d.check) },
        { key: 'before', content: show(kind, d.before) },
        { key: 'after', content: show(kind, d.after) },
        ...(expectedColumn
          ? [{ key: 'expected', content: <Lozenge appearance={d.expected ? 'success' : 'removed'}>{d.expected ? 'expected' : 'not expected'}</Lozenge> }]
          : []),
      ],
    };
  });
  return <DynamicTable caption={caption} head={head} rows={body} rowsPerPage={8} />;
}

function Result({ job }) {
  const r = job.result;
  const v = r.verdict;
  const look = VERDICT[v.status] || VERDICT['NEEDS REVIEW'];
  const changes = [
    ...v.unexpected.map((d) => ({ ...d, expected: false })),
    ...v.expected.map((d) => ({ ...d, expected: true })),
  ];
  const checks = Object.keys(r.baseline || {}).length;
  return (
    <Stack space="space.200">
      <SectionMessage appearance={look.box} title={look.title}>
        {v.reasons.map((reason, i) => (
          <Text key={i}>{reason}</Text>
        ))}
      </SectionMessage>
      {changes.length > 0 ? (
        <ChangesTable caption="What changed during the change" rows={changes} expectedColumn />
      ) : (
        <Text>Nothing in the lab changed when the change was applied.</Text>
      )}
      {v.failed_assertions.length > 0 && (
        <SectionMessage appearance="error" title="Checks the ticket said must hold">
          {v.failed_assertions.map((f, i) => (
            <Text key={i}>
              {label(f.check)}: wanted {String(f.wanted)}, got {String(f.got)}
            </Text>
          ))}
        </SectionMessage>
      )}
      <Inline space="space.100" alignBlock="center">
        <Lozenge appearance={v.rollback_ok ? 'success' : 'removed'}>
          {v.rollback_ok ? 'Rollback proven' : 'Rollback not proven'}
        </Lozenge>
        <Text>
          {v.rollback_ok
            ? 'After the backout, every check matched the starting state.'
            : r.after_backout
              ? 'After the backout, the lab did not return to where it started.'
              : 'There was no backout to test.'}
        </Text>
      </Inline>
      {v.rollback_diff.length > 0 && <ChangesTable caption="Still different after the backout" rows={v.rollback_diff} />}
      <Text>
        Receipt <Strong>{r.receipt.slice(0, 16)}</Strong> · {checks} checks compared · lab {r.lab.name} ({r.lab.frr}) ·
        took {seconds(Object.values(r.timings || {}).reduce((a, b) => a + b, 0))}
      </Text>
    </Stack>
  );
}

function Running({ job }) {
  const index = Math.max(0, STEPS.indexOf(job.step));
  return (
    <Stack space="space.100">
      <Inline space="space.100" alignBlock="center">
        <Spinner size="small" />
        <Text>
          <Strong>{job.step || 'Waiting for the lab'}</Strong>
          {job.status === 'queued' && job.position > 0 ? ` (${job.position} ahead of you)` : ''}
        </Text>
      </Inline>
      <ProgressBar value={(index + 1) / (STEPS.length + 1)} />
      <Text>A rehearsal takes about two minutes. You can leave this page; the result is saved on the ticket.</Text>
    </Stack>
  );
}

function App() {
  const [state, setState] = useState(null);
  const [error, setError] = useState(null);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState('');
  const [busy, setBusy] = useState(false);
  const [job, setJob] = useState(null);
  const timer = useRef(null);

  const call = async (name, payload) => {
    const res = await invoke(name, payload || {});
    if (!res.ok) {
      setError(res.error);
      return null;
    }
    setError(null);
    return res;
  };

  const load = async () => {
    const res = await call('getState');
    if (!res) return;
    setState(res);
    if (res.last && res.last.jobId) {
      const p = await call('poll', { jobId: res.last.jobId });
      if (p) setJob(p.job);
    }
  };

  useEffect(() => {
    load();
    return () => timer.current && clearTimeout(timer.current);
  }, []);

  useEffect(() => {
    if (!job || job.status === 'done' || job.status === 'error') return undefined;
    timer.current = setTimeout(async () => {
      const p = await call('poll', { jobId: job.id });
      if (p) setJob(p.job);
    }, POLL_MS);
    return () => clearTimeout(timer.current);
  }, [job]);

  if (!state && !error) return <Spinner label="Loading Dry Run" />;
  if (!state) return <SectionMessage appearance="error" title="Dry Run could not load">{error}</SectionMessage>;

  const save = async () => {
    setBusy(true);
    const res = await call('savePlan', { text: draft });
    setBusy(false);
    if (res) {
      setState({ ...state, text: draft, planId: res.planId, last: null });
      setJob(null);
      setEditing(false);
    }
  };

  const loadDemo = async (demoId) => {
    setBusy(true);
    const res = await call('loadDemo', { demoId });
    setBusy(false);
    if (res) {
      setState({ ...state, text: res.text, planId: res.planId, last: null });
      setJob(null);
    }
  };

  const rehearse = async () => {
    setBusy(true);
    const res = await call('start');
    setBusy(false);
    if (res) setJob(res.job);
  };

  const running = job && (job.status === 'queued' || job.status === 'running');

  return (
    <Stack space="space.200">
      {error && (
        <SectionMessage appearance="error" title="That did not work">
          <Text>{error}</Text>
        </SectionMessage>
      )}

      {editing ? (
        <Stack space="space.100">
          <Text>{PLAN_HELP}</Text>
          <TextArea value={draft} onChange={(e) => setDraft(e.target.value)} resize="vertical" isMonospaced minimumRows={12} />
          <ButtonGroup>
            <LoadingButton appearance="primary" isLoading={busy} onClick={save}>Check and save</LoadingButton>
            <Button onClick={() => setEditing(false)}>Cancel</Button>
          </ButtonGroup>
        </Stack>
      ) : state.text ? (
        <Stack space="space.100">
          <Heading size="small">Change plan</Heading>
          {state.planId && <Text>Plan id <Strong>{state.planId}</Strong> (every Dry Run comment names the plan it was for)</Text>}
          <CodeBlock text={state.text} language="text" showLineNumbers={false} />
          <ButtonGroup>
            <LoadingButton appearance="primary" isLoading={busy} isDisabled={running} onClick={rehearse}>
              Rehearse on a lab copy
            </LoadingButton>
            <Button isDisabled={running} onClick={() => { setDraft(state.text); setEditing(true); }}>Edit plan</Button>
          </ButtonGroup>
        </Stack>
      ) : (
        <Stack space="space.100">
          <Heading size="small">Rehearse this change before the window</Heading>
          <Text>
            Dry Run applies the plan to a fresh lab copy of the network, checks what really changed, runs your backout,
            and proves the network came back. You get GO or NO-GO with the evidence.
          </Text>
          <ButtonGroup>
            <Button appearance="primary" onClick={() => { setDraft(''); setEditing(true); }}>Write a plan</Button>
          </ButtonGroup>
        </Stack>
      )}

      {!editing && !running && (
        <Box>
          <Text><Strong>Try a demo change:</Strong></Text>
          <Inline space="space.050" shouldWrap>
            {state.demos.map((d) => (
              <Button key={d.id} appearance="subtle" isDisabled={busy} onClick={() => loadDemo(d.id)}>{d.title}</Button>
            ))}
          </Inline>
        </Box>
      )}

      {running && <Running job={job} />}
      {job && job.status === 'error' && (
        <SectionMessage appearance="warning" title="The rehearsal stopped">
          <Text>{job.error}</Text>
        </SectionMessage>
      )}
      {job && job.status === 'done' && job.result && <Result job={job} />}
    </Stack>
  );
}

ForgeReconciler.render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
