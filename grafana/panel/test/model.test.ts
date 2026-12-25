import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  count, dollars, duration, formatDetail, readMessagesText, readTrace, readTurns, snippet, toolSummary, whereTimeWent,
  type Step,
} from '../src/model.ts';

const at = (seconds: number) => String(BigInt(seconds) * 1_000_000_000n);
const span = (id: string, parent: string, operation: string, name: string, start: number, end: number, more: object = {}, status = {}) => ({
  spanId: id, parentSpanId: parent, startTimeUnixNano: at(start), endTimeUnixNano: at(end), status,
  attributes: Object.entries({
    'gen_ai.operation.name': operation,
    [operation === 'chat' ? 'gen_ai.request.model' : 'gen_ai.tool.name']: name,
    ...more,
  }).map(([key, value]) => ({ key, value: typeof value === 'number' ? { doubleValue: value } : { stringValue: value } })),
});
const trace = (...spans: object[]) => ({ batches: [{ scopeSpans: [{ spans }] }] });
const whole = { start: 0, end: 100_000 };
const step = (kind: 'model' | 'tool', start: number, end: number, parent?: string): Step => ({ id: `${kind}${start}`, parent, kind, name: '', depth: 0, start, end, failed: false });

test('reads the turns, oldest first, and leaves out what Tempo does not know', () => {
  const frame = {
    length: 3,
    fields: [
      { name: 'traceIdHidden', values: ['b2', 'a1', '../../admin'] },
      { name: 'time', values: [5000, 1000, 1] },
      { name: 'duration', values: [2e9, 1e9, 1] },
      { name: 'stintd.turn.origin', values: ['human', 'nil', 'human'] },
      { name: 'stintd.turn.outcome', values: ['error', 'completed', 'completed'] },
      { name: 'stintd.session.title', values: ['Fix login', 'nil', 'Ignored'] },
    ],
  };
  assert.deepEqual(readTurns([frame, { length: 0, fields: [] }]), [
    { traceId: 'a1', start: 1000, end: 2000, origin: undefined, outcome: 'completed', title: undefined },
    { traceId: 'b2', start: 5000, end: 7000, origin: 'human', outcome: 'error', title: 'Fix login' },
  ]);
});

test('puts a subagent inside the tool that started it', () => {
  const found = readTrace(trace(
    span('m2', 'root', 'chat', 'opus', 60, 70),
    span('m1', 'root', 'chat', 'opus', 0, 10),
    span('t1', 'm1', 'execute_tool', 'Agent', 10, 50),
    span('s1', 't1', 'chat', 'haiku', 12, 20),
    span('s2', 's1', 'execute_tool', 'Read', 20, 21),
    span('t2', 'm1', 'execute_tool', 'Bash', 11, 12)
  ), whole);
  assert.deepEqual(found.steps.map((s) => [s.name, s.depth]), [
    ['opus', 0], ['Agent', 0], ['haiku', 1], ['Read', 1], ['Bash', 0], ['opus', 0],
  ]);
  assert.deepEqual([found.modelCalls, found.toolCalls], [3, 3]);
});

test('adds up tokens and prices, and says when a price is missing', () => {
  const priced = span('a', '', 'chat', 'opus', 0, 1, { 'stintd.cost.usd': 0.5, 'gen_ai.usage.output_tokens': 10 });
  const found = readTrace(trace(priced, priced, span('b', '', 'chat', 'new', 1, 2, { 'gen_ai.usage.output_tokens': 5 })), whole);
  assert.deepEqual([found.cost, found.outputTokens, found.costIsPartial, found.modelCalls], [0.5, 15, true, 2]);
  const unknown = readTrace(trace(span('b', '', 'chat', 'new', 1, 2)), whole);
  assert.deepEqual([unknown.cost, unknown.outputTokens, unknown.costIsPartial], [undefined, undefined, false]);
});

test('counts failures', () => {
  const failed = span('t', '', 'execute_tool', 'Bash', 0, 1, {}, { code: 'STATUS_CODE_ERROR' });
  assert.equal(readTrace(trace(failed, span('u', '', 'execute_tool', 'Bash', 1, 2)), whole).failed, 1);
});

test('survives a trace that goes in a circle, and an empty one', () => {
  readTrace(trace(span('a', 'b', 'chat', 'x', 0, 1), span('b', 'a', 'chat', 'x', 0, 1)), whole);
  assert.deepEqual(readTrace({}, whole).parts, [{ kind: 'other', start: 0, end: 100_000 }]);
});

test('splits all of the time once', () => {
  const parts = whereTimeWent([step('model', 10, 20), step('tool', 15, 40, 'agent'), step('tool', 30, 50), step('model', 90, 200)], 0, 100);
  assert.deepEqual(parts.map((p) => [p.kind, p.start, p.end]), [
    ['other', 0, 10], ['model', 10, 20], ['tool', 20, 50], ['other', 50, 90], ['model', 90, 100],
  ]);
});

test('a model call does not count while its own tool runs, but a subagent does', () => {
  const parts = whereTimeWent([
    step('model', 0, 100), step('tool', 20, 80, 'model0'), step('tool', 30, 40, 'model0'), step('model', 50, 60, 'tool20'),
  ], 0, 100);
  assert.deepEqual(parts.map((p) => [p.kind, p.start, p.end]), [
    ['model', 0, 20], ['tool', 20, 50], ['model', 50, 60], ['tool', 60, 80], ['model', 80, 100],
  ]);
});

test('a call that lasts the whole turn does not hide the tools beside it', () => {
  const parts = whereTimeWent([step('model', 0, 100, 'turn'), step('tool', 20, 80, 'turn'), step('model', 50, 60, 'tool20')], 0, 100);
  assert.deepEqual(parts.map((p) => [p.kind, p.start, p.end]), [
    ['model', 0, 20], ['tool', 20, 50], ['model', 50, 60], ['tool', 60, 80], ['model', 80, 100],
  ]);
});

test('writes numbers short', () => {
  assert.deepEqual([0, 999.6, 9960, 59_700, 90_000, 3_599_900, 5_400_000, 3 * 86_400_000].map(duration),
    ['0 ms', '1.0 s', '10 s', '1m', '1m 30s', '1h', '1h 30m', '3 days']);
  assert.deepEqual([0, 0.001, 1.239].map(dollars), ['$0.00', '<$0.01', '$1.24']);
  assert.deepEqual([999, 1500, 12_300, 999_900].map(count), ['999', '1.5K', '12K', '1.0M']);
});

test('reads titles, prompts, replies, and tool details from spans', () => {
  const turnSpan = {
    spanId: 'root', startTimeUnixNano: at(0), endTimeUnixNano: at(10),
    attributes: [
      { key: 'gen_ai.operation.name', value: { stringValue: 'invoke_agent' } },
      { key: 'stintd.session.title', value: { stringValue: 'Check file size' } },
      { key: 'gen_ai.input.messages', value: { stringValue: JSON.stringify([{ role: 'user', parts: [{ type: 'text', content: 'How big is a.txt?' }] }]) } },
    ],
  };
  const chat = span('m1', 'root', 'chat', 'opus', 1, 3, {
    'gen_ai.output.messages': JSON.stringify([{ role: 'assistant', parts: [{ type: 'text', content: 'Let me check.' }] }]),
  });
  const tool = span('t1', 'm1', 'execute_tool', 'Bash', 3, 5, {
    'gen_ai.tool.call.arguments': '{"command":"wc -c a.txt"}',
    'gen_ai.tool.call.result': '42 a.txt',
  });
  const found = readTrace(trace(turnSpan, chat, tool), whole);
  assert.equal(found.title, 'Check file size');
  assert.equal(found.prompt, 'How big is a.txt?');
  assert.equal(found.steps[0].output, 'Let me check.');
  assert.equal(found.steps[1].input, '{"command":"wc -c a.txt"}');
  assert.equal(found.steps[1].result, '42 a.txt');
  assert.equal(readMessagesText('plain fallback'), 'plain fallback');
  assert.equal(readMessagesText(undefined), undefined);
  // Cut at any place, also inside an escape.
  const long = JSON.stringify([{ role: 'user', parts: [{ type: 'text', content: 'say "hi"\n\u0001 now' }] }]);
  const from = long.indexOf('say') + 1;
  for (let end = from; end < long.length; end++) {
    const text = readMessagesText(long.slice(0, end))!;
    assert.ok(text.endsWith('\n… [cut short by Tempo]'), text);
    assert.ok('say "hi"\n\u0001 now'.startsWith(text.replace('\n… [cut short by Tempo]', '')), text);
  }
  assert.equal(toolSummary('{"command":"wc -c a.txt"}'), 'wc -c a.txt');
  assert.equal(toolSummary('{"other":"val"}'), 'val');
  assert.equal(snippet('hello\n\tworld', 8), 'hello w…');
  assert.equal(formatDetail('{"a":1}'), '{\n  "a": 1\n}');
  assert.equal(formatDetail('plain'), 'plain');
});
