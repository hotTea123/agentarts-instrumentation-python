# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Metric channel config + official OTLP metric exporter (spec S2).

With ``metrics`` unset nothing on the trace path changes; these tests only
pin the new model, the shared header validation and the TLS inference.
"""

from __future__ import annotations

import pytest
from agentarts_instrumentation.config import ExporterConfig, MetricsConfig
from agentarts_instrumentation.exporter.otlp_metrics import _insecure, build_otlp_metric_exporter
from pydantic import ValidationError


def test_metrics_config_defaults():
    config = MetricsConfig(endpoint="aom-access.example.com")
    assert config.protocol == "grpc"
    assert config.export_interval_ms == 60000
    assert config.export_timeout_ms == 30000
    assert config.headers == {}
    assert config.attributes == {}


def test_metrics_config_rejects_empty_endpoint():
    with pytest.raises(ValidationError):
        MetricsConfig(endpoint="")


@pytest.mark.parametrize("model", [ExporterConfig, MetricsConfig])
def test_headers_reject_control_characters(model):
    for headers in (
        {"authorization": "token\r\nX-Injected: 1"},
        {"authorization": "token\nX-Injected: 1"},
        {"x-api-key": "k\x00v"},
        {"bad\r\nkey": "value"},
    ):
        with pytest.raises(ValidationError, match="control characters"):
            model(endpoint="aom-access.example.com", headers=headers)


def test_exporter_config_metrics_is_optional():
    assert ExporterConfig(endpoint="http://localhost:4318/v1/traces").metrics is None
    metrics = MetricsConfig(endpoint="aom-access.example.com")
    config = ExporterConfig(endpoint="http://localhost:4318/v1/traces", metrics=metrics)
    assert config.metrics is metrics


def test_insecure_inference():
    assert _insecure("https://aom-access.example.com") is False
    assert _insecure("aom-access.example.com:443") is True
    assert _insecure("http://localhost:4318") is True


def test_build_otlp_metric_exporter_picks_protocol():
    pytest.importorskip("opentelemetry.exporter.otlp.proto.grpc.metric_exporter")
    grpc_exporter = build_otlp_metric_exporter(MetricsConfig(endpoint="aom-access.example.com"))
    http_exporter = build_otlp_metric_exporter(
        MetricsConfig(endpoint="http://localhost:4318/v1/metrics", protocol="http")
    )
    assert type(grpc_exporter).__module__.endswith("grpc.metric_exporter")
    assert type(http_exporter).__module__.endswith("http.metric_exporter")
