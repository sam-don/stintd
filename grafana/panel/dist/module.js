define(["react","@grafana/data","@grafana/runtime","@grafana/ui"], function (shared0, shared1, shared2, shared3) {
var given = { "react": shared0, "@grafana/data": shared1, "@grafana/runtime": shared2, "@grafana/ui": shared3 };
var require = function (id) { return given[id]; };
var module = { exports: {} }, exports = module.exports;
"use strict";
var __create = Object.create;
var __defProp = Object.defineProperty;
var __getOwnPropDesc = Object.getOwnPropertyDescriptor;
var __getOwnPropNames = Object.getOwnPropertyNames;
var __getProtoOf = Object.getPrototypeOf;
var __hasOwnProp = Object.prototype.hasOwnProperty;
var __export = (target, all) => {
  for (var name in all)
    __defProp(target, name, { get: all[name], enumerable: true });
};
var __copyProps = (to, from, except, desc) => {
  if (from && typeof from === "object" || typeof from === "function") {
    for (let key of __getOwnPropNames(from))
      if (!__hasOwnProp.call(to, key) && key !== except)
        __defProp(to, key, { get: () => from[key], enumerable: !(desc = __getOwnPropDesc(from, key)) || desc.enumerable });
  }
  return to;
};
var __toESM = (mod, isNodeMode, target) => (target = mod != null ? __create(__getProtoOf(mod)) : {}, __copyProps(
  // If the importer is in node compatibility mode or this is not an ESM
  // file that has been converted to a CommonJS file using a Babel-
  // compatible transform (i.e. "__esModule" has not been set), then set
  // "default" to the CommonJS "module.exports" for node compatibility.
  isNodeMode || !mod || !mod.__esModule ? __defProp(target, "default", { value: mod, enumerable: true }) : target,
  mod
));
var __toCommonJS = (mod) => __copyProps(__defProp({}, "__esModule", { value: true }), mod);

// src/module.ts
var module_exports = {};
__export(module_exports, {
  plugin: () => plugin
});
module.exports = __toCommonJS(module_exports);
var import_data2 = require("@grafana/data");

// src/TimelinePanel.tsx
var import_data = require("@grafana/data");
var import_runtime = require("@grafana/runtime");
var import_ui = require("@grafana/ui");
var import_react = __toESM(require("react"), 1);

// src/model.ts
var milliseconds = (nanoseconds) => Number(nanoseconds ?? 0) / 1e6;
function readTurns(frames) {
  const turns = /* @__PURE__ */ new Map();
  for (const frame of frames) {
    const column = (name) => frame.fields.find((field) => field.name === name)?.values;
    const ids = column("traceIdHidden");
    const starts = column("time");
    const durations = column("duration");
    if (!ids || !starts || !durations) {
      continue;
    }
    const text = (name, row) => {
      const value = column(name)?.[row];
      return typeof value === "string" && value && value !== "nil" ? value : void 0;
    };
    for (let row = 0; row < frame.length; row++) {
      const traceId = String(ids[row] ?? "");
      const start = Number(starts[row]);
      const end = start + Number(durations[row]) / 1e6;
      if (!/^[0-9a-f]{1,32}$/i.test(traceId) || !Number.isFinite(end)) {
        continue;
      }
      turns.set(traceId, {
        traceId,
        start,
        end,
        origin: text("stintd.turn.origin", row),
        outcome: text("stintd.turn.outcome", row),
        title: text("stintd.session.title", row)
      });
    }
  }
  return [...turns.values()].sort((a, b) => a.start - b.start);
}
function readMessagesText(raw) {
  if (typeof raw !== "string" || !raw) {
    return void 0;
  }
  try {
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      const texts = [];
      for (const message of parsed) {
        const parts = message && typeof message === "object" ? message.parts : void 0;
        if (!Array.isArray(parts)) {
          continue;
        }
        for (const part of parts) {
          if (part && typeof part === "object") {
            const p = part;
            if (p.type === "text" && typeof p.content === "string" && p.content) {
              texts.push(p.content);
            } else if (p.type === "text" && typeof p.text === "string" && p.text) {
              texts.push(p.text);
            }
          }
        }
      }
      return texts.length ? texts.join("\n\n") : void 0;
    }
  } catch {
    const texts = [...raw.matchAll(/"type":"text","content":"((?:[^"\\]|\\u[0-9a-fA-F]{4}|\\[^u])*)/g)].map((found) => JSON.parse(`"${found[1]}"`)).filter(Boolean);
    if (raw.startsWith('[{"role":') && texts.length) {
      return `${texts.join("\n\n")}
… [cut short by Tempo]`;
    }
  }
  return raw;
}
function readTrace(trace, turn) {
  const steps = /* @__PURE__ */ new Map();
  let cost;
  let outputTokens;
  let costIsPartial = false;
  let title;
  let prompt;
  for (const group of trace.batches ?? trace.resourceSpans ?? []) {
    for (const span of (group.scopeSpans ?? []).flatMap((scope) => scope.spans ?? [])) {
      const attributes = new Map(
        (span.attributes ?? []).map(({ key, value }) => [key, Object.values(value ?? {})[0]])
      );
      const operation = attributes.get("gen_ai.operation.name");
      const text = (key) => {
        const value = attributes.get(key);
        return typeof value === "string" && value ? value : void 0;
      };
      if (operation === "invoke_agent") {
        title ??= text("stintd.session.title");
        prompt ??= readMessagesText(attributes.get("gen_ai.input.messages"));
        continue;
      }
      if (!span.spanId || operation !== "chat" && operation !== "execute_tool") {
        continue;
      }
      const number = (key) => attributes.has(key) ? Number(attributes.get(key)) : void 0;
      const isModel = operation === "chat";
      const start = milliseconds(span.startTimeUnixNano);
      const step = {
        id: span.spanId,
        parent: span.parentSpanId,
        kind: isModel ? "model" : "tool",
        name: String(attributes.get(isModel ? "gen_ai.request.model" : "gen_ai.tool.name") ?? (isModel ? "unknown model" : "unknown tool")),
        depth: 0,
        start,
        end: Math.max(start, milliseconds(span.endTimeUnixNano)),
        failed: span.status?.code === 2 || span.status?.code === "STATUS_CODE_ERROR",
        outputTokens: isModel ? number("gen_ai.usage.output_tokens") : void 0,
        cost: isModel ? number("stintd.cost.usd") : void 0,
        output: isModel ? readMessagesText(attributes.get("gen_ai.output.messages")) : void 0,
        input: !isModel ? text("gen_ai.tool.call.arguments") : void 0,
        result: !isModel ? text("gen_ai.tool.call.result") : void 0
      };
      if (steps.has(step.id)) {
        continue;
      }
      steps.set(step.id, step);
      if (isModel) {
        costIsPartial ||= step.cost === void 0;
        cost = step.cost === void 0 ? cost : (cost ?? 0) + step.cost;
        outputTokens = step.outputTokens === void 0 ? outputTokens : (outputTokens ?? 0) + step.outputTokens;
      }
    }
  }
  const ordered = nest([...steps.values()]);
  const parts = whereTimeWent(ordered, turn.start, turn.end);
  const spent = { model: 0, tool: 0, other: 0 };
  for (const part of parts) {
    spent[part.kind] += part.end - part.start;
  }
  return {
    steps: ordered,
    parts,
    spent,
    cost,
    outputTokens,
    title,
    prompt,
    costIsPartial: cost !== void 0 && costIsPartial,
    modelCalls: ordered.filter((step) => step.kind === "model").length,
    toolCalls: ordered.filter((step) => step.kind === "tool").length,
    failed: ordered.filter((step) => step.failed).length
  };
}
function nest(steps) {
  const ids = new Set(steps.map((step) => step.id));
  const children = /* @__PURE__ */ new Map();
  for (const step of [...steps].sort((a, b) => a.start - b.start || a.end - b.end)) {
    const parent = step.parent && step.parent !== step.id && ids.has(step.parent) ? step.parent : "";
    children.set(parent, [...children.get(parent) ?? [], step]);
  }
  const ordered = [];
  const waiting = (children.get("") ?? []).map((step) => ({ step, depth: 0 })).reverse();
  children.delete("");
  while (waiting.length) {
    const { step, depth } = waiting.pop();
    ordered.push({ ...step, depth });
    const inside = step.kind === "tool" ? depth + 1 : depth;
    waiting.push(...(children.get(step.id) ?? []).map((child) => ({ step: child, depth: inside })).reverse());
    children.delete(step.id);
  }
  return ordered;
}
function whereTimeWent(steps, start, end) {
  const changes = steps.flatMap((step) => {
    const from = Math.max(start, step.start);
    const to = Math.min(end, step.end);
    return to > from ? [{ at: from, step, by: 1 }, { at: to, step, by: -1 }] : [];
  }).sort((a, b) => a.at - b.at);
  const calls = /* @__PURE__ */ new Set();
  let tools = 0;
  const busy = /* @__PURE__ */ new Map();
  const parts = [];
  let since = start;
  const close = (at) => {
    const kind = [...calls].some((call) => !busy.get(call.id) && !busy.get(call.parent)) ? "model" : tools ? "tool" : "other";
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
    if (step.kind === "tool") {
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
function duration(ms) {
  const seconds = Math.round(ms / 1e3);
  if (ms < 999.5) {
    return `${Math.round(ms)} ms`;
  }
  if (ms < 9950) {
    return `${(ms / 1e3).toFixed(1)} s`;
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
function dollars(value) {
  return value > 0 && value < 5e-3 ? "<$0.01" : `$${value.toFixed(2)}`;
}
function count(value) {
  if (value < 1e3) {
    return String(value);
  }
  return value < 999500 ? `${(value / 1e3).toFixed(value < 9950 ? 1 : 0)}K` : `${(value / 1e6).toFixed(1)}M`;
}
function snippet(text, maxLength = 120) {
  const flat = text.replace(/\s+/g, " ").trim();
  return flat.length <= maxLength ? flat : `${flat.slice(0, maxLength - 1).trimEnd()}…`;
}
var TOOL_PREVIEW_KEYS = ["command", "cmd", "file_path", "filePath", "path", "pattern", "query", "url", "prompt", "description"];
function toolSummary(input) {
  if (!input) {
    return void 0;
  }
  try {
    const parsed = JSON.parse(input);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const record = parsed;
      for (const key of TOOL_PREVIEW_KEYS) {
        const value = record[key];
        if (typeof value === "string" && value.trim()) {
          return snippet(value, 80);
        }
      }
      for (const value of Object.values(record)) {
        if (typeof value === "string" && value.trim()) {
          return snippet(value, 80);
        }
      }
    }
  } catch {
  }
  return snippet(input, 80);
}
function formatDetail(text) {
  const trimmed = text.trim();
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    try {
      return JSON.stringify(JSON.parse(trimmed), null, 2);
    } catch {
    }
  }
  return text;
}

// src/TimelinePanel.tsx
var AT_ONCE = 6;
var BREAK_MS = 6e4;
var KINDS = [["model", "Model"], ["tool", "Tools"], ["other", "Neither"]];
var ORIGINS = { human: "You", agent: "Another agent", system: "Automatic" };
var color = (kind, theme) => ({ model: theme.isDark ? "#9887ef" : "#6a4ce2", tool: "#e24d8b", other: theme.isDark ? "#4a4d55" : "#c9ccd1" })[kind];
function useDetails(turns, source) {
  const [loaded, setLoaded] = (0, import_react.useState)({});
  const known = (0, import_react.useRef)(/* @__PURE__ */ new Map());
  (0, import_react.useEffect)(() => {
    let stopped = false;
    const version = (turn) => `${source} ${turn.start} ${turn.end}`;
    const waiting = turns.filter((turn) => known.current.get(turn.traceId) !== version(turn));
    const work = async () => {
      for (let turn = waiting.pop(); turn && source && !stopped; turn = waiting.pop()) {
        let detail = "failed";
        try {
          const url = `/api/datasources/proxy/uid/${encodeURIComponent(source)}/api/traces/${turn.traceId}`;
          detail = readTrace(await (0, import_runtime.getBackendSrv)().get(url, void 0, void 0, { showErrorAlert: false }), turn);
        } catch {
        }
        if (stopped) {
          return;
        }
        if (detail !== "failed") {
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
function TimelinePanel({ data, width, height, options, timeZone, replaceVariables }) {
  const theme = (0, import_ui.useTheme2)();
  const [open, setOpen] = (0, import_react.useState)({});
  const turns = (0, import_react.useMemo)(() => readTurns(data.series), [data.series]);
  const source = replaceVariables(data.request?.targets[0]?.datasource?.uid ?? "");
  const loaded = useDetails(turns, source);
  const muted = theme.colors.text.secondary;
  if (!turns.length) {
    return /* @__PURE__ */ import_react.default.createElement("div", { style: { padding: 16, color: muted } }, data.state === "Loading" ? "Loading…" : "No turns found. Check the session and the time range.");
  }
  const newestFirst = options.newestFirst ?? true;
  const shown = newestFirst ? [...turns].reverse() : turns;
  const longest = Math.max(...turns.map((turn) => turn.end - turn.start), 1);
  const day = (turn) => (0, import_data.dateTimeFormat)(turn.start, { format: "dddd D MMMM", timeZone });
  const allOpen = turns.every((turn) => open[turn.traceId]);
  const title = [...turns].reverse().reduce((found, turn) => {
    if (found) {
      return found;
    }
    const detail = loaded[turn.traceId];
    return (detail && detail !== "failed" ? detail.title : void 0) ?? turn.title;
  }, void 0);
  return /* @__PURE__ */ import_react.default.createElement("div", { style: { width, height, overflow: "auto", fontSize: 13, fontVariantNumeric: "tabular-nums" } }, /* @__PURE__ */ import_react.default.createElement(Summary, { title, turns, loaded, theme }, /* @__PURE__ */ import_react.default.createElement(
    "button",
    {
      type: "button",
      onClick: () => setOpen(allOpen ? {} : Object.fromEntries(turns.map((turn) => [turn.traceId, true]))),
      style: { ...plain, padding: "2px 8px", border: `1px solid ${theme.colors.border.medium}`, borderRadius: 4 }
    },
    allOpen ? "Close all" : "Open all"
  )), shown.map((turn, n) => {
    const next = shown[n + 1];
    const [earlier, later] = newestFirst ? [next, turn] : [turn, next];
    const idle = earlier && later ? later.start - earlier.end : 0;
    return /* @__PURE__ */ import_react.default.createElement(import_react.default.Fragment, { key: turn.traceId }, (n === 0 || day(shown[n - 1]) !== day(turn)) && /* @__PURE__ */ import_react.default.createElement("div", { style: { padding: "10px 0 4px 72px", color: muted, fontWeight: 500 } }, day(turn)), /* @__PURE__ */ import_react.default.createElement(
      Turn,
      {
        turn,
        detail: loaded[turn.traceId],
        share: (turn.end - turn.start) / longest,
        time: (0, import_data.dateTimeFormat)(turn.start, { format: "HH:mm", timeZone }),
        isOpen: !!open[turn.traceId],
        onToggle: () => setOpen((before) => ({ ...before, [turn.traceId]: !before[turn.traceId] })),
        theme
      }
    ), idle >= BREAK_MS && /* @__PURE__ */ import_react.default.createElement(Row, { theme, line: "dashed" }, /* @__PURE__ */ import_react.default.createElement("div", { style: { padding: "4px 0", color: muted, fontSize: 12 } }, duration(idle), " between turns")));
  }));
}
var plain = { background: "none", border: 0, color: "inherit", font: "inherit", textAlign: "left", cursor: "pointer" };
function Row({ theme, time, dot, line = "solid", children }) {
  return /* @__PURE__ */ import_react.default.createElement("div", { style: { display: "flex" } }, /* @__PURE__ */ import_react.default.createElement("div", { style: { width: 48, paddingTop: 6, textAlign: "right", color: theme.colors.text.secondary, flexShrink: 0 } }, time), /* @__PURE__ */ import_react.default.createElement("div", { style: { width: 24, position: "relative", flexShrink: 0 } }, /* @__PURE__ */ import_react.default.createElement("div", { style: { position: "absolute", left: 11, top: 0, bottom: 0, borderLeft: `2px ${line} ${theme.colors.border.medium}` } }), dot && /* @__PURE__ */ import_react.default.createElement(
    "div",
    {
      style: {
        position: "absolute",
        left: 7,
        top: 10,
        width: 10,
        height: 10,
        borderRadius: 5,
        background: theme.colors.text.secondary,
        boxShadow: `0 0 0 2px ${theme.colors.background.primary}`
      }
    }
  )), /* @__PURE__ */ import_react.default.createElement("div", { style: { flex: 1, minWidth: 0 } }, children));
}
function Summary({ title, turns, loaded, theme, children }) {
  const details = turns.map((turn) => loaded[turn.traceId]).filter((detail) => detail !== void 0);
  const good = details.filter((detail) => detail !== "failed");
  const total = (get) => good.reduce((sum, detail) => sum + get(detail), 0);
  const worked = total((detail) => detail.spent.model + detail.spent.tool + detail.spent.other);
  const missing = turns.length - details.length;
  return /* @__PURE__ */ import_react.default.createElement(
    "div",
    {
      style: {
        position: "sticky",
        top: 0,
        zIndex: 1,
        padding: "4px 8px 8px",
        background: theme.colors.background.primary,
        borderBottom: `1px solid ${theme.colors.border.weak}`
      }
    },
    title && /* @__PURE__ */ import_react.default.createElement(
      "div",
      {
        title,
        style: { fontSize: 15, fontWeight: 600, marginBottom: 4, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }
      },
      title
    ),
    /* @__PURE__ */ import_react.default.createElement("div", { style: { display: "flex", flexWrap: "wrap", alignItems: "center", gap: "4px 20px" } }, /* @__PURE__ */ import_react.default.createElement("strong", null, turns.length === 1 ? "1 turn" : `${turns.length} turns`, ", ", duration(worked), " of work"), KINDS.map(([kind, name]) => /* @__PURE__ */ import_react.default.createElement("span", { key: kind, title: kind === "other" ? "No model or tool was running" : void 0 }, /* @__PURE__ */ import_react.default.createElement("span", { style: { display: "inline-block", width: 10, height: 10, borderRadius: 2, marginRight: 6, background: color(kind, theme) } }), name, " ", worked ? Math.round(total((detail) => detail.spent[kind]) / worked * 100) : 0, "%")), /* @__PURE__ */ import_react.default.createElement("span", { style: { color: theme.colors.text.secondary } }, missing ? `Loading ${missing} more…` : details.length > good.length ? `${details.length - good.length} could not be loaded` : ""), /* @__PURE__ */ import_react.default.createElement("span", { style: { marginLeft: "auto" } }, children))
  );
}
function Turn({ turn, detail, share, time, isOpen, onToggle, theme }) {
  const ready = detail && detail !== "failed" ? detail : void 0;
  const bad = turn.outcome === "error" || turn.outcome === "interrupted";
  return /* @__PURE__ */ import_react.default.createElement(Row, { theme, time, dot: true }, /* @__PURE__ */ import_react.default.createElement(
    "button",
    {
      type: "button",
      "aria-expanded": isOpen,
      onClick: onToggle,
      style: { ...plain, display: "block", width: "100%", padding: "4px 8px 6px", borderRadius: 4, background: isOpen ? theme.colors.action.hover : "none" }
    },
    /* @__PURE__ */ import_react.default.createElement("span", { style: { display: "flex", flexWrap: "wrap", gap: "0 14px", marginBottom: ready?.prompt && !isOpen ? 3 : 5 } }, /* @__PURE__ */ import_react.default.createElement("strong", { style: { fontWeight: 500 } }, ORIGINS[turn.origin ?? ""] ?? "Turn"), /* @__PURE__ */ import_react.default.createElement("span", null, duration(turn.end - turn.start)), bad && /* @__PURE__ */ import_react.default.createElement("span", { style: { color: theme.colors.error.text } }, turn.outcome === "error" ? "✕ ended with an error" : "✕ interrupted"), ready && /* @__PURE__ */ import_react.default.createElement(Facts, { detail: ready, theme }), detail === "failed" && /* @__PURE__ */ import_react.default.createElement("span", { style: { color: theme.colors.error.text } }, "could not load its trace")),
    ready?.prompt && !isOpen && /* @__PURE__ */ import_react.default.createElement(
      "span",
      {
        style: {
          display: "block",
          marginBottom: 5,
          color: theme.colors.text.primary,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap"
        }
      },
      snippet(ready.prompt, 160)
    ),
    /* @__PURE__ */ import_react.default.createElement("span", { style: { display: "flex", width: `${share * 100}%`, minWidth: 3, height: 10, gap: 0, borderRadius: 2, overflow: "hidden", background: color("other", theme) } }, ready && /* @__PURE__ */ import_react.default.createElement(Bar, { parts: ready.parts, theme }))
  ), isOpen && ready && /* @__PURE__ */ import_react.default.createElement(import_react.default.Fragment, null, ready.prompt && /* @__PURE__ */ import_react.default.createElement(ContentBox, { label: "Prompt", text: ready.prompt, theme }), /* @__PURE__ */ import_react.default.createElement(Steps, { steps: ready.steps, turn, theme })));
}
function Facts({ detail, theme }) {
  const facts = [
    detail.cost !== void 0 && `${detail.costIsPartial ? "over " : ""}${dollars(detail.cost)}`,
    detail.modelCalls > 0 && (detail.modelCalls === 1 ? "1 model call" : `${detail.modelCalls} model calls`),
    detail.toolCalls > 0 && (detail.toolCalls === 1 ? "1 tool call" : `${detail.toolCalls} tool calls`),
    detail.outputTokens !== void 0 && `${count(detail.outputTokens)} tokens out`
  ].filter(Boolean);
  return /* @__PURE__ */ import_react.default.createElement(import_react.default.Fragment, null, /* @__PURE__ */ import_react.default.createElement("span", { style: { color: theme.colors.text.secondary } }, facts.join(" · ")), detail.failed > 0 && /* @__PURE__ */ import_react.default.createElement("span", { style: { color: theme.colors.error.text } }, "✕ ", detail.failed, " failed"));
}
function Bar({ parts, theme }) {
  const names = Object.fromEntries(KINDS);
  return /* @__PURE__ */ import_react.default.createElement(import_react.default.Fragment, null, parts.map((part) => /* @__PURE__ */ import_react.default.createElement(
    "span",
    {
      key: part.start,
      title: `${names[part.kind]}, ${duration(part.end - part.start)}`,
      style: { flex: `${part.end - part.start} 0 0`, background: color(part.kind, theme) }
    }
  )));
}
function ContentBox({ label, text, mono = false, error = false, indent = 0, theme }) {
  return /* @__PURE__ */ import_react.default.createElement("div", { style: {
    margin: `4px 8px 6px ${8 + indent}px`,
    padding: "6px 8px",
    borderRadius: 4,
    background: theme.colors.background.secondary,
    borderLeft: `2px solid ${error ? theme.colors.error.text : theme.colors.border.medium}`
  } }, /* @__PURE__ */ import_react.default.createElement("div", { style: { fontSize: 11, fontWeight: 500, color: error ? theme.colors.error.text : theme.colors.text.secondary, marginBottom: 3 } }, label), /* @__PURE__ */ import_react.default.createElement(
    "div",
    {
      style: {
        whiteSpace: "pre-wrap",
        wordBreak: "break-word",
        maxHeight: 280,
        overflow: "auto",
        fontSize: 12,
        fontFamily: mono ? theme.typography.fontFamilyMonospace : void 0
      }
    },
    text
  ));
}
function Steps({ steps, turn, theme }) {
  const [open, setOpen] = (0, import_react.useState)({});
  const whole = Math.max(turn.end - turn.start, 1);
  const muted = theme.colors.text.secondary;
  if (!steps.length) {
    return /* @__PURE__ */ import_react.default.createElement("div", { style: { padding: 8, color: muted } }, "No model or tool calls.");
  }
  return /* @__PURE__ */ import_react.default.createElement("div", { style: { padding: "4px 8px 12px", fontSize: 12 } }, steps.map((step) => {
    const left = Math.min(Math.max((step.start - turn.start) / whole, 0), 1) * 100;
    const right = Math.min(Math.max((step.end - turn.start) / whole, 0), 1) * 100;
    const hasDetail = Boolean(step.output || step.input || step.result);
    const expanded = !!open[step.id];
    const preview = step.kind === "tool" ? toolSummary(step.input) : step.output ? snippet(step.output, 60) : void 0;
    const indent = step.depth * 14 + (step.kind === "tool" ? 14 : 0);
    const row = /* @__PURE__ */ import_react.default.createElement(import_react.default.Fragment, null, /* @__PURE__ */ import_react.default.createElement(
      "span",
      {
        title: preview ? `${step.name} — ${preview}` : step.name,
        style: {
          width: "34%",
          maxWidth: 320,
          flexShrink: 0,
          paddingLeft: indent,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap"
        }
      },
      hasDetail && /* @__PURE__ */ import_react.default.createElement("span", { style: { display: "inline-block", width: 12, color: muted } }, expanded ? "▾" : "▸"),
      /* @__PURE__ */ import_react.default.createElement("span", { style: { fontFamily: step.kind === "tool" ? theme.typography.fontFamilyMonospace : void 0 } }, step.name),
      preview && /* @__PURE__ */ import_react.default.createElement("span", { style: { color: muted, marginLeft: 6 } }, preview)
    ), /* @__PURE__ */ import_react.default.createElement("span", { style: { position: "relative", flex: 1, height: 8, background: theme.colors.background.secondary, borderRadius: 2 } }, /* @__PURE__ */ import_react.default.createElement(
      "span",
      {
        style: {
          position: "absolute",
          left: `min(${left}%, calc(100% - 2px))`,
          width: `${right - left}%`,
          minWidth: 2,
          height: 8,
          borderRadius: 2,
          background: color(step.kind, theme)
        }
      }
    )), /* @__PURE__ */ import_react.default.createElement("span", { style: { width: 62, flexShrink: 0, textAlign: "right" } }, duration(step.end - step.start)), /* @__PURE__ */ import_react.default.createElement("span", { style: { width: 118, flexShrink: 0, color: step.failed ? theme.colors.error.text : muted, whiteSpace: "nowrap" } }, step.failed ? "✕ failed" : [step.outputTokens !== void 0 && `${count(step.outputTokens)} out`, step.cost !== void 0 && dollars(step.cost)].filter(Boolean).join(" · ")));
    return /* @__PURE__ */ import_react.default.createElement("div", { key: step.id }, hasDetail ? /* @__PURE__ */ import_react.default.createElement(
      "button",
      {
        type: "button",
        "aria-expanded": expanded,
        onClick: () => setOpen((before) => ({ ...before, [step.id]: !before[step.id] })),
        style: {
          ...plain,
          display: "flex",
          alignItems: "center",
          gap: 8,
          width: "100%",
          height: 22,
          borderRadius: 3,
          background: expanded ? theme.colors.action.hover : "none"
        }
      },
      row
    ) : /* @__PURE__ */ import_react.default.createElement("div", { style: { display: "flex", alignItems: "center", gap: 8, height: 22 } }, row), expanded && /* @__PURE__ */ import_react.default.createElement("div", { style: { paddingBottom: 4 } }, step.output && /* @__PURE__ */ import_react.default.createElement(ContentBox, { label: "Reply", text: step.output, indent, theme }), step.input && /* @__PURE__ */ import_react.default.createElement(ContentBox, { label: "Input", text: formatDetail(step.input), mono: true, indent, theme }), step.result && /* @__PURE__ */ import_react.default.createElement(
      ContentBox,
      {
        label: step.failed ? "Error" : "Result",
        text: formatDetail(step.result),
        mono: true,
        error: step.failed,
        indent,
        theme
      }
    )));
  }));
}

// src/module.ts
var plugin = new import_data2.PanelPlugin(TimelinePanel).setPanelOptions((builder) => {
  builder.addBooleanSwitch({ path: "newestFirst", name: "Newest first", defaultValue: true });
});
return module.exports;
});
