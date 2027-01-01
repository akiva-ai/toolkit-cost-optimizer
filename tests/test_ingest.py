"""`toolkit-opt ingest`: normalize real export formats into v2 rows.

Fixtures in tests/fixtures/ingest/ are built from each format's documented field names:

- litellm_spendlogs.json: LiteLLM_SpendLogs columns (litellm/proxy/schema.prisma) as
  returned by GET /spend/logs?summarize=false; cache counts in
  metadata.additional_usage_values / metadata.usage_object.prompt_tokens_details.
- litellm_payload.jsonl: StandardLoggingPayload keys (litellm/types/utils.py), NDJSON as
  written by the s3_v2 / gcs_bucket / generic_api loggers; startTime/endTime are epoch
  seconds.
- otel_traces.jsonl: OTLP/JSON TracesData (opentelemetry.io/docs/specs/otlp, int64 as
  decimal strings, status code 2 = ERROR) with gen_ai.* attributes (semantic-conventions
  v1.41.0 registry plus the renamed gen_ai.usage.cache_write.input_tokens).
- openai_usage.json: GET /v1/organization/usage/completions page; the first result uses the
  OpenAPI spec's example identity input 5000 = cached 1800 + cache-write 200 + uncached 3000.
- anthropic_usage.json: GET /v1/organizations/usage_report/messages, values from the API
  reference example.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from report_helpers import envelope

from toolkit_cost_latency_opt.cli import (
    EXIT_CLI_ERROR,
    EXIT_SUCCESS,
    EXIT_VALIDATION_FAILED,
    main,
)
from toolkit_cost_latency_opt.envelope import sha256_bytes
from toolkit_cost_latency_opt.ingest import ingest, load_documents, parse_timestamp

CapSys = pytest.CaptureFixture[str]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ingest"


def _epoch(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


def _run(
    tmp_path: Path, fmt: str, fixture: str, capsys: CapSys, *extra: str
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    rows_path = tmp_path / "rows.jsonl"
    argv = ["ingest", "--format", fmt, "--input", str(FIXTURES / fixture)]
    code = main([*argv, "--rows", str(rows_path), *extra])
    pred = envelope(capsys.readouterr().out)["predicate"]
    text = rows_path.read_text(encoding="utf-8") if rows_path.exists() else ""
    rows = [json.loads(line) for line in text.splitlines()]
    if rows_path.exists():
        assert pred["details"]["rows_file"]["digest"]["sha256"] == sha256_bytes(
            rows_path.read_bytes()
        )
    return code, pred, rows


class TestLiteLLMSpendLogs:
    def test_rows(self, tmp_path: Path, capsys: CapSys) -> None:
        code, pred, rows = _run(
            tmp_path, "litellm-spendlogs", "litellm_spendlogs.json", capsys, "--tier-from", "tier"
        )
        assert code == EXIT_VALIDATION_FAILED  # the row with an empty model is skipped
        assert pred["kind"] == "cost.ingest"
        assert pred["summary"]["records"] == 4
        assert pred["summary"]["rows_written"] == 3
        assert pred["summary"]["skipped_reasons"] == {"missing_model": 1}
        openai_row, anthropic_row, failed = rows
        assert openai_row == {
            "schema_version": 2,
            "source": "litellm-spendlogs",
            "created_ts": _epoch("2026-09-25T10:00:00"),
            "model": "gpt-5.4-mini",
            "provider": "openai",
            "request_id": "chatcmpl-9f1c2a",
            "latency_ms": 1250,
            "success": True,
            "cost_usd": 0.001575,
            "tokens_in": 1200,
            "tokens_out": 300,
            "tokens_cache_read": 1000,
            "tokens_reasoning": 120,
            "tier": "premium",
        }
        # Anthropic via LiteLLM: prompt_tokens already includes cache reads and writes;
        # metadata and request_tags stored as JSON strings; naive timestamps are UTC.
        assert anthropic_row["created_ts"] == _epoch("2026-09-25T10:05:00")
        assert anthropic_row["latency_ms"] == pytest.approx(2500.0)
        assert anthropic_row["tokens_in"] == 5000
        assert anthropic_row["tokens_cache_read"] == 500
        assert anthropic_row["tokens_cache_write"] == 1500
        assert anthropic_row["tokens_cache_write_1h"] == 500
        assert anthropic_row["tier"] == "basic"
        assert failed["success"] is False
        assert failed["latency_ms"] == pytest.approx(30000.0)
        assert "tier" not in failed

    def test_tier_from_metadata_field(self) -> None:
        docs = load_documents(FIXTURES / "litellm_spendlogs.json")
        result = ingest("litellm-spendlogs", docs, "user_api_key_alias")
        assert result.rows[0]["tier"] == "support-bot"
        assert "tier" not in result.rows[1]

    def test_v2_data_envelope(self) -> None:
        docs = [{"data": load_documents(FIXTURES / "litellm_spendlogs.json")[0][:1]}]
        assert len(ingest("litellm-spendlogs", docs).rows) == 1


class TestLiteLLMPayload:
    def test_rows(self, tmp_path: Path, capsys: CapSys) -> None:
        code, pred, rows = _run(
            tmp_path, "litellm-payload", "litellm_payload.jsonl", capsys, "--tier-from", "tier"
        )
        assert code == EXIT_SUCCESS
        assert pred["verdict"] == "pass"
        gemini, failed = rows
        assert gemini["created_ts"] == 1790330400.0
        assert gemini["latency_ms"] == pytest.approx(1500.0)
        assert gemini["tokens_reasoning"] == 200
        assert gemini["cost_usd"] == 0.00105
        assert gemini["tier"] == "basic"
        assert failed["success"] is False
        assert failed["tokens_in"] == 50

    def test_cache_writes_only_at_the_top_level_of_usage(self) -> None:
        # LiteLLM 1.72's PromptTokensDetailsWrapper has no cache-creation field: the Usage
        # dump carries cache writes only as cache_creation_input_tokens.
        usage = {
            "prompt_tokens": 10_000,
            "completion_tokens": 10,
            "prompt_tokens_details": {"audio_tokens": None, "cached_tokens": 1000},
            "cache_creation_input_tokens": 8000,
            "cache_read_input_tokens": 1000,
        }
        rec = {
            "model": "claude-opus-5",
            "startTime": 1.0,
            "prompt_tokens": 10_000,
            "completion_tokens": 10,
            "metadata": {"usage_object": usage},
        }
        no_details = {**rec, "metadata": {"usage_object": {**usage, "prompt_tokens_details": None}}}
        for row in ingest("litellm-payload", [rec, no_details]).rows:
            assert row["tokens_cache_write"] == 8000
            assert row["tokens_cache_read"] == 1000


def _spend_log(**fields: Any) -> dict[str, Any]:
    return {
        "request_id": "chatcmpl-1",
        "call_type": "acompletion",
        "spend": 0.0175,
        "prompt_tokens": 1000,
        "completion_tokens": 500,
        "startTime": "2026-09-25T10:00:00Z",
        "endTime": "2026-09-25T10:00:01Z",
        "model": "claude-opus-5",
        "metadata": {},
        "cache_hit": "False",
        "status": "success",
        **fields,
    }


class TestLiteLLMRecordsThatAreNotModelCalls:
    """LiteLLM also logs records that no model generated tokens for; they have no LLM cost."""

    def test_response_cache_hits_are_not_priced(self, tmp_path: Path, capsys: CapSys) -> None:
        # LiteLLM logs the cached response's token counts again, with spend 0.0.
        hits = [
            _spend_log(request_id=f"chatcmpl-1_cache_hit{i}", spend=0.0, cache_hit="True")
            for i in range(9)
        ]
        src, rows = tmp_path / "logs.json", tmp_path / "rows.jsonl"
        src.write_text(json.dumps([_spend_log(), *hits]), encoding="utf-8")
        code = main(
            ["ingest", "--format", "litellm-spendlogs", "--input", str(src), "--rows", str(rows)]
        )
        summary = envelope(capsys.readouterr().out)["predicate"]["summary"]
        assert code == EXIT_SUCCESS
        assert summary["ignored_reasons"] == {"litellm_cache_hit": 9}

        policy = tmp_path / "policy.json"
        policy.write_text(json.dumps({"default_model": "claude-opus-5"}), encoding="utf-8")
        assert main(["simulate", "--input", str(rows), "--policy", str(policy)]) == EXIT_SUCCESS
        out = envelope(capsys.readouterr().out)["predicate"]["summary"]
        assert out["total_cost_usd"] == out["logged_cost_usd"] == 0.0175

    def test_payload_cache_hit_is_a_json_bool(self) -> None:
        rec = {"model": "m", "startTime": 1.0, "prompt_tokens": 1, "completion_tokens": 1}
        result = ingest("litellm-payload", [{**rec, "cache_hit": True}, {**rec, "cache_hit": None}])
        assert result.ignored == {"litellm_cache_hit": 1}
        assert len(result.rows) == 1

    @pytest.mark.parametrize("call_type", ["embedding", "aembedding", "arerank", "aspeech"])
    def test_non_generation_calls_are_ignored(self, call_type: str) -> None:
        # 1M embedding tokens cost $0.02; routed to claude-opus-5 they would price at $5.
        rec = _spend_log(
            call_type=call_type,
            model="text-embedding-3-small",
            prompt_tokens=1_000_000,
            completion_tokens=0,
            spend=0.02,
        )
        result = ingest("litellm-spendlogs", [[_spend_log(), rec]])
        assert [r["model"] for r in result.rows] == ["claude-opus-5"]
        assert result.ignored == {f"call_type:{call_type}": 1}

    def test_batch_results_are_skipped_like_batch_usage(self) -> None:
        # LiteLLM logs a finished batch as one record with the whole batch's tokens.
        batch = _spend_log(call_type="aretrieve_batch", prompt_tokens=1_000_000)
        poll = _spend_log(call_type="aretrieve_batch", prompt_tokens=0, completion_tokens=0)
        result = ingest("litellm-spendlogs", [[batch, poll]])
        assert result.rows == []
        assert result.skipped == {"batch_pricing_not_modeled": 1}
        assert result.ignored == {"call_type:aretrieve_batch": 1}

    @pytest.mark.parametrize(
        "call_type", ["acompletion", "aresponses", "anthropic_messages", "pass_through_endpoint"]
    )
    def test_generation_and_unlisted_calls_are_kept(self, call_type: str) -> None:
        assert len(ingest("litellm-spendlogs", [[_spend_log(call_type=call_type)]]).rows) == 1


class TestOtel:
    def test_rows(self, tmp_path: Path, capsys: CapSys) -> None:
        code, pred, rows = _run(
            tmp_path, "otel", "otel_traces.jsonl", capsys, "--tier-from", "app.tier"
        )
        assert code == EXIT_SUCCESS
        assert pred["summary"]["records"] == 4
        assert pred["summary"]["ignored_reasons"] == {
            "not_a_genai_span": 1,
            "operation:execute_tool": 1,
        }
        chat, failed = rows
        assert chat == {
            "schema_version": 2,
            "source": "otel",
            "created_ts": 1790380800.0,
            "model": "claude-opus-5",
            "provider": "anthropic",
            "request_id": "msg_123",
            "latency_ms": 1250.0,
            "success": True,
            "tokens_in": 2000,
            "tokens_out": 450,
            "tokens_cache_read": 1200,
            "tokens_cache_write": 300,
            "tokens_reasoning": 200,
            "tier": "premium",  # from the resource attribute
        }
        # Pre-1.37 attribute names (gen_ai.system, usage.prompt_tokens) and an ERROR status.
        assert failed["provider"] == "openai"
        assert failed["tokens_in"] == 80
        assert failed["success"] is False
        assert failed["request_id"] == "eee19b7ec3c1b176"
        assert failed["latency_ms"] == pytest.approx(400.0)

    def test_old_cache_creation_attribute_name(self) -> None:
        attrs = [
            {"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}},
            {"key": "gen_ai.request.model", "value": {"stringValue": "m"}},
            {"key": "gen_ai.usage.input_tokens", "value": {"intValue": 100}},
            {"key": "gen_ai.usage.output_tokens", "value": {"intValue": "5"}},
            {"key": "gen_ai.usage.cache_creation.input_tokens", "value": {"intValue": "40"}},
        ]
        doc = {
            "resourceSpans": [
                {"scopeSpans": [{"spans": [{"startTimeUnixNano": "1", "attributes": attrs}]}]}
            ]
        }
        (row,) = ingest("otel", [doc]).rows
        assert row["tokens_cache_write"] == 40
        assert row["tokens_in"] == 100

    def test_exported_twice_is_one_request(self, tmp_path: Path, capsys: CapSys) -> None:
        # A Collector retry, or two pipelines into one file, writes the same span again.
        line = (FIXTURES / "otel_traces.jsonl").read_text(encoding="utf-8").strip()
        src, rows = tmp_path / "traces.jsonl", tmp_path / "rows.jsonl"
        src.write_text(f"{line}\n{line}\n", encoding="utf-8")
        argv = ["ingest", "--format", "otel", "--input", str(src), "--rows", str(rows)]
        assert main(argv) == EXIT_SUCCESS
        summary = envelope(capsys.readouterr().out)["predicate"]["summary"]
        assert summary["rows_written"] == 2
        assert summary["ignored_reasons"]["duplicate_span"] == 2

    def test_one_response_seen_by_two_instrumentations(self) -> None:
        # A framework span around an SDK span reports the same model response twice.
        def span(span_id: str, trace_id: str, response_id: str, tokens: int | None) -> Any:
            attrs = [
                {"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}},
                {"key": "gen_ai.request.model", "value": {"stringValue": "m"}},
                {"key": "gen_ai.response.id", "value": {"stringValue": response_id}},
            ]
            if tokens is not None:
                value = {"intValue": str(tokens)}
                attrs.append({"key": "gen_ai.usage.input_tokens", "value": value})
            ids = {"traceId": trace_id, "spanId": span_id}
            return {**ids, "startTimeUnixNano": "1", "attributes": attrs}

        def rows(*spans: Any) -> list[Any]:
            doc = {"resourceSpans": [{"scopeSpans": [{"spans": list(spans)}]}]}
            return [r.get("tokens_in") for r in ingest("otel", [doc]).rows]

        assert rows(span("a", "t1", "msg_1", 10), span("b", "t1", "msg_1", 10)) == [10]
        assert rows(span("a", "t1", "msg_1", 10), span("b", "t1", "msg_1", None)) == [10]
        # Different responses, or other traces (test servers reuse ids), stay separate.
        assert rows(span("a", "t1", "msg_1", 10), span("b", "t1", "msg_2", 10)) == [10, 10]
        assert rows(span("a", "t1", "msg_1", 10), span("a", "t2", "msg_1", 10)) == [10, 10]
        # The span that has the usage is kept, whichever comes first.
        assert rows(span("a", "t1", "msg_1", None), span("b", "t1", "msg_1", 10)) == [10]

    @pytest.mark.parametrize("same_span", [True, False])
    @pytest.mark.parametrize("complete_first", [True, False])
    @pytest.mark.parametrize("lacks", ["model", "startTimeUnixNano", "output_tokens"])
    def test_most_complete_report_of_a_call_is_kept(
        self, lacks: str, complete_first: bool, same_span: bool
    ) -> None:
        def span(span_id: str, without: str = "") -> Any:
            values = {
                "gen_ai.operation.name": {"stringValue": "chat"},
                "gen_ai.request.model": {"stringValue": "m"},
                "gen_ai.response.id": {"stringValue": "msg_1"},
                "gen_ai.usage.input_tokens": {"intValue": "10"},
                "gen_ai.usage.output_tokens": {"intValue": "5"},
            }
            attrs = [
                {"key": k, "value": v}
                for k, v in values.items()
                if not (without and k.endswith(without))
            ]
            out = {"traceId": "t1", "spanId": span_id, "startTimeUnixNano": "1"}
            out.pop(without, None)
            return {**out, "attributes": attrs}

        spans = [span("a"), span("a" if same_span else "b", without=lacks)]
        if not complete_first:
            spans.reverse()
        result = ingest("otel", [{"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}])
        assert [(r["tokens_in"], r["tokens_out"]) for r in result.rows] == [(10, 5)]
        reason = "duplicate_span" if same_span else "duplicate_response"
        assert (dict(result.ignored), dict(result.skipped)) == ({reason: 1}, {})

    def test_non_otlp_document_is_skipped(self) -> None:
        result = ingest("otel", [{"spans": []}])
        assert result.skipped == {"not_otlp_trace_data": 1}


class TestProviderUsageExports:
    def test_openai_usage(self, tmp_path: Path, capsys: CapSys) -> None:
        code, pred, rows = _run(
            tmp_path, "openai-usage", "openai_usage.json", capsys, "--tier-from", "project_id"
        )
        assert code == EXIT_VALIDATION_FAILED
        assert pred["summary"]["skipped_reasons"] == {"batch_pricing_not_modeled": 1}
        assert pred["summary"]["ignored_reasons"] == {"empty_result": 1}
        assert rows == [
            {
                "schema_version": 2,
                "source": "openai-usage",
                "created_ts": 1790380800,
                "model": "gpt-5",
                "provider": "openai",
                "aggregate": True,
                "requests": 5,
                "tokens_in": 5000,
                "tokens_cache_read": 1800,
                "tokens_cache_write": 200,
                "tokens_out": 1000,
                "tier": "proj_abc",
            }
        ]

    def test_anthropic_usage(self, tmp_path: Path, capsys: CapSys) -> None:
        code, pred, rows = _run(
            tmp_path,
            "anthropic-usage",
            "anthropic_usage.json",
            capsys,
            "--tier-from",
            "workspace_id",
        )
        assert code == EXIT_VALIDATION_FAILED
        assert pred["summary"]["skipped_reasons"] == {
            "missing_model": 1,
            "service_tier_not_modeled:batch": 1,
        }
        # Total input = uncached 1500 + cache read 200 + 5m writes 300 + 1h writes 0.
        assert rows == [
            {
                "schema_version": 2,
                "source": "anthropic-usage",
                "created_ts": _epoch("2026-09-25T00:00:00"),
                "model": "claude-opus-5",
                "provider": "anthropic",
                "aggregate": True,
                "tokens_in": 2000,
                "tokens_cache_read": 200,
                "tokens_cache_write": 300,
                "tokens_cache_write_1h": 0,
                "tokens_out": 500,
                "tier": "wrkspc_01",
            }
        ]

    @pytest.mark.parametrize("fmt", ["openai-usage", "anthropic-usage"])
    def test_input_that_is_not_a_usage_report_fails(
        self, fmt: str, tmp_path: Path, capsys: CapSys
    ) -> None:
        # An API error body, or another tool's export, must not pass as "no usage".
        src = tmp_path / "usage.json"
        argv = ["ingest", "--format", fmt, "--input", str(src)]
        for doc, n in (({"error": {"message": "invalid key"}}, 1), ([_spend_log(), 7], 2)):
            src.write_text(json.dumps(doc), encoding="utf-8")
            code = main([*argv, "--rows", str(tmp_path / "rows.jsonl")])
            summary = envelope(capsys.readouterr().out)["predicate"]["summary"]
            assert code == EXIT_VALIDATION_FAILED
            assert summary["skipped_reasons"] == {"not_a_usage_bucket": n}

    def test_anthropic_report_read_as_openai_is_not_empty_usage(self) -> None:
        docs = load_documents(FIXTURES / "anthropic_usage.json")
        result = ingest("openai-usage", docs)
        assert result.skipped == {"missing_request_count": 3}
        assert result.ignored == {}

    @pytest.mark.parametrize(
        ("fmt", "fixture"),
        [("openai-usage", "openai_usage.json"), ("anthropic-usage", "anthropic_usage.json")],
    )
    def test_json_array_of_pages(self, fmt: str, fixture: str) -> None:
        # Paginated responses collected into one array, as `jq -s .` writes them.
        (page,) = load_documents(FIXTURES / fixture)
        assert len(ingest(fmt, [[page, page]]).rows) == 2 * len(ingest(fmt, [page]).rows) > 0

    def test_page_without_usage_is_empty_not_an_error(self) -> None:
        page = {"data": [{"start_time": 1790380800, "results": []}], "has_more": False}
        result = ingest("openai-usage", [page])
        assert (result.records, result.skipped) == (0, {})


class TestEndToEnd:
    def test_ingested_rows_feed_simulate(self, tmp_path: Path, capsys: CapSys) -> None:
        """Anthropic usage -> v2 rows -> simulate at list price (hand-computed)."""
        rows_path = tmp_path / "rows.jsonl"
        main(
            [
                "ingest",
                "--format",
                "anthropic-usage",
                "--input",
                str(FIXTURES / "anthropic_usage.json"),
                "--rows",
                str(rows_path),
            ]
        )
        capsys.readouterr()
        policy = tmp_path / "policy.json"
        policy.write_text(json.dumps({"default_model": "claude-opus-5"}), encoding="utf-8")
        code = main(["simulate", "--input", str(rows_path), "--policy", str(policy)])
        out = envelope(capsys.readouterr().out)["predicate"]["summary"]
        assert code == EXIT_SUCCESS
        # claude-opus-5: $5 in, $0.50 cache hit, $6.25 5m write, $25 out.
        expected = (1500 * 5 + 200 * 0.5 + 300 * 6.25 + 500 * 25) / 1_000_000
        assert out["total_cost_usd"] == pytest.approx(round(expected, 6))
        assert out["unknown_request_rows"] == 1

        assert main(["summarize", "--input", str(rows_path)]) == EXIT_SUCCESS
        summary = envelope(capsys.readouterr().out)["predicate"]
        assert summary["details"]["models"][0]["unknown_request_rows"] == 1
        assert summary["summary"]["total_requests"] == 0


class TestInputHandling:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("2026-09-25T10:00:00Z", "2026-09-25T10:00:00"),
            ("2026-09-25T10:00:00.1234567Z", "2026-09-25T10:00:00.123456"),
            ("2026-09-25 10:00:00", "2026-09-25T10:00:00"),
            ("2026-09-25T12:00:00+02:00", "2026-09-25T10:00:00"),
        ],
    )
    def test_parse_timestamp(self, text: str, expected: str) -> None:
        assert parse_timestamp(text) == pytest.approx(_epoch(expected))

    def test_parse_timestamp_rejects_garbage(self) -> None:
        assert parse_timestamp("yesterday") is None
        assert parse_timestamp(-5) is None
        assert parse_timestamp(None) is None

    def test_json_file_with_one_document_per_line(self, tmp_path: Path) -> None:
        # The Collector's file exporter writes JSON lines, commonly to a path ending .json.
        line = (FIXTURES / "litellm_payload.jsonl").read_text(encoding="utf-8")
        src = tmp_path / "payloads.json"
        src.write_text(line, encoding="utf-8")
        assert len(ingest("litellm-payload", load_documents(src)).rows) == 2

    def test_broken_json_file_keeps_its_own_error(self, tmp_path: Path) -> None:
        src = tmp_path / "broken.json"
        src.write_text('{\n "data": [}\n', encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid JSON in broken.json"):
            load_documents(src)

    def test_rows_must_be_jsonl_and_not_the_input(self, tmp_path: Path) -> None:
        src = tmp_path / "in.jsonl"
        src.write_text((FIXTURES / "litellm_payload.jsonl").read_text(), encoding="utf-8")
        base = ["ingest", "--format", "litellm-payload", "--input", str(src)]
        assert main([*base, "--rows", str(tmp_path / "rows.json")]) == EXIT_CLI_ERROR
        assert main([*base, "--rows", str(src)]) == EXIT_CLI_ERROR

    def test_invalid_normalized_row_is_skipped(self) -> None:
        # Cache reads larger than the input total cannot be a valid row.
        rec = {"model": "m", "startTime": 1.0, "prompt_tokens": 10, "completion_tokens": 1}
        rec["hidden_params"] = {"usage_object": {"prompt_tokens_details": {"cached_tokens": 50}}}
        result = ingest("litellm-payload", [rec])
        assert result.skipped == {"invalid_row:tokens_in:must_include_cache_tokens": 1}

    def test_non_object_records_are_skipped(self) -> None:
        assert ingest("litellm-spendlogs", [[1, "x"]]).skipped == {"not_an_object": 2}
        assert ingest("litellm-payload", [["x"]]).skipped == {"not_an_object": 1}

    def test_unknown_format(self) -> None:
        with pytest.raises(ValueError, match="unknown format"):
            ingest("csv", [])
