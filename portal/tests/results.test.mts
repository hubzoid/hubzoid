import assert from 'node:assert/strict';
import { resultArtifacts, resultSummary, workflowCommand, createWorkflowCommand, shortRunId } from '../src/lib/results.ts';
const id = 'a123456789012345678';
const output = JSON.stringify({ title: 'Weekly report', artifact: { id, title: 'Weekly report', url: `https://hub.example.com/portal/artifacts/${id}` } });
assert.equal(resultSummary(output), 'Weekly report');
assert.deepEqual(resultArtifacts(output), [{ title: 'Weekly report', url: `/portal/artifacts/${id}` }]);
for (const url of ['javascript:alert(1)', '/portal/artifacts/wrong', 'https://evil.example/collect', `/portal/artifacts/${id}?token=secret`]) {
  const links = resultArtifacts(JSON.stringify({ id, url }));
  assert.ok(links.every((x) => x.url === `/portal/artifacts/${id}`));
}
assert.deepEqual(resultArtifacts("{'artifact': 'old Python repr'}"), []);
assert.equal(resultSummary('Plain answer'), 'Plain answer');
// HUB-140 F21: plain values are labelled, not bare numbers.
assert.equal(resultSummary('3'), 'Returned 3');
assert.equal(resultSummary(JSON.stringify({ checked: 12, low_stock: 3 })), 'checked: 12 · low stock: 3');
assert.equal(resultSummary(JSON.stringify([1, 2])), '2 items');
assert.equal(workflowCommand('cancel', "run';touch /tmp/unwanted", "/srv/hubs/Finance Hub"), "hubzoid schedule cancel '/srv/hubs/Finance Hub' 'run'\\'';touch /tmp/unwanted'");
console.log('Workflow result and command checks passed');

assert.equal(shortRunId('manual:5b5e27d62e4144e09f588847ae01b0a8@hz-finance-eab762a0'), 'ae01b0a8');
assert.equal(shortRunId('manual:d24c19affcfd4d56940f0a55e49f1191@hz-finance-eab762a0'), 'e49f1191');
assert.equal(shortRunId('mc-2026-09-01'), 'mc-2026-09-01');

assert.equal(workflowCommand('run', 'md:weekly', '/srv/hubs/finance'), "hubzoid schedule run '/srv/hubs/finance' 'md:weekly'");
assert.equal(createWorkflowCommand('/srv/hubs/Finance Hub'), "hubzoid new workflow my-workflow '/srv/hubs/Finance Hub'");
assert.equal(workflowCommand('run', 'weekly', "/srv/O'Brien"), "hubzoid schedule run '/srv/O'\\''Brien' 'weekly'");
// More than three values: the first plain ones and how many more, never "4 result fields".
assert.equal(resultSummary(JSON.stringify({ waiting: 5, oldest_days: 9, items: [1], by: { a: 1 } })), 'waiting: 5 · oldest days: 9 · 2 more');
assert.equal(resultSummary(JSON.stringify({ items: [1], by: { a: 1 } })), 'Open the run for the result');
