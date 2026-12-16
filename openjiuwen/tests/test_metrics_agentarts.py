# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""agentarts metric derivation: every metric, its labels and the counting
rules (spec V2)."""

from __future__ import annotations

import pytest
from agentarts_instrumentation.config import Projection
from agentarts_instrumentation.metrics import get_metric_derivation
from agentarts_instrumentation.openjiuwen.metrics import derive_agentarts_metrics
from agentarts_instrumentation.projection import project_span
from agentarts_instrumentation.semconv import (
    K_ERROR_TYPE,
    K_PROVIDER_NAME,
    K_REQUEST_MODEL,
    K_RESPONSE_MODEL,
    K_SPAN_KIND,
    K_SYSTEM,
    K_TOOL_NAME,
    K_TTFT,
    K_USAGE_CACHE_CREATION,
    K_USAGE_CACHE_READ,
    K_USAGE_INPUT,
    K_USAGE_OUTPUT,
)
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

OK = Status(StatusCode.OK)
ERROR = Status(StatusCode.ERROR)
SECONDS = 1e-9  # make_span builds start_time=1, end_time=2
FINITE_BUCKETS = (
    "0.01",
    "0.02",
    "0.04",
    "0.08",
    "0.16",
    "0.32",
    "0.64",
    "1.28",
    "2.56",
    "5.12",
    "10.24",
    "20.48",
    "40.96",
    "81.92",
)
ALL_BUCKETS = FINITE_BUCKETS + ("+Inf",)
AGENT = {"gen_ai_operation_type": "agent", "gen_ai_operation_name": "invoke_agent"}
LLM = {"gen_ai_operation_type": "llm", "gen_ai_operation_name": "chat"}
TOOL = {"gen_ai_operation_type": "tool", "gen_ai_operation_name": "execute_tool"}


def by_metric(span) -> dict:
    out: dict = {}
    for name, value, labels in derive_agentarts_metrics(span, span.attributes or {}):
        out.setdefault(name, []).append((value, labels))
    return out


def timed_span(attributes: dict, start_time: int, end_time: int | None) -> ReadableSpan:
    return ReadableSpan(
        name="x",
        context=SpanContext(
            trace_id=1, span_id=2, is_remote=False, trace_flags=TraceFlags.SAMPLED
        ),
        parent=None,
        resource=None,
        attributes=dict(attributes),
        events=[],
        links=[],
        kind=SpanKind.INTERNAL,
        status=None,
        start_time=start_time,
        end_time=end_time,
        instrumentation_scope=None,
    )


def test_agent_root(make_span):
    result = by_metric(make_span(attributes={K_SPAN_KIND: "AGENT"}))
    assert set(result) == {
        "genai_call_count",
        "genai_call_duration_seconds_sum",
        "genai_call_seconds_bucket",
    }
    assert result["genai_call_count"] == [(1, AGENT)]
    assert result["genai_call_duration_seconds_sum"] == [(SECONDS, AGENT)]
    assert result["genai_call_seconds_bucket"] == [(1, {**AGENT, "le": le}) for le in ALL_BUCKETS]


def test_llm_span(make_span):
    span = make_span(
        attributes={
            K_SPAN_KIND: "LLM",
            K_PROVIDER_NAME: "deepseek",
            K_SYSTEM: "openjiuwen",
            K_REQUEST_MODEL: "deepseek-v4",
            K_RESPONSE_MODEL: "deepseek-v4-2026",
            K_USAGE_INPUT: 100,
            K_USAGE_OUTPUT: 20,
            K_USAGE_CACHE_READ: 10,
            K_USAGE_CACHE_CREATION: 2,
            K_TTFT: 300,
        },
        status=OK,
    )
    result = by_metric(span)
    assert set(result) == {
        "genai_call_count",
        "genai_call_duration_seconds_sum",
        "genai_call_seconds_bucket",
        "genai_time_to_first_token_seconds_sum",
        "genai_time_to_first_token_seconds_bucket",
        "genai_token_usage_count",
    }
    labels = {**LLM, "provider": "deepseek", "target_name": "deepseek-v4-2026"}
    assert result["genai_call_count"] == [(1, labels)]
    assert result["genai_call_duration_seconds_sum"] == [(SECONDS, labels)]
    assert result["genai_call_seconds_bucket"] == [(1, {**labels, "le": le}) for le in ALL_BUCKETS]
    assert result["genai_time_to_first_token_seconds_sum"] == [(0.3, labels)]
    # 0.3 s falls into every bucket from 0.32 up, plus +Inf.
    assert result["genai_time_to_first_token_seconds_bucket"] == [
        (1, {**labels, "le": le}) for le in FINITE_BUCKETS[5:] + ("+Inf",)
    ]
    token_labels = {key: value for key, value in labels.items() if key != "gen_ai_operation_name"}
    assert result["genai_token_usage_count"] == [
        (100, {**token_labels, "usage_type": "input"}),
        (20, {**token_labels, "usage_type": "output"}),
        (10, {**token_labels, "usage_type": "cache_read"}),
        (2, {**token_labels, "usage_type": "cache_creation"}),
    ]


def test_llm_target_falls_back_to_the_request_model(make_span):
    span = make_span(
        attributes={K_SPAN_KIND: "LLM", K_REQUEST_MODEL: "deepseek-v4"}, status=OK
    )
    assert by_metric(span)["genai_call_count"] == [(1, {**LLM, "target_name": "deepseek-v4"})]


def test_llm_provider_fallback_is_not_reported(make_span):
    span = make_span(
        attributes={
            K_SPAN_KIND: "LLM",
            K_PROVIDER_NAME: "openjiuwen",
            K_SYSTEM: "openjiuwen",
            K_USAGE_INPUT: 0,
        },
        status=OK,
    )
    result = by_metric(span)
    assert result["genai_call_count"] == [(1, LLM)]
    assert "genai_token_usage_count" not in result  # zero tokens are not reported
    assert "genai_time_to_first_token_seconds_sum" not in result  # no TTFT attribute


def test_tool_span(make_span):
    span = make_span(
        attributes={K_SPAN_KIND: "TOOL", K_TOOL_NAME: "read_file"}, status=OK
    )
    result = by_metric(span)
    labels = {**TOOL, "target_name": "read_file"}
    assert result["genai_call_count"] == [(1, labels)]
    assert result["genai_call_duration_seconds_sum"] == [(SECONDS, labels)]
    assert set(result) == {
        "genai_call_count",
        "genai_call_duration_seconds_sum",
        "genai_call_seconds_bucket",
    }


@pytest.mark.parametrize(
    ("kind", "attributes", "status", "expected"),
    [
        ("LLM", {K_ERROR_TYPE: "APITimeoutError"}, ERROR, "timeout"),
        ("LLM", {K_ERROR_TYPE: "RateLimitError"}, ERROR, "rate_limit"),
        ("LLM", {K_ERROR_TYPE: "BadRequestError"}, ERROR, "invalid_request"),
        ("LLM", {K_ERROR_TYPE: "InternalServerError"}, ERROR, "internal_error"),
        ("LLM", {K_ERROR_TYPE: "APIConnectionError"}, ERROR, "model_error"),
        ("LLM", {}, Status(StatusCode.ERROR, "request timed out"), "timeout"),
        ("LLM", {}, ERROR, "model_error"),
        ("TOOL", {K_ERROR_TYPE: "ToolReportedFailure"}, ERROR, "tool_error"),
        ("TOOL", {K_ERROR_TYPE: "ValueError"}, ERROR, "tool_error"),
        ("AGENT", {}, ERROR, "unknown"),
    ],
)
def test_failed_calls_carry_an_error_type(make_span, kind, attributes, status, expected):
    span = make_span(attributes={K_SPAN_KIND: kind, **attributes}, status=status)
    result = by_metric(span)
    labels = {"AGENT": AGENT, "LLM": LLM, "TOOL": TOOL}[kind]
    assert result["genai_call_errors_count"] == [(1, {**labels, "error_type": expected})]


def test_successful_calls_have_no_error_metric(make_span):
    assert "genai_call_errors_count" not in by_metric(
        make_span(attributes={K_SPAN_KIND: "LLM"}, status=OK)
    )


def test_buckets_are_cumulative_within_the_window():
    span = timed_span({K_SPAN_KIND: "TOOL"}, 0, 2_000_000_000)  # 2 s
    result = by_metric(span)
    assert result["genai_call_duration_seconds_sum"] == [(2.0, TOOL)]
    # le counts what is <= the bound, so 2 s lands in every bucket from 2.56 up.
    assert result["genai_call_seconds_bucket"] == [
        (1, {**TOOL, "le": le}) for le in FINITE_BUCKETS[8:] + ("+Inf",)
    ]


def test_open_span_yields_no_duration():
    result = by_metric(timed_span({K_SPAN_KIND: "AGENT"}, 1, None))
    assert set(result) == {"genai_call_count"}


@pytest.mark.parametrize("kind", ["STEP", "WORKFLOW", "MEMORY"])
def test_other_kinds_yield_nothing(make_span, kind):
    assert by_metric(make_span(attributes={K_SPAN_KIND: kind})) == {}


def test_spans_without_a_kind_yield_nothing(make_span):
    assert by_metric(make_span()) == {}


def test_agent_root_tokens_are_not_counted_again(make_span):
    span = make_span(
        attributes={K_SPAN_KIND: "AGENT", K_USAGE_INPUT: 300, K_USAGE_OUTPUT: 60}
    )
    assert "genai_token_usage_count" not in by_metric(span)


def test_projected_clone_feeds_the_derivation(make_span):
    raw = make_span(name="agent.main.s1", attributes={"openjiuwen.trace.root": True})
    clone = project_span(raw, Projection(preset="agentarts"))
    assert clone.attributes[K_SPAN_KIND] == "AGENT"
    assert by_metric(clone)["genai_call_count"] == [(1, AGENT)]


def test_filtered_span_has_no_metrics(make_span):
    raw = make_span(name="context.window.commit")
    assert project_span(raw, Projection(preset="agentarts")) is None


def test_preset_registers_the_metric_derivation():
    assert get_metric_derivation("agentarts") is derive_agentarts_metrics
