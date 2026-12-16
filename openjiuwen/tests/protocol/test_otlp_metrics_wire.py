# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Metric wire verification: real derivation + real official exporter →
local mock AOM receiver.

Proves the whole metric path without a host: projected clones feed the
``agentarts`` derivation, the window gauges carry one window's values, the
official OTLP gRPC exporter serializes them, and the receiver decodes the
ExportMetricsServiceRequest (names verbatim, gauge type, empty unit, labels,
auth metadata, service.name, no exemplars).
"""

from __future__ import annotations

import json
from concurrent import futures

import agentarts_instrumentation.openjiuwen  # noqa: F401 - registers the agentarts derivations
import grpc
import pytest
from agentarts_instrumentation.config import MetricsConfig, Projection
from agentarts_instrumentation.metrics import MetricPipeline
from agentarts_instrumentation.openjiuwen.metrics import derive_agentarts_metrics
from agentarts_instrumentation.projection import project_span
from opentelemetry.proto.collector.metrics.v1 import (
    metrics_service_pb2,
    metrics_service_pb2_grpc,
)


@pytest.fixture
def metrics_receiver():
    """Local mock AOM OTLP/gRPC receiver recording metadata and requests."""
    received: list = []

    class _Servicer(metrics_service_pb2_grpc.MetricsServiceServicer):
        def Export(self, request, context):
            received.append((dict(context.invocation_metadata()), request))
            return metrics_service_pb2.ExportMetricsServiceResponse()

    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    metrics_service_pb2_grpc.add_MetricsServiceServicer_to_server(_Servicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    yield port, received
    server.stop(0)


def _attrs(point) -> dict:
    return {kv.key: getattr(kv.value, kv.value.WhichOneof("value")) for kv in point.attributes}


def _decode(request) -> dict:
    out = {}
    for rm in request.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                out[m.name] = {
                    "type": m.WhichOneof("data"),
                    "unit": m.unit,
                    "points": [
                        {
                            "attrs": _attrs(p),
                            "value": getattr(p, p.WhichOneof("value")),
                            "exemplars": len(p.exemplars),
                        }
                        for p in m.gauge.data_points
                    ],
                }
    return out


def test_agentarts_metrics_on_the_wire(metrics_receiver, make_span):
    port, received = metrics_receiver
    endpoint = f"127.0.0.1:{port}"
    static = {"env": "prod", "namespace": "ns", "app_name": "app", "agent_name": "agent-1"}
    pipeline = MetricPipeline(
        MetricsConfig(
            endpoint=endpoint,
            headers={
                "authorization": "Bearer test-access-code",
                "projectid": "project-1",
                "promid": "prom-1",
            },
            attributes=static,
        ),
        "AgentArts.agent-1.default",
        derive_agentarts_metrics,
    )
    projection = Projection(preset="agentarts")
    for raw in (
        make_span(name="agent.main.s1", attributes={"openjiuwen.trace.root": True}),
        make_span(
            name="llm",
            attributes={
                "gen_ai.operation.name": "chat",
                "gen_ai.system": "openjiuwen",
                "gen_ai.provider.name": "deepseek",
                "gen_ai.request.model": "deepseek-v4",
                "gen_ai.response.model": "deepseek-v4-2026",
                "gen_ai.usage.input_tokens": 100,
                "gen_ai.usage.output_tokens": 20,
                "gen_ai.usage.cache_read.input_tokens": 10,
                "gen_ai.usage.cache_write.input_tokens": 2,
                "openjiuwen.gen_ai.response.time_to_first_token_ms": 302.8,
            },
        ),
        make_span(
            name="tool.read",
            attributes={
                "gen_ai.tool.name": "read_file",
                "gen_ai.tool.call.arguments": json.dumps(
                    {"file_path": "/work/skills/pdf/SKILL.md"}
                ),
            },
        ),
    ):
        clone = project_span(raw, projection)
        assert clone is not None
        pipeline.observe(clone)
    pipeline.shutdown()  # final collect + export of the window

    assert len(received) == 1
    metadata, request = received[0]
    assert metadata["authorization"] == "Bearer test-access-code"
    assert metadata["projectid"] == "project-1"
    assert metadata["promid"] == "prom-1"
    assert _attrs(request.resource_metrics[0].resource)["service.name"] == "AgentArts.agent-1.default"

    wire = _decode(request)
    assert set(wire) == {
        "genai_call_count",
        "genai_call_duration_seconds_sum",
        "genai_call_seconds_bucket",
        "genai_time_to_first_token_seconds_sum",
        "genai_time_to_first_token_seconds_bucket",
        "genai_token_usage_count",
    }
    for metric in wire.values():
        assert metric["type"] == "gauge"
        assert metric["unit"] == ""
        assert all(point["exemplars"] == 0 for point in metric["points"])

    agent = {**static, "gen_ai_operation_type": "agent", "gen_ai_operation_name": "invoke_agent"}
    llm = {
        **static,
        "gen_ai_operation_type": "llm",
        "gen_ai_operation_name": "chat",
        "provider": "deepseek",
        "target_name": "deepseek-v4-2026",
    }
    tool = {
        **static,
        "gen_ai_operation_type": "tool",
        "gen_ai_operation_name": "execute_tool",
        "target_name": "read_file",
    }

    def points(name):
        return sorted(
            wire[name]["points"], key=lambda point: point["attrs"]["gen_ai_operation_type"]
        )

    calls = points("genai_call_count")
    assert [(point["attrs"], point["value"]) for point in calls] == [(agent, 1), (llm, 1), (tool, 1)]
    durations = points("genai_call_duration_seconds_sum")
    assert [point["attrs"] for point in durations] == [agent, llm, tool]
    assert [point["value"] for point in durations] == pytest.approx([1e-9, 1e-9, 1e-9])
    buckets = wire["genai_call_seconds_bucket"]["points"]
    assert len(buckets) == 3 * 15
    assert all(point["value"] == 1 for point in buckets)
    agent_buckets = [point for point in buckets if point["attrs"]["gen_ai_operation_type"] == "agent"]
    assert {point["attrs"]["le"] for point in agent_buckets} == {
        "0.01", "0.02", "0.04", "0.08", "0.16", "0.32", "0.64", "1.28",
        "2.56", "5.12", "10.24", "20.48", "40.96", "81.92", "+Inf",
    }
    assert points("genai_time_to_first_token_seconds_sum") == [
        {"attrs": llm, "value": pytest.approx(0.303), "exemplars": 0}
    ]
    # TTFT 0.303 s: every bucket from 0.32 up, plus +Inf.
    assert len(wire["genai_time_to_first_token_seconds_bucket"]["points"]) == 10
    token_labels = {key: value for key, value in llm.items() if key != "gen_ai_operation_name"}
    tokens = sorted(
        wire["genai_token_usage_count"]["points"], key=lambda point: point["attrs"]["usage_type"]
    )
    assert [(point["attrs"], point["value"]) for point in tokens] == [
        ({**token_labels, "usage_type": "cache_creation"}, 2),
        ({**token_labels, "usage_type": "cache_read"}, 10),
        ({**token_labels, "usage_type": "input"}, 100),
        ({**token_labels, "usage_type": "output"}, 20),
    ]
