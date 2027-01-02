"""Reading OTLP requests, and turning them into events. All payloads are made up."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import isolated  # noqa: F401
import otlp_payloads as made
from otlp_payloads import NOON, SECOND, agent, chat, histogram, log, logs, metrics, span, to_json, to_protobuf, tool, traces
from stintd import otlp_in, platforms, pricing
from stintd.events import Tokens
from stintd.otlp_proto import _fixed64, _len, _string, _varint_field
from stintd.otlp_rows import Batch
from stintd.otlp_source import QUIET_NS, Full, OtlpSource, Spool

NOW = NOON + 3600 * SECOND


class SpoolCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "otlp"
        self.spool = Spool(self.root)
        self.spool.prepare()
        self.now = NOW
        self.source = OtlpSource(self.root, clock=lambda: self.now)

    def send(self, payload, inputs=None, content="metadata_only", encode=to_json):
        signal = {"resourceSpans": "traces", "resourceLogs": "logs", "resourceMetrics": "metrics"}[next(iter(payload))]
        batch = Batch(inputs or {}, content, NOW)
        batch.add(signal, otlp_in.decode(signal, encode(payload), encode is to_json))
        self.spool.add(batch)
        for path in self.source.find():
            os.utime(path, ns=(self.now, self.now))
        return batch

    def events(self, content="full"):
        return [event for path in self.source.find() for event in self.source.read(path, content).events()]

    def of(self, kind, content="full"):
        return [event for event in self.events(content) if event.type == kind]


class Decoding(unittest.TestCase):
    PAYLOADS = {
        "traces": traces(agent(1), chat(2, 1, gen_ai__response__finish_reasons=["stop"], made_up=1.5, flag=True), span(3, failed=True)),
        "logs": logs(log("made.up", number=-3), {**log("other"), "eventName": "named"}),
        "metrics": metrics(histogram("gen_ai.client.token.usage", 12, gen_ai__token__type="input")),
    }

    def test_both_encodings_give_the_same_records(self):
        for signal, payload in self.PAYLOADS.items():
            with self.subTest(signal=signal):
                records = otlp_in.decode(signal, to_json(payload), True)
                self.assertTrue(records)
                self.assertEqual(otlp_in.decode(signal, to_protobuf(payload), False), records)

    def test_what_is_read(self):
        first, second, third = otlp_in.decode("traces", to_json(self.PAYLOADS["traces"]), True)
        self.assertEqual((first.trace_id, first.span_id, first.parent_id), (made.trace_id(1), f"{1:016x}", None))
        self.assertEqual((second.parent_id, second.start_ns, second.end_ns), (f"{1:016x}", NOON, NOON + SECOND))
        self.assertEqual(second.attributes["gen_ai.usage.input_tokens"], 100)
        self.assertEqual(second.attributes["gen_ai.response.finish_reasons"], ["stop"])
        self.assertEqual((second.attributes["made_up"], second.attributes["flag"]), (1.5, True))
        self.assertEqual([s.failed for s in (first, second, third)], [False, False, True])
        self.assertEqual((first.resource, first.scope), ({"service.name": "my-agent"}, "made-up"))
        plain, named = otlp_in.decode("logs", to_json(self.PAYLOADS["logs"]), True)
        self.assertEqual((plain.attributes["number"], plain.body, plain.end_ns, named.name), (-3, "made.up", NOON, "named"))
        point, = otlp_in.decode("metrics", to_json(self.PAYLOADS["metrics"]), True)
        self.assertEqual((point.sum, point.count, point.delta), (12.0, 1, True))

    def test_values_inside_values(self):
        item = span(1)
        item["attributes"] = [
            {"key": "map", "value": {"kvlistValue": {"values": [{"key": "a", "value": {"arrayValue": {"values": [{"intValue": 1}]}}}]}}},
            {"key": "raw", "value": {"bytesValue": "/w=="}}, {"key": "none", "value": {}}, {"key": "missing"},
        ]
        record, = otlp_in.decode("traces", to_json(traces(item)), True)
        self.assertEqual(record.attributes, {"map": {"a": [1]}, "raw": None, "none": None, "missing": None})

    def test_a_log_without_a_time_uses_when_it_was_seen(self):
        record = {**log("x"), "timeUnixNano": "0", "observedTimeUnixNano": str(NOON)}
        self.assertEqual(otlp_in.decode("logs", to_json(logs(record)), True)[0].end_ns, NOON)
        body = _len(1, _len(2, _len(2, _fixed64(11, NOON))))
        self.assertEqual(otlp_in.decode("logs", body, False)[0].end_ns, NOON)

    def test_an_empty_request_is_valid(self):
        for signal in self.PAYLOADS:
            self.assertEqual(otlp_in.decode(signal, b"", False), [])
            self.assertEqual(otlp_in.decode(signal, b"{}", True), [])

    def test_damaged_json_is_refused(self):
        whole = to_json(self.PAYLOADS["traces"])
        for body in (b"", b"[]", b"nope", b"\xff\xfe", whole[:-5], b"[" * 200_000, b'{"resourceSpans":3}', b'{"resourceSpans":[3]}',
                     b'{"resourceSpans":[{"resource":[]}]}', b'{"a":NaN}', b'{"a":Infinity}',
                     whole.replace(b'"1767355200000000000"', b'"123456789012345678901234"'),
                     whole.replace(made.trace_id(1).encode(), b"xyz"),
                     whole.replace(made.trace_id(1).encode(), b"-" + b"1" * 31),
                     whole.replace(b'"stringValue": "talk-1"', b'"stringValue": 7')):
            with self.subTest(body=body[:40]), self.assertRaises(ValueError):
                otlp_in.decode("traces", body, True)

    def test_huge_numbers_are_refused(self):
        body = to_json(self.PAYLOADS["metrics"]).replace(b"12.0", b"1" + b"0" * 400)
        with self.assertRaises(ValueError):
            otlp_in.decode("metrics", body, True)

    def test_values_nested_too_deeply_are_refused(self):
        nested, data = {"stringValue": "x"}, _string(1, "x")
        for _ in range(100):
            nested, data = {"arrayValue": {"values": [nested]}}, _len(5, _len(1, data))
        payload = traces(span(1))
        payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"] = [{"key": "k", "value": nested}]
        with self.assertRaisesRegex(ValueError, "nested"):
            otlp_in.decode("traces", to_json(payload), True)
        attribute = _len(9, _string(1, "k") + _len(2, data))
        with self.assertRaisesRegex(ValueError, "nested"):
            otlp_in.decode("traces", _len(1, _len(2, _len(2, attribute))), False)

    def test_damaged_protobuf_is_refused(self):
        whole = to_protobuf(self.PAYLOADS["traces"])
        for size in range(1, len(whole)):
            with self.subTest(size=size), self.assertRaises(ValueError):
                otlp_in.decode("traces", whole[:size], False)
        for item in (_len(1, b"\x01" * 5), _varint_field(1, 7), _varint_field(7, 7), _len(7, b"123")):
            with self.subTest(item=item), self.assertRaises(ValueError):
                otlp_in.decode("traces", _len(1, _len(2, _len(2, item))), False)

    def test_random_damage_is_a_value_error_or_read(self):
        import random
        chance = random.Random(1)
        for signal, payload in self.PAYLOADS.items():
            whole = to_protobuf(payload)
            for _ in range(2000):
                body = bytearray(whole)
                for _ in range(chance.randint(1, 4)):
                    body[chance.randrange(len(body))] = chance.randrange(256)
                try:
                    batch = Batch({}, "full", NOW)
                    batch.add(signal, otlp_in.decode(signal, bytes(body), False))
                except ValueError:
                    pass

    def test_unknown_fields_are_skipped(self):
        payload = traces({**chat(1), "future": {"a": 1}})
        self.assertEqual(len(otlp_in.decode("traces", to_json(payload), True)), 1)
        future = _varint_field(99, 5) + to_protobuf(traces(chat(1)))
        self.assertEqual(len(otlp_in.decode("traces", future, False)), 1)

    def test_replies_name_what_was_left_out(self):
        self.assertEqual((otlp_in.reply(True), otlp_in.reply(False)), (b"{}", b""))
        self.assertEqual(json.loads(otlp_in.reply(True, 300, "why", "logs")),
                         {"partialSuccess": {"rejectedLogRecords": "300", "errorMessage": "why"}})
        self.assertEqual(otlp_in.reply(False, 300, "why"),
                         _len(1, _varint_field(1, 300) + _string(2, "why")))


class Traces(SpoolCase):
    def test_one_trace_is_one_turn(self):
        for encode in (to_json, to_protobuf):
            with self.subTest(encode=encode.__name__):
                self.setUp()
                batch = self.send(traces(
                    chat(2, 1, tokens=(1000, 50), start=1, end=2, gen_ai__response__model="gpt-real",
                         gen_ai__provider__name="openai", gen_ai__conversation__id="talk-1",
                         gen_ai__usage__cache_read__input_tokens=600, gen_ai__usage__cache_creation__input_tokens=100,
                         gen_ai__usage__reasoning__output_tokens=30, gen_ai__response__finish_reasons=["stop"]),
                    tool(3, 1, start=2, end=3), agent(1, end=4),
                ), encode=encode)
                self.assertEqual((batch.rejected, batch.message), (0, ""))
                turn, call, used = self.events()
                trace = made.trace_id(1)
                self.assertEqual((turn.type, turn.id, turn.agent, turn.session_id, turn.outcome, turn.origin),
                                 ("turn", f"otlp:{trace}", "my-agent", "talk-1", "completed", "unknown"))
                self.assertEqual((turn.start_ns, turn.end_ns), (NOON, NOON + 4 * SECOND))
                self.assertEqual(call.tokens, Tokens(300, 600, 100, 0, 50, 30))
                self.assertEqual((call.model, call.provider, call.stop_reason, call.complete, call.error, call.calls),
                                 ("gpt-real", "openai", "stop", True, False, 1))
                self.assertEqual((used.name, used.session_id), ("search", "talk-1"))
                self.assertEqual({e.turn_id for e in (call, used)}, {turn.id})

    def test_the_agent_span_repeats_tokens_and_is_not_counted(self):
        self.send(traces(chat(2, 1), agent(1, gen_ai__usage__input_tokens=100, gen_ai__usage__output_tokens=20)))
        self.assertEqual(sum(c.tokens.total for c in self.of("model_call")), 120)

    def test_two_spans_for_one_request_count_once(self):
        for name, spans in {
            "nested": [chat(3, 2), chat(2, 1), agent(1)],
            "with a span between": [chat(4, 3), span(3, 2), chat(2, 1), agent(1)],
            "side by side": [chat(2, 1, gen_ai__response__id="r"), chat(3, 1, gen_ai__response__id="r"), agent(1)],
            "tokens only outside": [chat(3, 2, tokens=None), chat(2, 1), agent(1)],
        }.items():
            with self.subTest(name):
                self.setUp()
                self.send(traces(*spans))
                call, = self.of("model_call")
                self.assertEqual(call.tokens.total, 120)

    def test_the_inner_span_may_come_from_another_program(self):
        self.send(traces(chat(3, 2), service="proxy"))
        self.send(traces(span(2, 1), chat(1)))
        self.assertEqual([c.agent for c in self.of("model_call")], ["proxy"])

    def test_different_requests_all_count(self):
        self.send(traces(
            # The same id again, later. Some local servers do that.
            chat(2, 1, gen_ai__response__id="r"), chat(3, 1, start=5, end=6, gen_ai__response__id="r"),
            # A tool that asks a model itself, below the request that asked for it.
            chat(6, 5), tool(5, 4), chat(4, 1, end=9), agent(1, end=9),
        ))
        self.assertEqual(len(self.of("model_call")), 4)

    def test_unknown_stays_unknown(self):
        self.send(traces(
            chat(2, 1, tokens=(100, None)), chat(3, 1, tokens=(100, 20), gen_ai__usage__cache_read__input_tokens=500),
            chat(4, 1, tokens=(-1, 20)), chat(5, 1, tokens=("many", 20)), chat(6, 1, tokens=(10**13, 20)), agent(1),
        ))
        calls = self.of("model_call")
        self.assertEqual([c.tokens for c in calls], [None] * 5)
        self.assertEqual({(c.cost_nano_usd, c.provider, c.project, c.client, c.stop_reason) for c in calls}, {(None,) * 5})
        self.send(traces(chat(2, tokens=(10, 5), trace=2)))
        self.assertIsNone(self.of("model_call")[-1].tokens.reasoning)
        self.assertIsNone(self.of("model_call")[-1].cost_nano_usd)

    def test_a_cache_write_of_unknown_duration_has_a_price_only_if_that_does_not_matter(self):
        self.addCleanup(pricing.use, None)
        pricing.use({"models": {"one-price": {"input": 1, "cache_write_5m": 2, "output": 3}}})
        for number, (model, cost) in enumerate({"claude-opus-5-6": None, "one-price": (90 * 1 + 10 * 2 + 20 * 3) * 1000}.items(), 1):
            self.send(traces(chat(number, trace=number, model=model, gen_ai__usage__cache_write__input_tokens=10)))
            call = next(c for c in self.of("model_call") if c.model == model)
            self.assertEqual((call.tokens, call.cost_nano_usd), (Tokens(90, cache_write_5m=10, output=20, reasoning=None), cost))

    def test_known_models_have_a_price(self):
        self.send(traces(chat(1, model="claude-opus-5-6", tokens=(1_000_000, 0))))
        self.assertGreater(self.of("model_call")[0].cost_nano_usd, 0)

    def test_embeddings_have_no_output(self):
        self.send(traces(chat(1, tokens=(70, None), gen_ai__operation__name="embeddings")))
        self.assertEqual(self.of("model_call")[0].tokens, Tokens(70, output=0, reasoning=None))

    def test_a_session_named_only_by_the_agent_is_waited_for(self):
        self.send(traces(chat(2, 1), tool(3, 1)))
        self.assertEqual(self.events(), [])
        self.send(traces(agent(1)))
        self.assertEqual({e.session_id for e in self.events()}, {"talk-1"})
        self.assertEqual(len(self.events()), 3)

    def test_a_trace_that_never_ends_is_taken_as_it_is(self):
        self.send(traces(chat(2, 1), agent(3, 1, session=None)))
        path, = self.source.find()
        before = self.source.stat(path)
        self.assertEqual(self.events(), [])
        self.now += QUIET_NS
        self.assertNotEqual(self.source.stat(path), before)
        self.assertEqual({e.session_id for e in self.events()}, {f"otlp:{made.trace_id(1)}"})
        self.assertEqual(len(self.of("turn")), 1)

    def test_a_call_without_an_agent_has_no_turn(self):
        self.send(traces(chat(1)))
        call, = self.events()
        self.assertIsNone(call.turn_id)

    def test_the_first_agent_span_can_say_it_is_the_first(self):
        self.send(traces(agent(2, 1)))
        self.assertEqual(self.of("turn"), [])
        self.send(traces(agent(3, 1, gen_ai__agent__invocation__root=True)))
        self.assertEqual(len(self.of("turn")), 1)

    def test_several_agents_below_one_span_are_one_turn(self):
        self.send(traces(
            agent(4, 2, start=1, end=9, failed=True), agent(2, 1, start=1, end=9), agent(3, 1, start=10, end=20), span(1, end=20),
        ))
        turn, = self.of("turn")
        self.assertEqual((turn.start_ns, turn.end_ns, turn.outcome), (NOON + SECOND, NOON + 20 * SECOND, "completed"))

    def test_spans_that_are_each_others_parents(self):
        self.send(traces(chat(1, 2), chat(2, 1), chat(3, 3)))
        self.now += QUIET_NS
        self.assertLessEqual(len(self.events()), 3)

    def test_a_failure(self):
        self.send(traces(chat(2, 1, error__type="timeout", tokens=None), tool(3, 1, failed=True), agent(1, failed=True)))
        turn, call, used = self.events()
        self.assertEqual((turn.outcome, call.error, used.error), ("error", True, True))

    def test_sending_again_changes_nothing(self):
        payload = traces(chat(2, 1), agent(1))
        self.send(payload)
        before = self.events()
        self.send(payload)
        self.assertEqual(self.events(), before)

    def test_impossible_times_and_ids_are_left_out(self):
        for name, broken in {
            "before 1970": {"startTimeUnixNano": "0"}, "no end": {"endTimeUnixNano": "0"},
            "backwards": {"endTimeUnixNano": str(NOON - 1)}, "future": {"endTimeUnixNano": str(NOW + 10 * 86_400 * SECOND)},
            "too large": {"endTimeUnixNano": str(2**63 + 5)}, "no trace": {"traceId": ""}, "zero span": {"spanId": "0" * 16},
        }.items():
            with self.subTest(name):
                self.assertEqual(self.send(traces({**chat(1), **broken})).rejected, 1)
                self.assertEqual(self.events(), [])

    def test_other_spans_leave_nothing(self):
        batch = self.send(traces(span(1), span(2, 1, http__route="/secret")))
        self.assertEqual((batch.rejected, self.source.find()), (0, []))

    def test_what_stintd_sent_does_not_come_back(self):
        self.send(traces(chat(1), scope="stintd"))
        self.send(traces(chat(1), service="stintd"))
        self.assertEqual(self.events(), [])

    def test_agent_names(self):
        for service, expected in {
            None: "unknown", "unknown_service:python": "unknown", "codex_cli_rs": "codex", "codex-notes": "codex-notes",
            "github-copilot": "copilot-cli",
            " a\nb ": "ab", "x" * 500: "x" * 64,
            # Cut at a space. `stintd config input set` refuses a name that ends in one.
            "x" * 63 + " y": "x" * 63,
        }.items():
            with self.subTest(service=service):
                self.setUp()
                self.send(traces(chat(1), service=service), {expected: "traces"})
                self.assertEqual([e.agent for e in self.events()], [expected])


class Claude(SpoolCase):
    INPUT = {"claude": "traces"}

    def test_spans(self):
        self.send(traces(
            span(2, 1, name="claude_code.llm_request", model="claude-opus-5-6", input_tokens=10, output_tokens=20,
                 cache_read_tokens=3000, cache_creation_tokens=400, speed="normal", stop_reason="end_turn", success="true",
                 request_id="req_1", session__id="s1", app__entrypoint="t3-code"),
            span(3, 1, name="claude_code.tool", tool_name="Bash", session__id="s1"),
            span(4, 3, name="claude_code.tool.execution", success="true", session__id="s1"),
            span(5, 4, name="claude_code.llm_request", model="made-up", input_tokens=1, output_tokens=2, agent_id="helper",
                 success="false", session__id="s1"),
            span(1, name="claude_code.interaction", session__id="s1", user_prompt="<REDACTED>"),
            service="renamed-by-user",
        ), self.INPUT, content="full")
        turn, first, second, used = self.events()
        self.assertEqual((turn.agent, turn.session_id, turn.prompt), ("claude", "s1", None))
        self.assertEqual(first.tokens, Tokens(10, 3000, 400, 0, 20, None))
        self.assertEqual((first.client, first.error, first.stop_reason), ("sdk", False, "end_turn"))
        self.assertEqual((second.error, second.subagent_id, second.cost_nano_usd), (True, "helper", None))
        self.assertEqual(used.name, "Bash")
        path, = self.source.find()
        self.assertEqual(self.source.read(path).hints[("model_call", first.id)], "t3code")

    def test_fast_mode_costs_more_and_the_client_is_checked(self):
        used = {"model": "claude-opus-5-6", "input_tokens": 1_000_000, "output_tokens": 0}
        self.send(traces(
            span(1, trace=1, name="claude_code.llm_request", speed="normal", app__entrypoint="cli", **used),
            span(1, trace=2, name="claude_code.llm_request", speed="fast", app__entrypoint="Not A Client", **used),
        ), self.INPUT)
        normal, fast = self.of("model_call")
        self.assertIsNotNone(fast.cost_nano_usd)
        self.assertGreater(fast.cost_nano_usd, normal.cost_nano_usd)
        self.assertEqual((normal.client, fast.client, normal.error), ("cli", None, False))

    def test_spans_do_not_say_how_long_the_cache_keeps_a_write(self):
        used = {"model": "claude-opus-5-6", "input_tokens": 10, "output_tokens": 20, "cache_read_tokens": 3000}
        for number, (name, written) in enumerate({"wrote": 400, "only read": 0}.items(), 1):
            self.send(traces(span(number, trace=number, name="claude_code.llm_request", session__id=name,
                                  cache_creation_tokens=written, **used)), self.INPUT)
        calls = {call.session_id: call for call in self.of("model_call")}
        # The price is 1.6 times as high for an hour as for five minutes, so neither is right.
        self.assertEqual((calls["wrote"].tokens.total, calls["wrote"].cost_nano_usd), (3430, None))
        self.assertGreater(calls["only read"].cost_nano_usd, 0)

    def test_logs_say_how_long_the_cache_keeps_a_write(self):
        used = {"model": "claude-opus-5-6", "input_tokens": 0, "output_tokens": 0, "cache_creation_tokens": 1000}
        for number, split in enumerate(((1000, 0), (0, 1000), (0, 0)), 1):
            self.send(logs(log("api_request", number, body="claude_code.api_request", session__id=f"s{number}", cost_usd_micros=7,
                               cache_creation_5m_tokens=split[0], cache_creation_1h_tokens=split[1], **used),
                           service="claude-code"), {"claude": "logs"})
        costs = {call.session_id: call.cost_nano_usd for call in self.of("model_call")}
        self.assertEqual(costs["s2"] * 10, costs["s1"] * 16)
        # Neither duration was reported, so only Claude Code's own figure is left.
        self.assertEqual(costs["s3"], 7000)

    def test_logs(self):
        self.send(logs(
            log("api_request", 10, body="claude_code.api_request", model="made-up", input_tokens=10, output_tokens="20",
                cache_creation_tokens=400, cache_creation_5m_tokens=100, cache_creation_1h_tokens=300, duration_ms=2000,
                cost_usd_micros=1234, session__id="s1", prompt__id="p1"),
            log("api_error", 11, body="claude_code.api_error", model="made-up", error="secret detail", session__id="s1"),
            log("tool_result", 12, body="claude_code.tool_result", tool_name="Read", success="false", session__id="s1"),
            log("user_prompt", 13, body="claude_code.user_prompt", prompt="hello", session__id="s1"),
            service="claude-code",
        ), {"claude": "logs"}, content="full")
        first, failed, used = self.events()
        self.assertEqual(first.tokens, Tokens(10, 0, 100, 300, 20, None))
        self.assertEqual((first.start_ns, first.end_ns), (NOON + 8 * SECOND, NOON + 10 * SECOND))
        # Its own figure, because this model has no known price.
        self.assertEqual((first.cost_nano_usd, first.turn_id), (1_234_000, "p1"))
        self.assertEqual((first.error, failed.error, failed.tokens, used.error), (False, True, None, True))
        self.assertNotIn(b"secret detail", b"".join(p.read_bytes() for p in self.source.find()))


class OtherLogs(SpoolCase):
    # Its files count, unless the user says otherwise.
    CODEX, GEMINI = {"codex": "logs"}, {"gemini-cli": "logs"}

    def test_codex(self):
        self.send(logs(
            log("codex.sse_event", 5, event__kind="response.completed", input_token_count="1000", output_token_count="50",
                cached_token_count=700, cache_write_token_count=0, reasoning_token_count=30, tool_token_count="1050",
                model="made-up", conversation__id="c1", user__email="someone@example.invalid"),
            log("codex.sse_event", 5, event__kind="response.output_text.delta", conversation__id="c1"),
            log("codex.tool_result", 6, tool_name="shell", success="true", duration_ms="1000", conversation__id="c1"),
            service="codex_cli_rs",
        ), self.CODEX)
        used, call = sorted(self.events(), key=lambda e: e.type != "tool_call")
        self.assertEqual((call.agent, call.session_id, call.tokens), ("codex", "c1", Tokens(300, 700, 0, 0, 50, 30)))
        self.assertEqual((used.name, used.end_ns - used.start_ns), ("shell", SECOND))
        self.assertNotIn(b"example.invalid", b"".join(p.read_bytes() for p in self.source.find()))

    def test_gemini_reports_each_request_twice_in_its_logs(self):
        self.send(logs(
            log("gemini_cli.api_response", 5, model="made-up", input_token_count=1000, output_token_count=50, duration_ms=1000,
                cached_content_token_count=700, thoughts_token_count=30, tool_token_count=5, session__id="g1", prompt_id="p"),
            log("gen_ai.client.inference.operation.details", 5, gen_ai__usage__input_tokens=1000,
                gen_ai__usage__output_tokens=50, session__id="g1"),
            service="gemini-cli",
        ), self.GEMINI)
        call, = self.events()
        self.assertEqual((call.agent, call.tokens, call.turn_id), ("gemini-cli", Tokens(305, 700, 0, 0, 80, 30), "p"))

    def test_gemini_without_a_count_of_thoughts(self):
        used = {"model": "made-up", "input_token_count": 100, "output_token_count": 50, "session__id": "g1"}
        self.send(logs(log("gemini_cli.api_response", 5, **used), log("gemini_cli.api_response", 6, thoughts_token_count=0, **used),
                       service="gemini-cli"), self.GEMINI)
        self.assertEqual([(c.tokens.output, c.tokens.reasoning) for c in self.events()], [(50, None), (50, 0)])

    def test_the_standard_event(self):
        batch = self.send(logs(log(
            "gen_ai.client.inference.operation.details", 5, gen_ai__usage__input_tokens=10, gen_ai__usage__output_tokens=5,
            gen_ai__request__model="made-up",
        )), {"my-agent": "logs"})
        self.assertEqual(batch.rejected, 0)
        call, = self.events()
        self.assertEqual((call.model, call.tokens.total, call.session_id), ("made-up", 15, "otlp:unknown"))

    def test_the_same_record_again_counts_once_and_a_similar_one_counts(self):
        first = log("codex.sse_event", 5, event__kind="response.completed", input_token_count=1, output_token_count=1)
        later = {**first, "timeUnixNano": str(NOON + 6 * SECOND)}
        for records in ([first], [first], [first, later]):
            self.send(logs(*records), self.CODEX)
        self.assertEqual(len(self.events()), 2)


class Metrics(SpoolCase):
    INPUT = {"my-agent": "metrics"}

    def test_input_and_output_become_one_call(self):
        for names in (("gen_ai.client.token.usage",) * 2,
                      ("gen_ai.client.inference.operation.input_tokens", "gen_ai.client.inference.operation.output_tokens")):
            with self.subTest(names[0]):
                self.setUp()
                batch = self.send(metrics(*(
                    histogram(name, total, count=3, gen_ai__request__model="claude-opus-5-6",
                              gen_ai__token__type=kind if name.endswith("usage") else None)
                    for name, kind, total in zip(names, ("input", "output"), (300, 60))
                )), self.INPUT, encode=to_protobuf)
                self.assertEqual(batch.rejected, 0)
                call, = self.events()
                self.assertEqual((call.tokens, call.calls, call.model), (Tokens(300, output=60, reasoning=None), 3, "claude-opus-5-6"))
                # Metrics do not say how much came from the cache.
                self.assertIsNone(call.cost_nano_usd)

    def test_input_and_output_in_requests_of_their_own_are_one_call(self):
        asked, answered = (histogram("gen_ai.client.token.usage", total, count=calls, gen_ai__request__model="made-up",
                                     gen_ai__token__type=kind) for kind, total, calls in (("input", 300, 3), ("output", 60, 2)))
        for order in ((asked, answered), (answered, asked)):
            with self.subTest(first=order[0] is asked and "input" or "output"):
                self.setUp()
                for item in order:
                    self.send(metrics(item), self.INPUT)
                for again in ((asked, answered), (asked,), (answered,)):
                    call, = self.events()
                    self.assertEqual((call.tokens, call.calls, call.complete), (Tokens(300, output=60, reasoning=None), 3, True))
                    # Got no answer, so it sends them again.
                    self.send(metrics(*again), self.INPUT)
                self.assertEqual(len(self.events()), 1)
                self.send(metrics(histogram("gen_ai.client.token.usage", 1, start=60, end=120, gen_ai__request__model="made-up",
                                            gen_ai__token__type="input")), self.INPUT)
                # Half of the next period waits until nothing was sent for a while.
                self.assertEqual(len(self.events()), 1)
                before = [self.source.stat(path) for path in self.source.find()]
                self.now += QUIET_NS
                self.assertNotEqual([self.source.stat(path) for path in self.source.find()], before)
                self.assertEqual([call.complete for call in self.events()], [True, False])

    def test_running_totals_are_refused_with_advice(self):
        batch = self.send(metrics(histogram("gen_ai.client.token.usage", 5, temporality=2, gen_ai__token__type="input")), self.INPUT)
        self.assertEqual((batch.rejected, self.events()), (1, []))
        self.assertIn("OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=delta", batch.message)

    def test_other_metrics_are_ignored(self):
        other = histogram("http.server.request.duration", 5)
        batch = self.send(metrics(other), self.INPUT)
        self.assertEqual((batch.rejected, self.source.find()), (0, []))
        self.send(metrics(other, histogram("gen_ai.client.token.usage", 5, count=0, gen_ai__token__type="input"),
                          histogram("gen_ai.client.token.usage", 7, gen_ai__token__type="output")), self.INPUT)
        self.now += QUIET_NS
        self.assertEqual([c.tokens for c in self.events()], [Tokens(output=7, reasoning=None)])

    def test_embeddings_do_not_wait_for_an_output(self):
        self.send(metrics(histogram("gen_ai.client.token.usage", 70, gen_ai__token__type="input",
                                    gen_ai__operation__name="embeddings")), self.INPUT)
        call, = self.events()
        self.assertEqual((call.tokens, call.complete), (Tokens(70, reasoning=None), True))


class Content(SpoolCase):
    SECRET = "ghp_" + "a1B2" * 9
    MESSAGES = json.dumps([{"role": "user", "parts": [{"type": "text", "content": f"the prompt {SECRET}"}]}])
    REPLY = json.dumps([{"role": "assistant", "parts": [{"type": "text", "content": f"the reply {SECRET}"}]}])

    def give(self, content):
        self.send(traces(
            chat(2, 1, gen_ai__output__messages=self.REPLY),
            tool(3, 1, gen_ai__tool__call__arguments=json.dumps({"q": f"the question {self.SECRET}"}),
                 gen_ai__tool__call__result=f"the result {self.SECRET}"),
            agent(1, gen_ai__input__messages=self.MESSAGES),
        ), content=content)

    def on_disk(self):
        return b"".join(path.read_bytes() for path in self.source.find()).decode()

    def test_none_is_saved_by_default(self):
        self.give("metadata_only")
        for text in ("the prompt", "the reply", "the question", "the result", self.SECRET, "content"):
            self.assertNotIn(text, self.on_disk())
        self.assertEqual({(e.type, getattr(e, "output", None)) for e in self.events()},
                         {("turn", None), ("model_call", None), ("tool_call", None)})

    def test_messages_without_tools(self):
        self.give("no_tool_content")
        self.assertIn("the prompt", self.on_disk())
        self.assertNotIn("the question", self.on_disk())
        self.assertNotIn("the result", self.on_disk())

    def test_secrets_are_masked_before_they_are_saved(self):
        self.give("full")
        self.assertNotIn(self.SECRET, self.on_disk())
        turn, call, used = self.events()
        self.assertEqual((turn.prompt, call.output), ("the prompt [REDACTED]", "the reply [REDACTED]"))
        self.assertEqual((used.input, used.output), ('{"q":"the question [REDACTED]"}', "the result [REDACTED]"))

    def test_a_reader_gets_no_more_than_it_asks_for(self):
        self.give("full")
        self.assertEqual({e.prompt for e in self.of("turn", "metadata_only")}, {None})
        self.assertEqual({e.output for e in self.of("tool_call", "no_tool_content")}, {None})

    def test_every_file_is_cleaned(self):
        self.send(traces(chat(1, trace=1)), content="full")
        for trace in (2, 3):
            self.send(traces(chat(1, trace=trace, gen_ai__output__messages=self.REPLY)), content="full")
        self.spool.scrub("metadata_only")
        self.assertNotIn("the reply", self.on_disk())
        self.assertEqual(len(self.events()), 3)

    def test_a_stricter_mode_removes_what_was_saved(self):
        self.give("full")
        before = self.of("model_call", "metadata_only")
        self.spool.scrub("no_tool_content")
        self.assertIn("the prompt", self.on_disk())
        self.assertNotIn("the result", self.on_disk())
        self.spool.scrub("metadata_only")
        self.assertNotIn("the prompt", self.on_disk())
        self.assertEqual(self.of("model_call"), before)


class Files(SpoolCase):
    def test_the_folder_follows_the_home_it_is_given(self):
        self.assertEqual(OtlpSource.default_directory({"HOME": "/other"}), platforms.state_dir({"HOME": "/other"}) / "otlp")
        self.assertEqual(OtlpSource.default_directory({"HOME": "/other", "XDG_STATE_HOME": "/state"}), Path("/state/stintd/otlp"))

    def test_what_arrives_during_a_look_is_not_silence(self):
        half = lambda start: metrics(histogram("gen_ai.client.token.usage", 7, start=start, gen_ai__token__type="input"))
        for name, chosen, first, second in (
            ("metrics", {"my-agent": "metrics"}, half(0), half(1)),
            ("traces", {}, traces(chat(2, 1)), traces(chat(3, 1))),
        ):
            with self.subTest(name):
                self.setUp()
                self.send(first, chosen)
                self.now += QUIET_NS
                path, = self.source.find()
                follower = self.source.follow(path)
                read = follower.tail.read

                def late(*arguments):
                    self.send(second, chosen)
                    read(*arguments)

                with mock.patch.object(follower.tail, "read", late):
                    self.assertEqual(follower.update().events(), [])
                self.now += QUIET_NS
                self.assertEqual(len(follower.update().events()), 2)

    def test_only_this_user_can_read_them(self):
        self.send(traces(chat(1)))
        path, = self.source.find()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual({p.stat().st_mode & 0o777 for p in (self.root, self.root / "traces", self.root / "logs")}, {0o700})

    def test_folders_that_others_could_read_are_closed(self):
        folders = [self.root, *(self.root / signal for signal in ("traces", "logs", "metrics"))]
        for folder in folders:
            folder.chmod(0o755)
        self.spool.prepare()
        self.assertEqual([folder.stat().st_mode & 0o777 for folder in folders], [0o700] * 4)

    def test_half_a_line_costs_only_that_line(self):
        self.send(traces(chat(1)))
        path, = self.source.find()
        with path.open("ab") as handle:
            handle.write(b'{"kind":"model_call","ag')
        self.send(traces(chat(2)))
        self.assertEqual(len(self.of("model_call")), 2)

    def test_there_is_a_limit(self):
        self.spool.limit = 1000
        with self.assertRaises(Full):
            for number in range(1, 20):
                self.send(traces(chat(number)))
        self.assertLessEqual(self.spool.size(), 1000)

    def test_a_follower_reads_what_is_new(self):
        self.send(traces(chat(2, 1, gen_ai__conversation__id="s")))
        path, = self.source.find()
        follower = self.source.follow(path)
        self.assertEqual(len(follower.update().events()), 1)
        self.send(traces(agent(1, session="s")))
        self.assertEqual(len(follower.update().events()), 2)


if __name__ == "__main__":
    unittest.main()
