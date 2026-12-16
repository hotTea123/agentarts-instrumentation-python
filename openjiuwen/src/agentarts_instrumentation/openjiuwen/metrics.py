# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The ``agentarts`` metric derivation: projected span → platform metrics.

One pure function over the projected clone (the export-path hook feeds it).
Every metric is a window value — counts, sums and ``le`` bucket counts for
the current collection window. Token usage is counted on LLM spans only:
the AGENT root's aggregated usage is the same tokens, counting both would
double them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from agentarts_instrumentation.semconv import (
    K_ERROR_TYPE,
    K_MODEL_ID,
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
    L_BUCKET_LE,
    L_ERROR_TYPE,
    L_OPERATION_NAME,
    L_OPERATION_TYPE,
    L_PROVIDER,
    L_TARGET_NAME,
    L_USAGE_TYPE,
    M_CALL_COUNT,
    M_CALL_DURATION_BUCKET,
    M_CALL_DURATION_SUM,
    M_CALL_ERRORS_COUNT,
    M_TOKEN_USAGE,
    M_TTFT_BUCKET,
    M_TTFT_SUM,
)
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import StatusCode

from .preset import _as_int

#: Projected span kind -> (operation type, operation name) per the platform
#: contract. ``retrieval`` has no span source in openjiuwen.
_OPERATIONS = {
    "AGENT": ("agent", "invoke_agent"),
    "LLM": ("llm", "chat"),
    "TOOL": ("tool", "execute_tool"),
}

#: Bucket boundaries in seconds (same set as the DSH probe); ``+Inf`` is
#: always emitted.
_BUCKETS = (0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48, 40.96, 81.92)

#: Keyword -> controlled ``error_type`` value, applied to the span's
#: ``error.type`` (the host writes the exception class name or
#: ``ToolReportedFailure``) and otherwise to the status description.
_ERROR_KEYWORDS = (
    (re.compile(r"toolreportedfailure", re.IGNORECASE), "tool_error"),
    (re.compile(r"timeout|timed out|deadline", re.IGNORECASE), "timeout"),
    (re.compile(r"rate.?limit|429|too many requests", re.IGNORECASE), "rate_limit"),
    (
        re.compile(r"content.?block|content.?filter|safety|moderation", re.IGNORECASE),
        "content_blocked",
    ),
    (
        re.compile(r"bad.?request|invalid.?request|validation|\b400\b", re.IGNORECASE),
        "invalid_request",
    ),
    (
        re.compile(r"internal.?server|internal.?error|server.?error|\b500\b", re.IGNORECASE),
        "internal_error",
    ),
)
_ERROR_FALLBACK = {
    "agent": "unknown",
    "llm": "model_error",
    "tool": "tool_error",
    "retrieval": "retrieval_error",
}

#: LLM usage attribute -> ``usage_type`` label.
_USAGE_TYPES = (
    (K_USAGE_INPUT, "input"),
    (K_USAGE_OUTPUT, "output"),
    (K_USAGE_CACHE_READ, "cache_read"),
    (K_USAGE_CACHE_CREATION, "cache_creation"),
)


def _bucket_labels(seconds: float) -> list[str]:
    """Cumulative ``le`` labels an observation of ``seconds`` falls into."""
    return [f"{bound:g}" for bound in _BUCKETS if seconds <= bound] + ["+Inf"]


def _error_type(attrs: Mapping[str, Any], operation_type: str, span: ReadableSpan) -> str:
    text = str(attrs.get(K_ERROR_TYPE) or "")
    if not text and span.status is not None:
        text = span.status.description or ""
    for pattern, error_type in _ERROR_KEYWORDS:
        if pattern.search(text):
            return error_type
    return _ERROR_FALLBACK[operation_type]


def derive_agentarts_metrics(span: ReadableSpan, attrs: Mapping[str, Any]):
    """Yield ``(metric, window delta, labels)`` for one projected span."""
    operation = _OPERATIONS.get(attrs.get(K_SPAN_KIND))
    if operation is None:
        return
    operation_type, operation_name = operation
    labels: dict[str, Any] = {L_OPERATION_TYPE: operation_type, L_OPERATION_NAME: operation_name}
    if operation_type == "llm":
        provider = attrs.get(K_PROVIDER_NAME)
        if provider not in (None, "") and str(provider) != str(attrs.get(K_SYSTEM) or ""):
            # Equal to gen_ai.system means the host had no client_provider
            # and fell back to the service name — not a provider.
            labels[L_PROVIDER] = str(provider)
        for key in (K_MODEL_ID, K_RESPONSE_MODEL, K_REQUEST_MODEL):
            if attrs.get(key) not in (None, ""):
                labels[L_TARGET_NAME] = str(attrs[key])
                break
    elif operation_type == "tool":
        tool = attrs.get(K_TOOL_NAME)
        if tool not in (None, ""):
            labels[L_TARGET_NAME] = str(tool)

    yield M_CALL_COUNT, 1, dict(labels)
    status = span.status
    if status is not None and status.status_code == StatusCode.ERROR:
        error_type = _error_type(attrs, operation_type, span)
        yield M_CALL_ERRORS_COUNT, 1, {**labels, L_ERROR_TYPE: error_type}

    start, end = span.start_time, span.end_time
    if start is not None and end is not None and end >= start:
        seconds = (end - start) / 1e9
        yield M_CALL_DURATION_SUM, seconds, dict(labels)
        for le in _bucket_labels(seconds):
            yield M_CALL_DURATION_BUCKET, 1, {**labels, L_BUCKET_LE: le}

    if operation_type != "llm":
        return
    ttft_ms = _as_int(attrs.get(K_TTFT))
    if ttft_ms is not None:
        ttft = ttft_ms / 1000
        yield M_TTFT_SUM, ttft, dict(labels)
        for le in _bucket_labels(ttft):
            yield M_TTFT_BUCKET, 1, {**labels, L_BUCKET_LE: le}
    token_labels = {key: value for key, value in labels.items() if key != L_OPERATION_NAME}
    for key, usage_type in _USAGE_TYPES:
        tokens = _as_int(attrs.get(key))
        if tokens:
            yield M_TOKEN_USAGE, tokens, {**token_labels, L_USAGE_TYPE: usage_type}


__all__ = ["derive_agentarts_metrics"]
