// Turns traces into what the panel draws. Nothing here knows about Grafana or React.

export type Kind = 'model' | 'tool' | 'other';

export interface Step {
  id: string;
  /** The step that caused it, or something that is not a step, such as the turn. */
  parent?: string;
  kind: 'model' | 'tool';
  name: string;
  /** How far it is nested. A subagent's calls are inside the tool that started it. */
  depth: number;
  start: number;
  end: number;
  failed: boolean;
  outputTokens?: number;
  cost?: number;
  /** Reply text for a model call, when content was sent. */
  output?: string;
  /** Tool arguments and result, when full content was sent. */
  input?: string;
  result?: string;
}

export interface Part {
  kind: Kind;
  start: number;
  end: number;
}

/** A turn as the list of turns has it, before its trace is loaded. */
export interface TurnInfo {
  traceId: string;
  start: number;
  end: number;
  origin?: string;
  outcome?: string;
  title?: string;
}

export interface TurnDetail {
  steps: Step[];
  parts: Part[];
  spent: Record<Kind, number>;
  modelCalls: number;
  toolCalls: number;
  failed: number;
  outputTokens?: number;
  /** Undefined when no call had a known price. */
  cost?: number;
  /** Some calls had no known price, so the cost is too low. */
  costIsPartial: boolean;
  title?: string;
  prompt?: string;
}

export interface FrameLike {
  length: number;
  fields: Array<{ name: string; values: ArrayLike<unknown> }>;
}

type Value = string | number | boolean | undefined;

interface OtlpSpan {
  spanId?: string;
  parentSpanId?: string;
  name?: string;
  startTimeUnixNano?: string;
  endTimeUnixNano?: string;
  status?: { code?: number | string };
  attributes?: Array<{ key: string; value?: Record<string, unknown> }>;
}

interface OtlpGroup {
  scopeSpans?: Array<{ spans?: OtlpSpan[] }>;
}

export interface OtlpTrace {
  batches?: OtlpGroup[];
  resourceSpans?: OtlpGroup[];
}

const milliseconds = (nanoseconds?: string) => Number(nanoseconds ?? 0) / 1e6;

/** Read the turns from the panel's query, the oldest first. */
export function readTurns(frames: FrameLike[]): TurnInfo[] {
  const turns = new Map<string, TurnInfo>();
  for (const frame of frames) {
    const column = (name: string) => frame.fields.find((field) => field.name === name)?.values;
    const ids = column('traceIdHidden');
    const starts = column('time');
    const durations = column('duration');
    if (!ids || !starts || !durations) {
      continue;
    }
    // Tempo writes "nil" for what a span does not have.
    const text = (name: string, row: number) => {
      const value = column(name)?.[row];
      return typeof value === 'string' && value && value !== 'nil' ? value : undefined;
    };
    for (let row = 0; row < frame.length; row++) {
      const traceId = String(ids[row] ?? '');
      const start = Number(starts[row]);
      const end = start + Number(durations[row]) / 1e6;
      if (!/^[0-9a-f]{1,32}$/i.test(traceId) || !Number.isFinite(end)) {
        continue;
      }
      turns.set(traceId, {
        traceId, start, end,
        origin: text('stintd.turn.origin', row),
        outcome: text('stintd.turn.outcome', row),
        title: text('stintd.session.title', row),
      });
    }
  }
  return [...turns.values()].sort((a, b) => a.start - b.start);
}

/** Extract plain text from an OTel GenAI messages JSON string. */
export function readMessagesText(raw?: Value): string | undefined {
  if (typeof raw !== 'string' || !raw) {
    return undefined;
  }
  try {
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      const texts: string[] = [];
      for (const message of parsed) {
        const parts = message && typeof message === 'object' ? (message as { parts?: unknown }).parts : undefined;
        if (!Array.isArray(parts)) {
          continue;
        }
        for (const part of parts) {
          if (part && typeof part === 'object') {
            const p = part as { type?: unknown; content?: unknown; text?: unknown };
            if (p.type === 'text' && typeof p.content === 'string' && p.content) {
              texts.push(p.content);
            } else if (p.type === 'text' && typeof p.text === 'string' && p.text) {
              texts.push(p.text);
            }
          }
        }
      }
      return texts.length ? texts.join('\n\n') : undefined;
    }
  } catch {
    // Tempo cuts long values, so show the text up to there.
    const texts = [...raw.matchAll(/"type":"text","content":"((?:[^"\\]|\\u[0-9a-fA-F]{4}|\\[^u])*)/g)]
      .map((found) => JSON.parse(`"${found[1]}"`) as string)
      .filter(Boolean);
    if (raw.startsWith('[{"role":') && texts.length) {
      return `${texts.join('\n\n')}\n… [cut short by Tempo]`;
    }
  }
  return raw;
}

/** Read the trace of one turn, as Tempo's API returns it. */
export function readTrace(trace: OtlpTrace, turn: Pick<TurnInfo, 'start' | 'end'>): TurnDetail {
  const steps = new Map<string, Step>();
  let cost: number | undefined;
  let outputTokens: number | undefined;
  let costIsPartial = false;
  let title: string | undefined;
  let prompt: string | undefined;
  for (const group of trace.batches ?? trace.resourceSpans ?? []) {
    for (const span of (group.scopeSpans ?? []).flatMap((scope) => scope.spans ?? [])) {
      const attributes = new Map<string, Value>(
        (span.attributes ?? []).map(({ key, value }) => [key, Object.values(value ?? {})[0] as Value])
      );
      const operation = attributes.get('gen_ai.operation.name');
      const text = (key: string) => {
        const value = attributes.get(key);
        return typeof value === 'string' && value ? value : undefined;
      };
      if (operation === 'invoke_agent') {
        title ??= text('stintd.session.title');
        prompt ??= readMessagesText(attributes.get('gen_ai.input.messages'));
        continue;
      }
      if (!span.spanId || (operation !== 'chat' && operation !== 'execute_tool')) {
        continue;
      }
      const number = (key: string) => (attributes.has(key) ? Number(attributes.get(key)) : undefined);
      const isModel = operation === 'chat';
      const start = milliseconds(span.startTimeUnixNano);
      const step: Step = {
        id: span.spanId,
        parent: span.parentSpanId,
        kind: isModel ? ('model' as const) : ('tool' as const),
        name: String(attributes.get(isModel ? 'gen_ai.request.model' : 'gen_ai.tool.name') ?? (isModel ? 'unknown model' : 'unknown tool')),
        depth: 0,
        start,
        end: Math.max(start, milliseconds(span.endTimeUnixNano)),
        failed: span.status?.code === 2 || span.status?.code === 'STATUS_CODE_ERROR',
        outputTokens: isModel ? number('gen_ai.usage.output_tokens') : undefined,
        cost: isModel ? number('stintd.cost.usd') : undefined,
        output: isModel ? readMessagesText(attributes.get('gen_ai.output.messages')) : undefined,
        input: !isModel ? text('gen_ai.tool.call.arguments') : undefined,
        result: !isModel ? text('gen_ai.tool.call.result') : undefined,
      };
      // Tempo can hold the same span twice.
      if (steps.has(step.id)) {
        continue;
      }
      steps.set(step.id, step);
      if (isModel) {
        costIsPartial ||= step.cost === undefined;
        cost = step.cost === undefined ? cost : (cost ?? 0) + step.cost;
        outputTokens = step.outputTokens === undefined ? outputTokens : (outputTokens ?? 0) + step.outputTokens;
      }
    }
  }
  const ordered = nest([...steps.values()]);
  const parts = whereTimeWent(ordered, turn.start, turn.end);
  const spent: Record<Kind, number> = { model: 0, tool: 0, other: 0 };
  for (const part of parts) {
    spent[part.kind] += part.end - part.start;
  }
  return {
    steps: ordered, parts, spent, cost, outputTokens, title, prompt,
    costIsPartial: cost !== undefined && costIsPartial,
    modelCalls: ordered.filter((step) => step.kind === 'model').length,
    toolCalls: ordered.filter((step) => step.kind === 'tool').length,
    failed: ordered.filter((step) => step.failed).length,
  };
}

/** Put every step right after the one that caused it, in the order they started. */
function nest(steps: Step[]): Step[] {
  const ids = new Set(steps.map((step) => step.id));
  const children = new Map<string, Step[]>();
  for (const step of [...steps].sort((a, b) => a.start - b.start || a.end - b.end)) {
    const parent = step.parent && step.parent !== step.id && ids.has(step.parent) ? step.parent : '';
    children.set(parent, [...(children.get(parent) ?? []), step]);
  }
  const ordered: Step[] = [];
  // Not recursive, and each group is taken only once, so a broken trace cannot hang it.
  const waiting = (children.get('') ?? []).map((step) => ({ step, depth: 0 })).reverse();
  children.delete('');
  while (waiting.length) {
    const { step, depth } = waiting.pop()!;
    ordered.push({ ...step, depth });
    // A tool belongs to the model call before it, which is not worth an indent.
    const inside = step.kind === 'tool' ? depth + 1 : depth;
    waiting.push(...(children.get(step.id) ?? []).map((child) => ({ step: child, depth: inside })).reverse());
    children.delete(step.id);
  }
  return ordered;
}

/**
 * Split a turn into model time, tool time, and neither. A model call does not count while
 * a tool under it or beside it runs: Grok records one call that lasts the whole turn, with
 * the tools beside it. A subagent's model calls are inside a tool, and do count.
 */
export function whereTimeWent(steps: Step[], start: number, end: number): Part[] {
  const changes = steps
    .flatMap((step) => {
      const from = Math.max(start, step.start);
      const to = Math.min(end, step.end);
      return to > from ? [{ at: from, step, by: 1 }, { at: to, step, by: -1 }] : [];
    })
    .sort((a, b) => a.at - b.at);
  const calls = new Set<Step>();
  let tools = 0;
  /** How many tools are running, by what they are under. */
  const busy = new Map<string | undefined, number>();
  const parts: Part[] = [];
  let since = start;
  const close = (at: number) => {
    const kind: Kind = [...calls].some((call) => !busy.get(call.id) && !busy.get(call.parent)) ? 'model' : tools ? 'tool' : 'other';
    const last = parts.at(-1);
    if (at > since) {
      if (last?.kind === kind) {
        last.end = at;
      } else {
        parts.push({ kind, start: since, end: at });
      }
    }
    since = at;
  };
  for (const { at, step, by } of changes) {
    close(at);
    if (step.kind === 'tool') {
      tools += by;
      busy.set(step.parent, (busy.get(step.parent) ?? 0) + by);
    } else if (by > 0) {
      calls.add(step);
    } else {
      calls.delete(step);
    }
  }
  close(end);
  return parts;
}

export function duration(ms: number): string {
  const seconds = Math.round(ms / 1000);
  if (ms < 999.5) {
    return `${Math.round(ms)} ms`;
  }
  if (ms < 9950) {
    return `${(ms / 1000).toFixed(1)} s`;
  }
  if (seconds < 60) {
    return `${seconds} s`;
  }
  const minutes = Math.round(seconds / 60);
  if (seconds < 3600 && minutes < 60) {
    return seconds % 60 ? `${Math.floor(seconds / 60)}m ${seconds % 60}s` : `${seconds / 60}m`;
  }
  if (minutes < 48 * 60) {
    return minutes % 60 ? `${Math.floor(minutes / 60)}h ${minutes % 60}m` : `${minutes / 60}h`;
  }
  return `${Math.round(minutes / 1440)} days`;
}

export function dollars(value: number): string {
  return value > 0 && value < 0.005 ? '<$0.01' : `$${value.toFixed(2)}`;
}

export function count(value: number): string {
  if (value < 1000) {
    return String(value);
  }
  return value < 999_500 ? `${(value / 1000).toFixed(value < 9950 ? 1 : 0)}K` : `${(value / 1e6).toFixed(1)}M`;
}

/** One-line preview with collapsed whitespace. */
export function snippet(text: string, maxLength = 120): string {
  const flat = text.replace(/\s+/g, ' ').trim();
  return flat.length <= maxLength ? flat : `${flat.slice(0, maxLength - 1).trimEnd()}…`;
}

const TOOL_PREVIEW_KEYS = ['command', 'cmd', 'file_path', 'filePath', 'path', 'pattern', 'query', 'url', 'prompt', 'description'];

/** Short hint for a tool's input arguments, for the collapsed step row. */
export function toolSummary(input?: string): string | undefined {
  if (!input) {
    return undefined;
  }
  try {
    const parsed = JSON.parse(input);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      const record = parsed as Record<string, unknown>;
      for (const key of TOOL_PREVIEW_KEYS) {
        const value = record[key];
        if (typeof value === 'string' && value.trim()) {
          return snippet(value, 80);
        }
      }
      for (const value of Object.values(record)) {
        if (typeof value === 'string' && value.trim()) {
          return snippet(value, 80);
        }
      }
    }
  } catch {
    // Plain text input.
  }
  return snippet(input, 80);
}

/** Pretty-print JSON objects and arrays; leave other text as it is. */
export function formatDetail(text: string): string {
  const trimmed = text.trim();
  if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
    try {
      return JSON.stringify(JSON.parse(trimmed), null, 2);
    } catch {
      // Truncated or non-JSON text.
    }
  }
  return text;
}
