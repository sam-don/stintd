"""Write the Grafana dashboards in dashboards/. Run it after changing this file."""

import json
from pathlib import Path

HERE = Path(__file__).parent
PROMETHEUS = {"type": "prometheus", "uid": "${metrics}"}
TEMPO = {"type": "tempo", "uid": "${traces}"}
# Each agent keeps its color everywhere. These can be told apart with any color vision.
AGENTS = {"claude": "#338ced", "antigravity": "#e76624", "grok": "#00a888", "opencode": "#d28e05", "cursor": "#b04a8f"}
ORCHESTRATORS = {"herdr": "#9b6dff", "t3code": "#d6479b", "unknown": "#8e8e8e"}
ONE_COLOR = {"mode": "fixed", "fixedColor": "#338ced"}
# "unknown" chooses ^$, which matches a series without the label. Only with ":pipe" does
# Grafana leave that as it is.
METRIC_FILTER = 'agent=~"$agent", client=~"$client", host=~"$host", orchestrator=~"${orchestrator:pipe}"'
SPAN_FILTER = 'resource.service.name =~ "${agent:pipe}" && resource.host.name =~ "${host:pipe}"'
# Not every span says which client it came from.
CLIENT_FILTER = '(span.stintd.client =~ "${client:pipe}" || ("${client:pipe}" = ".*" && span.stintd.client = nil))'
# A regex never matches a span without the attribute. What is chosen matches "" when it includes those.
ORCHESTRATOR_FILTER = ('(span.stintd.orchestrator =~ "${orchestrator:pipe}"'
                       ' || ("" =~ "${orchestrator:pipe}" && span.stintd.orchestrator = nil))')
DASHBOARDS = {"stintd-overview": "Overview", "stintd-models": "Models and cost", "stintd-tools": "Tools and speed",
              "stintd-session": "Session", "stintd-timeline": "Timeline"}
# These show one session, and link to each other.
ONE_SESSION = ("stintd-session", "stintd-timeline")


def grew(metric, window, by="", more=""):
    """How much a counter grew, exactly.

    increase() estimates what happened between samples, so its totals are slightly off
    and turns come out as fractions. When nothing is known from before the window, for
    example because the computer was asleep, this starts from the first sample in it.
    """
    series = f"{metric}{{{METRIC_FILTER}{more}}}"
    before = f"last_over_time({series}[{window}] offset {window}) or min_over_time({series}[{window}])"
    amount = f"clamp_min(max_over_time({series}[{window}]) - ({before}), 0)"
    return f"sum by ({by}) ({amount})" if by else f"sum({amount})"


def by_orchestrator(expr):
    """Name the sum of the series that have no orchestrator, which are also all those from before there was one."""
    return f'label_replace({expr}, "orchestrator", "unknown", "orchestrator", "")'


def metric(expr, legend="", ref="A", instant=False, table=False):
    return {"refId": ref, "datasource": PROMETHEUS, "expr": expr, "legendFormat": legend or "__auto",
            "instant": instant, "range": not instant, "format": "table" if table else "time_series"}


def trace_metric(query, legend="", ref="A", instant=False):
    return {"refId": ref, "datasource": TEMPO, "queryType": "traceql", "query": query, "legendFormat": legend,
            "metricsQueryType": "instant" if instant else "range"}


def panel(kind, title, at, targets, description="", defaults=None, overrides=(), options=None, **more):
    x, y, w, h = at
    return {
        "type": kind, "title": title, "description": description, "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "datasource": targets[0]["datasource"], "targets": targets,
        "fieldConfig": {"defaults": defaults or {}, "overrides": list(overrides)}, "options": options or {}, **more,
    }


def stat(title, at, expr, unit="short", description="", decimals=None):
    defaults = {"unit": unit, "color": {"mode": "fixed", "fixedColor": "text"}, "noValue": "0"}
    if decimals is not None:
        defaults["decimals"] = decimals
    return panel("stat", title, at, [metric(expr, instant=True)], description, defaults,
                 options={"reduceOptions": {"calcs": ["lastNotNull"]}, "graphMode": "none", "colorMode": "value"})


def by_name(name, **properties):
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": key.replace("__", "."), "value": value} for key, value in properties.items()]}


def fixed_colors(colors):
    return [by_name(name, color={"mode": "fixed", "fixedColor": color}) for name, color in colors.items()]


def bars_over_time(title, at, targets, unit, description="", overrides=()):
    custom = {"drawStyle": "bars", "fillOpacity": 100, "lineWidth": 0, "barMaxWidth": 24, "barWidthFactor": 0.8,
              "stacking": {"mode": "normal"}, "showPoints": "never"}
    return panel("timeseries", title, at, targets, description, {"unit": unit, "min": 0, "custom": custom}, overrides,
                 {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi", "sort": "desc", "hideZeros": True}},
                 interval="5m")


def ranked(title, at, target, unit, description=""):
    """Horizontal bars, the longest first."""
    rows = [
        # Tempo names these after every label: {p=0.95, span.gen_ai.tool.name="Bash"}
        {"id": "renameByRegex", "options": {"regex": '^{.*="(.*)"}$', "renamePattern": "$1"}},
        {"id": "reduce", "options": {"reducers": ["lastNotNull"]}},
        {"id": "sortBy", "options": {"sort": [{"field": "Last *", "desc": True}]}},
        {"id": "limit", "options": {"limitField": 10}},
    ]
    return panel("bargauge", title, at, [target], description, {"unit": unit, "min": 0, "color": ONE_COLOR},
                 options={"orientation": "horizontal", "displayMode": "basic", "showUnfilled": False, "valueMode": "text",
                          "namePlacement": "left", "sizing": "manual", "minVizHeight": 16, "maxVizHeight": 22,
                          "text": {"titleSize": 13, "valueSize": 13},
                          "reduceOptions": {"calcs": ["lastNotNull"], "values": True, "fields": "/^Last/"}},
                 transformations=rows)


def table(title, at, targets, columns, sort, description="", overrides=(), transformations=()):
    """columns: {field: (name, unit)} in the order to show them."""
    fields = [by_name(name, unit=unit, **({"decimals": 2} if unit == "currencyUSD" else {})) for name, unit in columns.values() if unit]
    organize = {"id": "organize", "options": {"renameByName": {f: n for f, (n, _) in columns.items()},
                                              "indexByName": {f: i for i, f in enumerate(columns)},
                                              "includeByName": {f: True for f in columns}}}
    return panel("table", title, at, targets, description, {"custom": {"align": "auto", "minWidth": 70}, "noValue": "–"}, [*fields, *overrides],
                 {"showHeader": True, "cellHeight": "sm", "sortBy": [{"displayName": sort, "desc": True}]},
                 transformations=[*transformations, organize])


def usage_table(title, at, by, description, **amounts):
    """amounts: {column: (metric, more filters, unit)}"""
    refs = dict(zip("ABCDEFG", amounts.items()))
    columns = {name: (name.capitalize(), None) for name in by.split(", ")}
    columns |= {f"Value #{ref}": (name.replace("_", " "), unit) for ref, (name, (_, _, unit)) in refs.items()}
    name = by_orchestrator if by == "orchestrator" else str
    targets = [metric(name(f"{grew(what, '$__range', by, more)} > 0"), ref=ref, instant=True, table=True)
               for ref, (_, (what, more, _)) in refs.items()]
    return table(title, at, targets, columns, "API price", description, transformations=[{"id": "merge", "options": {}}])


def tokens(kind):
    return "stintd_tokens_total", f', type=~"{kind}"', "short"


COST = ("stintd_cost_usd_total", "", "currencyUSD")


def turns_table(title, at, query, description=""):
    here = "/d/stintd-session?${metrics:queryparam}&${traces:queryparam}&${__url_time_range}"
    columns = {"Start time": ("Started", None), "service.name": ("Agent", None), "stintd.client": ("Client", None),
               "stintd.orchestrator": ("Orchestrator", None),
               "stintd.session.title": ("Title", None), "Duration": ("Took", "ns"),
               "stintd.turn.outcome": ("Outcome", None), "gen_ai.conversation.id": ("Session", None),
               "traceIdHidden": ("Turn", None)}
    session = {"title": "Open the session", "url": here + '&var-session=${__value.raw}&var-turn=${__data.fields["Turn"]}'}
    turn = {"title": "Open the turn", "url": here + '&var-session=${__data.fields["Session"]}&var-turn=${__value.raw}'}
    query = {"refId": "A", "datasource": TEMPO, "queryType": "traceql", "query": query, "tableType": "spans", "limit": 100, "spss": 1}
    nil = lambda text: [{"type": "value", "options": {"nil": {"text": text}}}]
    # Tempo leaves an attribute out, and does not say "nil", when the query has no filter on it.
    unknown = [*nil("unknown"), {"type": "special", "options": {"match": "null", "result": {"text": "unknown"}}}]
    return table(title, at, [query], columns, "Started", description,
                 [by_name("Session", links=[session]), by_name("Turn", links=[turn], custom__hideFrom__viz=False),
                  by_name("Client", mappings=nil("–")), by_name("Title", mappings=nil("–")),
                  by_name("Orchestrator", mappings=unknown)])


TURNS = '{ span.gen_ai.operation.name = "invoke_agent" && %s } | select(resource.service.name, span.gen_ai.conversation.id, span.stintd.session.title, span.stintd.turn.outcome, span.stintd.client, span.stintd.orchestrator)'


def overview():
    prompt = grew("stintd_tokens_total", "$__range", more=', type!="output"')
    cached = grew("stintd_tokens_total", "$__range", more=', type="cache_read"')
    return [
        stat("Cost at API prices", (0, 0, 6, 4), grew("stintd_cost_usd_total", "$__range"), "currencyUSD",
             "What the tokens would cost at public API prices, not what you pay. Models without a known price are left out.", 2),
        stat("Turns", (6, 0, 6, 4), grew("stintd_turns_total", "$__range"), "none"),
        stat("Output tokens", (12, 0, 6, 4), grew("stintd_tokens_total", "$__range", more=', type="output"')),
        stat("Prompt tokens from cache", (18, 0, 6, 4), f"{cached} / ({prompt} > 0)", "percentunit",
             "The share of prompt tokens that was read from a cache, which is cheaper.", 1),
        bars_over_time("Cost at API prices", (0, 4, 14, 9), [metric(grew("stintd_cost_usd_total", "$__interval", "agent"), "{{agent}}")],
                       "currencyUSD", overrides=fixed_colors(AGENTS)),
        usage_table("By agent", (14, 4, 10, 9), "agent", "The desktop app of Grok Build does not record tokens.", API_price=COST,
                    Turns=("stintd_turns_total", "", "none"), Prompt=tokens("input|cache.*"), Output=tokens("output")),
        bars_over_time("Turns", (0, 13, 14, 7), [metric(grew("stintd_turns_total", "$__interval", "agent"), "{{agent}}")], "none",
                       overrides=fixed_colors(AGENTS)),
        usage_table("By orchestrator", (14, 13, 10, 7), "orchestrator",
                    "The program that ran the agent. Unknown includes agents that ran on their own, and everything from before stintd recorded this.",
                    API_price=COST, Turns=("stintd_turns_total", "", "none"), Prompt=tokens("input|cache.*"), Output=tokens("output")),
        turns_table("Latest turns", (0, 20, 24, 12), TURNS % f"{SPAN_FILTER} && {CLIENT_FILTER} && {ORCHESTRATOR_FILTER}", "Click a session or a turn to open it."),
    ]


def models():
    used = grew("stintd_tokens_total", "$__range", "agent, model")
    priced = grew("stintd_cost_usd_total", "$__range", "agent, model")
    return [
        usage_table("By model", (0, 0, 24, 11), "agent, model", "A dash means that there is none, or that the price is not known.",
                    API_price=COST, Input=tokens("input"), Cache_read=tokens("cache_read"), Cache_write=tokens("cache_write.*"),
                    Output=tokens("output")),
        usage_table("By client", (0, 11, 12, 8), "agent, client", "The program each agent ran in. A dash means that it did not say.",
                    API_price=COST, Turns=("stintd_turns_total", "", "none"), Output=tokens("output")),
        table("Models without a known price", (12, 11, 12, 8), [metric(f"({used} > 0) unless on (agent, model) ({priced})", instant=True, table=True)],
              {"agent": ("Agent", None), "model": ("Model", None), "Value": ("Tokens", "short")}, "Tokens", "These are missing from every cost."),
        bars_over_time("Cost by orchestrator", (0, 19, 24, 8),
                       [metric(by_orchestrator(grew("stintd_cost_usd_total", "$__interval", "orchestrator")), "{{orchestrator}}")],
                       "currencyUSD", "The program that ran the agent, at API prices.", fixed_colors(ORCHESTRATORS)),
    ]


def tools():
    tool = f'span.gen_ai.operation.name = "execute_tool" && {SPAN_FILTER}'
    chat = f'span.gen_ai.operation.name = "chat" && {SPAN_FILTER}'
    turn = f'span.gen_ai.operation.name = "invoke_agent" && {SPAN_FILTER}'
    name = "span.gen_ai.tool.name"
    return [
        ranked("Most used tools", (0, 0, 8, 11), trace_metric(f"{{ {tool} }} | count_over_time() by ({name}) | topk(10)", "{{span.gen_ai.tool.name}}", instant=True), "none"),
        ranked("Tools that failed", (8, 0, 8, 11), trace_metric(f"{{ {tool} && status = error }} | count_over_time() by ({name}) | topk(10)", "{{span.gen_ai.tool.name}}", instant=True), "none"),
        ranked("Slowest tools", (16, 0, 8, 11), trace_metric(f"{{ {tool} }} | quantile_over_time(duration, .95) by ({name}) | topk(10)", "{{span.gen_ai.tool.name}}", instant=True), "s",
               "Roughly 95 of 100 calls are faster than this. It includes waiting for permission."),
        ranked("Model calls, typical time", (0, 11, 12, 9), trace_metric(f"{{ {chat} && span.gen_ai.request.model != nil }} | quantile_over_time(duration, .5) by (span.gen_ai.request.model)", instant=True), "s",
               "The median, roughly. Grok records one sum for each turn, so its models show whole turns."),
        ranked("Turns, typical time", (12, 11, 12, 9), trace_metric(f"{{ {turn} }} | quantile_over_time(duration, .5) by (resource.service.name)", instant=True), "s",
               "The median, roughly. It includes time spent waiting for you."),
    ]


def session():
    mine = 'span.gen_ai.conversation.id = "$session"'
    # Without "!= nil", Tempo loses most of a sum when some spans lack the attribute.
    cost = trace_metric(f"{{ {mine} && span.stintd.cost.usd != nil }} | sum_over_time(span.stintd.cost.usd)", instant=True)
    output = trace_metric(f"{{ {mine} && span.gen_ai.usage.output_tokens != nil }} | sum_over_time(span.gen_ai.usage.output_tokens)", instant=True)
    tool = trace_metric(f'{{ {mine} && span.gen_ai.operation.name = "execute_tool" }} | count_over_time() by (span.gen_ai.tool.name) | topk(10)', "{{span.gen_ai.tool.name}}", instant=True)
    number = lambda title, at, target, unit, about="", decimals=None: {**stat(title, at, "", unit, about, decimals), "datasource": TEMPO, "targets": [target]}
    return [
        number("Cost at API prices", (0, 0, 6, 4), cost, "currencyUSD", "In the chosen time range.", 2),
        number("Output tokens", (0, 4, 6, 4), output, "short", "In the chosen time range."),
        ranked("Tools", (6, 0, 18, 8), tool, "none"),
        turns_table("Turns", (0, 8, 24, 9), TURNS % mine, "Click a turn to see it below."),
        panel("traces", "Turn", (0, 17, 24, 18), [{"refId": "A", "datasource": TEMPO, "queryType": "traceql", "query": "$turn"}]),
    ]


def timeline():
    """The only dashboard that needs the panel in panel/."""
    query = {"refId": "A", "datasource": TEMPO, "queryType": "traceql", "tableType": "spans", "limit": 100, "spss": 1,
             "query": '{ span.gen_ai.operation.name = "invoke_agent" && span.gen_ai.conversation.id = "$session" }'
                      ' | select(span.stintd.turn.origin, span.stintd.turn.outcome, span.stintd.session.title)'}
    return [panel("samdon-agenttimeline-panel", "Turns", (0, 0, 24, 26), [query], "The latest 100 turns in the chosen time range.",
                  options={"newestFirst": True})]


def variables(uid):
    source = lambda name, label, kind: {"name": name, "label": label, "type": "datasource", "query": kind, "refresh": 1}
    found = [source("metrics", "Metrics", "prometheus"), source("traces", "Traces", "tempo")]
    if uid in ONE_SESSION:
        names = ("session", "turn") if uid == "stintd-session" else ("session",)
        return found + [{"name": name, "label": name.capitalize(), "type": "textbox", "query": ""} for name in names]
    # Traces of tools do not say which client or orchestrator they came from.
    names = ("agent", "host") if uid == "stintd-tools" else ("agent", "client", "host")
    every = {"multi": True, "includeAll": True, "allValue": ".*", "current": {"text": ["All"], "value": ["$__all"]}}
    # A list from Prometheus would leave out "unknown", because that is a missing label.
    choices = ", ".join("unknown : ^$" if name == "unknown" else name for name in ORCHESTRATORS)
    orchestrator = {"name": "orchestrator", "label": "Orchestrator", "type": "custom", "query": choices, **every}
    return found + [{
        "name": name, "label": name.capitalize(), "type": "query", "datasource": PROMETHEUS, "refresh": 2, "sort": 1,
        "query": {"query": f"label_values(stintd_turns_total, {name})", "refId": "A"}, **every,
    } for name in names] + ([orchestrator] if "client" in names else [])


def dashboard(uid, panels):
    links = [{"type": "link", "title": title, "url": f"/d/{other}", "keepTime": True, "includeVars": uid not in ONE_SESSION}
             for other, title in DASHBOARDS.items() if other not in (uid, *ONE_SESSION)]
    if uid in ONE_SESSION:
        # By tag, so that there is no dead link for people who do not have the timeline.
        links.append({"type": "dashboards", "tags": ["stintd-session"], "asDropdown": False, "keepTime": True, "includeVars": True})
    return {
        "uid": uid, "title": f"stintd: {DASHBOARDS[uid]}", "tags": ["stintd", "stintd-session"] if uid in ONE_SESSION else ["stintd"], "schemaVersion": 41, "editable": True,
        "time": {"from": "now-24h", "to": "now"}, "refresh": "" if uid in ONE_SESSION else "1m", "graphTooltip": 1,
        "templating": {"list": variables(uid)}, "links": links, "panels": [{"id": n, **p} for n, p in enumerate(panels, 1)],
    }


def build():
    """{file name: its text}"""
    made = {"stintd-overview": overview(), "stintd-models": models(), "stintd-tools": tools(), "stintd-session": session(),
            "stintd-timeline": timeline()}
    return {f"{uid}.json": json.dumps(dashboard(uid, panels), indent=2) + "\n" for uid, panels in made.items()}


if __name__ == "__main__":
    for name, text in build().items():
        (HERE / "dashboards" / name).write_text(text, encoding="utf-8")
