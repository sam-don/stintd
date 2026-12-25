import { dateTimeFormat, type GrafanaTheme2, type PanelProps } from '@grafana/data';
import { getBackendSrv } from '@grafana/runtime';
import { useTheme2 } from '@grafana/ui';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  count, dollars, duration, formatDetail, readTrace, readTurns, snippet, toolSummary,
  type Kind, type OtlpTrace, type Part, type Step, type TurnDetail, type TurnInfo,
} from './model.ts';

export interface Options {
  newestFirst: boolean;
}

const AT_ONCE = 6;
/** Shorter breaks between turns are not worth a line. */
const BREAK_MS = 60_000;
const KINDS: Array<[Kind, string]> = [['model', 'Model'], ['tool', 'Tools'], ['other', 'Neither']];
const ORIGINS: Record<string, string> = { human: 'You', agent: 'Another agent', system: 'Automatic' };

const color = (kind: Kind, theme: GrafanaTheme2) =>
  ({ model: theme.isDark ? '#9887ef' : '#6a4ce2', tool: '#e24d8b', other: theme.isDark ? '#4a4d55' : '#c9ccd1' })[kind];

type Loaded = Record<string, TurnDetail | 'failed'>;

/** Load the trace of every turn, the newest first and a few at a time. */
function useDetails(turns: TurnInfo[], source: string): Loaded {
  const [loaded, setLoaded] = useState<Loaded>({});
  // What was loaded, so that a refresh only asks for turns that are new or have changed.
  const known = useRef(new Map<string, string>());
  useEffect(() => {
    let stopped = false;
    const version = (turn: TurnInfo) => `${source} ${turn.start} ${turn.end}`;
    const waiting = turns.filter((turn) => known.current.get(turn.traceId) !== version(turn));
    const work = async () => {
      for (let turn = waiting.pop(); turn && source && !stopped; turn = waiting.pop()) {
        let detail: TurnDetail | 'failed' = 'failed';
        try {
          const url = `/api/datasources/proxy/uid/${encodeURIComponent(source)}/api/traces/${turn.traceId}`;
          detail = readTrace((await getBackendSrv().get(url, undefined, undefined, { showErrorAlert: false })) as OtlpTrace, turn);
        } catch {
          // The turn says so.
        }
        if (stopped) {
          return;
        }
        if (detail !== 'failed') {
          known.current.set(turn.traceId, version(turn));
        }
        const { traceId } = turn;
        setLoaded((before) => ({ ...before, [traceId]: detail }));
      }
    };
    for (let n = 0; n < AT_ONCE; n++) {
      void work();
    }
    return () => {
      stopped = true;
    };
  }, [turns, source]);
  return loaded;
}

export function TimelinePanel({ data, width, height, options, timeZone, replaceVariables }: PanelProps<Options>) {
  const theme = useTheme2();
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const turns = useMemo(() => readTurns(data.series), [data.series]);
  const source = replaceVariables(data.request?.targets[0]?.datasource?.uid ?? '');
  const loaded = useDetails(turns, source);
  const muted = theme.colors.text.secondary;

  if (!turns.length) {
    return (
      <div style={{ padding: 16, color: muted }}>
        {data.state === 'Loading' ? 'Loading…' : 'No turns found. Check the session and the time range.'}
      </div>
    );
  }
  const newestFirst = options.newestFirst ?? true;
  const shown = newestFirst ? [...turns].reverse() : turns;
  // One scale for every turn, so that their bars can be compared.
  const longest = Math.max(...turns.map((turn) => turn.end - turn.start), 1);
  const day = (turn: TurnInfo) => dateTimeFormat(turn.start, { format: 'dddd D MMMM', timeZone });
  const allOpen = turns.every((turn) => open[turn.traceId]);
  const title = [...turns].reverse().reduce<string | undefined>((found, turn) => {
    if (found) {
      return found;
    }
    const detail = loaded[turn.traceId];
    return (detail && detail !== 'failed' ? detail.title : undefined) ?? turn.title;
  }, undefined);

  return (
    <div style={{ width, height, overflow: 'auto', fontSize: 13, fontVariantNumeric: 'tabular-nums' }}>
      <Summary title={title} turns={turns} loaded={loaded} theme={theme}>
        <button
          type="button"
          onClick={() => setOpen(allOpen ? {} : Object.fromEntries(turns.map((turn) => [turn.traceId, true])))}
          style={{ ...plain, padding: '2px 8px', border: `1px solid ${theme.colors.border.medium}`, borderRadius: 4 }}
        >
          {allOpen ? 'Close all' : 'Open all'}
        </button>
      </Summary>
      {shown.map((turn, n) => {
        const next = shown[n + 1];
        const [earlier, later] = newestFirst ? [next, turn] : [turn, next];
        const idle = earlier && later ? later.start - earlier.end : 0;
        return (
          <React.Fragment key={turn.traceId}>
            {(n === 0 || day(shown[n - 1]) !== day(turn)) && (
              <div style={{ padding: '10px 0 4px 72px', color: muted, fontWeight: 500 }}>{day(turn)}</div>
            )}
            <Turn
              turn={turn}
              detail={loaded[turn.traceId]}
              share={(turn.end - turn.start) / longest}
              time={dateTimeFormat(turn.start, { format: 'HH:mm', timeZone })}
              isOpen={!!open[turn.traceId]}
              onToggle={() => setOpen((before) => ({ ...before, [turn.traceId]: !before[turn.traceId] }))}
              theme={theme}
            />
            {idle >= BREAK_MS && (
              <Row theme={theme} line="dashed">
                <div style={{ padding: '4px 0', color: muted, fontSize: 12 }}>{duration(idle)} between turns</div>
              </Row>
            )}
          </React.Fragment>
        );
      })}
    </div>
  );
}

const plain: React.CSSProperties = { background: 'none', border: 0, color: 'inherit', font: 'inherit', textAlign: 'left', cursor: 'pointer' };

function Row({ theme, time, dot, line = 'solid', children }: {
  theme: GrafanaTheme2; time?: string; dot?: boolean; line?: 'solid' | 'dashed'; children: React.ReactNode;
}) {
  return (
    <div style={{ display: 'flex' }}>
      <div style={{ width: 48, paddingTop: 6, textAlign: 'right', color: theme.colors.text.secondary, flexShrink: 0 }}>{time}</div>
      <div style={{ width: 24, position: 'relative', flexShrink: 0 }}>
        <div style={{ position: 'absolute', left: 11, top: 0, bottom: 0, borderLeft: `2px ${line} ${theme.colors.border.medium}` }} />
        {dot && (
          <div
            style={{
              position: 'absolute', left: 7, top: 10, width: 10, height: 10, borderRadius: 5,
              background: theme.colors.text.secondary, boxShadow: `0 0 0 2px ${theme.colors.background.primary}`,
            }}
          />
        )}
      </div>
      <div style={{ flex: 1, minWidth: 0 }}>{children}</div>
    </div>
  );
}

function Summary({ title, turns, loaded, theme, children }: {
  title?: string; turns: TurnInfo[]; loaded: Loaded; theme: GrafanaTheme2; children: React.ReactNode;
}) {
  const details = turns.map((turn) => loaded[turn.traceId]).filter((detail) => detail !== undefined);
  const good = details.filter((detail) => detail !== 'failed');
  const total = (get: (detail: TurnDetail) => number) => good.reduce((sum, detail) => sum + get(detail), 0);
  const worked = total((detail) => detail.spent.model + detail.spent.tool + detail.spent.other);
  const missing = turns.length - details.length;
  return (
    <div
      style={{
        position: 'sticky', top: 0, zIndex: 1, padding: '4px 8px 8px',
        background: theme.colors.background.primary, borderBottom: `1px solid ${theme.colors.border.weak}`,
      }}
    >
      {title && (
        <div
          title={title}
          style={{ fontSize: 15, fontWeight: 600, marginBottom: 4, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
        >
          {title}
        </div>
      )}
      <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '4px 20px' }}>
        <strong>{turns.length === 1 ? '1 turn' : `${turns.length} turns`}, {duration(worked)} of work</strong>
        {KINDS.map(([kind, name]) => (
          <span key={kind} title={kind === 'other' ? 'No model or tool was running' : undefined}>
            <span style={{ display: 'inline-block', width: 10, height: 10, borderRadius: 2, marginRight: 6, background: color(kind, theme) }} />
            {name} {worked ? Math.round((total((detail) => detail.spent[kind]) / worked) * 100) : 0}%
          </span>
        ))}
        <span style={{ color: theme.colors.text.secondary }}>
          {missing ? `Loading ${missing} more…` : details.length > good.length ? `${details.length - good.length} could not be loaded` : ''}
        </span>
        <span style={{ marginLeft: 'auto' }}>{children}</span>
      </div>
    </div>
  );
}

function Turn({ turn, detail, share, time, isOpen, onToggle, theme }: {
  turn: TurnInfo; detail?: TurnDetail | 'failed'; share: number; time: string; isOpen: boolean; onToggle: () => void; theme: GrafanaTheme2;
}) {
  const ready = detail && detail !== 'failed' ? detail : undefined;
  const bad = turn.outcome === 'error' || turn.outcome === 'interrupted';
  return (
    <Row theme={theme} time={time} dot>
      <button
        type="button"
        aria-expanded={isOpen}
        onClick={onToggle}
        style={{ ...plain, display: 'block', width: '100%', padding: '4px 8px 6px', borderRadius: 4, background: isOpen ? theme.colors.action.hover : 'none' }}
      >
        <span style={{ display: 'flex', flexWrap: 'wrap', gap: '0 14px', marginBottom: ready?.prompt && !isOpen ? 3 : 5 }}>
          <strong style={{ fontWeight: 500 }}>{ORIGINS[turn.origin ?? ''] ?? 'Turn'}</strong>
          <span>{duration(turn.end - turn.start)}</span>
          {bad && <span style={{ color: theme.colors.error.text }}>{turn.outcome === 'error' ? '✕ ended with an error' : '✕ interrupted'}</span>}
          {ready && <Facts detail={ready} theme={theme} />}
          {detail === 'failed' && <span style={{ color: theme.colors.error.text }}>could not load its trace</span>}
        </span>
        {ready?.prompt && !isOpen && (
          <span
            style={{
              display: 'block', marginBottom: 5, color: theme.colors.text.primary,
              overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
            }}
          >
            {snippet(ready.prompt, 160)}
          </span>
        )}
        <span style={{ display: 'flex', width: `${share * 100}%`, minWidth: 3, height: 10, gap: 0, borderRadius: 2, overflow: 'hidden', background: color('other', theme) }}>
          {ready && <Bar parts={ready.parts} theme={theme} />}
        </span>
      </button>
      {isOpen && ready && (
        <>
          {ready.prompt && <ContentBox label="Prompt" text={ready.prompt} theme={theme} />}
          <Steps steps={ready.steps} turn={turn} theme={theme} />
        </>
      )}
    </Row>
  );
}

function Facts({ detail, theme }: { detail: TurnDetail; theme: GrafanaTheme2 }) {
  const facts = [
    detail.cost !== undefined && `${detail.costIsPartial ? 'over ' : ''}${dollars(detail.cost)}`,
    detail.modelCalls > 0 && (detail.modelCalls === 1 ? '1 model call' : `${detail.modelCalls} model calls`),
    detail.toolCalls > 0 && (detail.toolCalls === 1 ? '1 tool call' : `${detail.toolCalls} tool calls`),
    detail.outputTokens !== undefined && `${count(detail.outputTokens)} tokens out`,
  ].filter(Boolean);
  return (
    <>
      <span style={{ color: theme.colors.text.secondary }}>{facts.join(' · ')}</span>
      {detail.failed > 0 && <span style={{ color: theme.colors.error.text }}>✕ {detail.failed} failed</span>}
    </>
  );
}

function Bar({ parts, theme }: { parts: Part[]; theme: GrafanaTheme2 }) {
  const names = Object.fromEntries(KINDS);
  return (
    <>
      {parts.map((part) => (
        <span
          key={part.start}
          title={`${names[part.kind]}, ${duration(part.end - part.start)}`}
          style={{ flex: `${part.end - part.start} 0 0`, background: color(part.kind, theme) }}
        />
      ))}
    </>
  );
}

function ContentBox({ label, text, mono = false, error = false, indent = 0, theme }: {
  label: string; text: string; mono?: boolean; error?: boolean; indent?: number; theme: GrafanaTheme2;
}) {
  return (
    <div style={{ margin: `4px 8px 6px ${8 + indent}px`, padding: '6px 8px', borderRadius: 4,
                  background: theme.colors.background.secondary,
                  borderLeft: `2px solid ${error ? theme.colors.error.text : theme.colors.border.medium}` }}>
      <div style={{ fontSize: 11, fontWeight: 500, color: error ? theme.colors.error.text : theme.colors.text.secondary, marginBottom: 3 }}>
        {label}
      </div>
      <div
        style={{
          whiteSpace: 'pre-wrap', wordBreak: 'break-word', maxHeight: 280, overflow: 'auto', fontSize: 12,
          fontFamily: mono ? theme.typography.fontFamilyMonospace : undefined,
        }}
      >
        {text}
      </div>
    </div>
  );
}

function Steps({ steps, turn, theme }: { steps: Step[]; turn: TurnInfo; theme: GrafanaTheme2 }) {
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const whole = Math.max(turn.end - turn.start, 1);
  const muted = theme.colors.text.secondary;
  if (!steps.length) {
    return <div style={{ padding: 8, color: muted }}>No model or tool calls.</div>;
  }
  return (
    <div style={{ padding: '4px 8px 12px', fontSize: 12 }}>
      {steps.map((step) => {
        const left = Math.min(Math.max((step.start - turn.start) / whole, 0), 1) * 100;
        const right = Math.min(Math.max((step.end - turn.start) / whole, 0), 1) * 100;
        const hasDetail = Boolean(step.output || step.input || step.result);
        const expanded = !!open[step.id];
        const preview = step.kind === 'tool' ? toolSummary(step.input) : step.output ? snippet(step.output, 60) : undefined;
        const indent = step.depth * 14 + (step.kind === 'tool' ? 14 : 0);
        const row = (
          <>
            <span
              title={preview ? `${step.name} — ${preview}` : step.name}
              style={{
                width: '34%', maxWidth: 320, flexShrink: 0, paddingLeft: indent,
                overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
              }}
            >
              {hasDetail && (
                <span style={{ display: 'inline-block', width: 12, color: muted }}>{expanded ? '▾' : '▸'}</span>
              )}
              <span style={{ fontFamily: step.kind === 'tool' ? theme.typography.fontFamilyMonospace : undefined }}>
                {step.name}
              </span>
              {preview && (
                <span style={{ color: muted, marginLeft: 6 }}>{preview}</span>
              )}
            </span>
            <span style={{ position: 'relative', flex: 1, height: 8, background: theme.colors.background.secondary, borderRadius: 2 }}>
              <span
                style={{
                  position: 'absolute', left: `min(${left}%, calc(100% - 2px))`, width: `${right - left}%`, minWidth: 2, height: 8,
                  borderRadius: 2, background: color(step.kind, theme),
                }}
              />
            </span>
            <span style={{ width: 62, flexShrink: 0, textAlign: 'right' }}>{duration(step.end - step.start)}</span>
            <span style={{ width: 118, flexShrink: 0, color: step.failed ? theme.colors.error.text : muted, whiteSpace: 'nowrap' }}>
              {step.failed
                ? '✕ failed'
                : [step.outputTokens !== undefined && `${count(step.outputTokens)} out`, step.cost !== undefined && dollars(step.cost)]
                    .filter(Boolean)
                    .join(' · ')}
            </span>
          </>
        );
        return (
          <div key={step.id}>
            {hasDetail ? (
              <button
                type="button"
                aria-expanded={expanded}
                onClick={() => setOpen((before) => ({ ...before, [step.id]: !before[step.id] }))}
                style={{
                  ...plain, display: 'flex', alignItems: 'center', gap: 8, width: '100%', height: 22, borderRadius: 3,
                  background: expanded ? theme.colors.action.hover : 'none',
                }}
              >
                {row}
              </button>
            ) : (
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, height: 22 }}>{row}</div>
            )}
            {expanded && (
              <div style={{ paddingBottom: 4 }}>
                {step.output && <ContentBox label="Reply" text={step.output} indent={indent} theme={theme} />}
                {step.input && <ContentBox label="Input" text={formatDetail(step.input)} mono indent={indent} theme={theme} />}
                {step.result && (
                  <ContentBox
                    label={step.failed ? 'Error' : 'Result'}
                    text={formatDetail(step.result)}
                    mono
                    error={step.failed}
                    indent={indent}
                    theme={theme}
                  />
                )}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
