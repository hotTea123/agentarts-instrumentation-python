# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""MetricPipeline, the export-path metric hooks and factory wiring (spec V1)."""

from __future__ import annotations

import logging

import pytest
from agentarts_instrumentation import MetricsConfig
from agentarts_instrumentation.config import ExporterConfig, Projection
from agentarts_instrumentation.exporter.buffer import BufferedOtlpExporter
from agentarts_instrumentation.exporter.transform import TransformingSpanExporter
from agentarts_instrumentation.factory import build_exporter
from agentarts_instrumentation.metrics import (
    MetricPipeline,
    _ExemplarFreeExporter,
    register_metric_derivation,
)
from agentarts_instrumentation.projection import register_derivation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    InMemoryMetricReader,
    MetricExporter,
    MetricExportResult,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import Status, StatusCode

STATIC = {"env": "prod", "namespace": "ns", "app_name": "app", "agent_name": "agent-1"}


def _derivation(span, attrs):
    ok = {"gen_ai.call.status": span.status is None or span.status.status_code != StatusCode.ERROR}
    for key, value in attrs.items():
        if key.startswith("count."):
            yield key, int(value), ok
        elif key.startswith("seconds."):
            yield key, float(value), ok


register_metric_derivation("test-metrics", _derivation)
register_derivation("test-metrics", lambda span, attrs, projection: None)


def _points(metrics_data) -> dict:
    out = {}
    for rm in metrics_data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                out[m.name] = [(dict(p.attributes), p.value) for p in m.data.data_points]
    return out


class _RecordingSpanExporter(SpanExporter):
    def __init__(self) -> None:
        self.exported: list = []
        self.shutdown_count = 0

    def export(self, spans):
        self.exported.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self.shutdown_count += 1


class _RecordingMetricExporter(MetricExporter):
    def __init__(self) -> None:
        super().__init__()
        self.exports: list = []

    def export(self, metrics_data, timeout_millis=10_000, **kwargs):
        self.exports.append(metrics_data)
        return MetricExportResult.SUCCESS

    def force_flush(self, timeout_millis=10_000) -> bool:
        return True

    def shutdown(self, timeout_millis=30_000, **kwargs) -> None:
        pass


def _metrics_config(**overrides) -> MetricsConfig:
    return MetricsConfig(endpoint="aom-access.example.com", attributes=STATIC, **overrides)


def test_pipeline_records_window_values(make_span):
    reader = InMemoryMetricReader()
    pipeline = MetricPipeline(_metrics_config(), "AgentArts.agent-1.default", _derivation, reader=reader)
    pipeline.observe(
        make_span(
            attributes={"count.a": 2, "seconds.d": 0.5},
            status=Status(StatusCode.ERROR),
        )
    )
    points = _points(reader.get_metrics_data())
    dims = {**STATIC, "gen_ai.call.status": False}
    assert points["count.a"] == [(dims, 2)]
    assert points["seconds.d"] == [(dims, 0.5)]
    pipeline.shutdown()


def test_shutdown_exports_the_last_window(make_span):
    recorder = _RecordingMetricExporter()
    reader = PeriodicExportingMetricReader(
        recorder, export_interval_millis=600_000, export_timeout_millis=5_000
    )
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation, reader=reader)
    pipeline.observe(make_span(attributes={"count.a": 4}))
    pipeline.shutdown()
    assert len(recorder.exports) == 1
    assert _points(recorder.exports[0])["count.a"] == [({**STATIC, "gen_ai.call.status": True}, 4)]


def test_missing_required_label_fails_fast():
    with pytest.raises(ValueError, match="env, app_name, agent_name"):
        MetricPipeline(
            MetricsConfig(endpoint="aom-access.example.com", attributes={"namespace": "ns"}),
            "svc",
            _derivation,
            reader=InMemoryMetricReader(),
        )


def test_build_exporter_rejects_preset_without_metric_derivation():
    with pytest.raises(ValueError, match="no metric derivation"):
        build_exporter(
            ExporterConfig(
                endpoint="http://localhost:4318/v1/traces",
                metrics=_metrics_config(),
            )
        )


def test_build_exporter_without_metrics_is_unchanged():
    plain = build_exporter(ExporterConfig(endpoint="http://localhost:4318/v1/traces"))
    projected = build_exporter(
        ExporterConfig(
            endpoint="http://localhost:4318/v1/traces", projection=Projection(drop=["secret*"])
        )
    )
    try:
        assert isinstance(plain, BufferedOtlpExporter)
        assert isinstance(projected, TransformingSpanExporter)
        assert projected._on_span is None
        assert projected._on_shutdown is None
    finally:
        plain.shutdown()
        projected.shutdown()


def test_build_exporter_wires_metric_hooks():
    pytest.importorskip("opentelemetry.exporter.otlp.proto.grpc.metric_exporter")
    exporter = build_exporter(
        ExporterConfig(
            endpoint="http://localhost:4318/v1/traces",
            projection=Projection(preset="test-metrics"),
            metrics=_metrics_config(),
        )
    )
    try:
        assert isinstance(exporter, TransformingSpanExporter)
        assert exporter._on_span is not None
        assert exporter._on_shutdown is not None
    finally:
        exporter.shutdown()


def test_observer_failure_never_blocks_export(caplog, make_span):
    inner = _RecordingSpanExporter()
    seen: list = []

    def observer(span):
        seen.append(span.name)
        raise RuntimeError("boom")

    exporter = TransformingSpanExporter(inner, transform=lambda span: span, on_span=observer)
    with caplog.at_level(logging.WARNING):
        exporter.export([make_span(name="a"), make_span(name="b")])
    assert [span.name for span in inner.exported] == ["a", "b"]
    assert seen == ["a", "b"]
    assert sum("metric observer failed" in record.getMessage() for record in caplog.records) == 1


def test_filtered_spans_are_not_observed(make_span):
    inner = _RecordingSpanExporter()
    seen: list = []
    exporter = TransformingSpanExporter(
        inner,
        transform=lambda span: None if span.name == "drop" else span,
        on_span=seen.append,
    )
    exporter.export([make_span(name="drop"), make_span(name="keep")])
    assert [span.name for span in inner.exported] == ["keep"]
    assert [span.name for span in seen] == ["keep"]


def test_on_shutdown_runs_after_the_wrapped_exporter():
    order: list = []

    class _Inner(SpanExporter):
        def export(self, spans):
            return SpanExportResult.SUCCESS

        def shutdown(self) -> None:
            order.append("inner")

    exporter = TransformingSpanExporter(
        _Inner(), transform=lambda span: span, on_shutdown=lambda: order.append("metrics")
    )
    exporter.shutdown()
    assert order == ["inner", "metrics"]


def test_exemplar_free_exporter_drops_exemplars():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    counter = provider.get_meter("test").create_counter("c")
    tracer = TracerProvider().get_tracer("test")
    with tracer.start_as_current_span("s"):
        counter.add(1, {"k": "a"})
    data = reader.get_metrics_data()
    point = data.resource_metrics[0].scope_metrics[0].metrics[0].data.data_points[0]
    assert point.exemplars  # a real one; 1.28's encoder chokes when its ids are empty
    inner = _RecordingMetricExporter()
    _ExemplarFreeExporter(inner).export(data)
    forwarded = inner.exports[0].resource_metrics[0].scope_metrics[0].metrics[0].data.data_points[0]
    assert not getattr(forwarded, "exemplars", ())
    assert forwarded.value == 1
    assert dict(forwarded.attributes) == {"k": "a"}


def test_default_reader_wraps_the_official_exporter(monkeypatch, make_span):
    inner = _RecordingMetricExporter()
    monkeypatch.setattr(
        "agentarts_instrumentation.metrics.build_otlp_metric_exporter", lambda config: inner
    )
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation)
    pipeline.observe(make_span(attributes={"count.a": 1}))
    pipeline.shutdown()
    assert len(inner.exports) == 1
