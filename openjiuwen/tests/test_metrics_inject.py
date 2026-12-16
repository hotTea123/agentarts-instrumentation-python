# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Probe metric wiring: access settings → MetricsConfig (spec V3).

The trace channel is unaffected whenever the metric channel stays off.
"""

from __future__ import annotations

import agentarts_instrumentation.openjiuwen.inject as inj
import pytest
from agentarts_instrumentation import MetricsConfig
from agentarts_instrumentation.metrics import MetricPipeline
from opentelemetry.sdk.metrics.export import InMemoryMetricReader


def _settings(**overrides) -> dict:
    settings = {
        inj.ENV_METRIC_ENDPOINT: "https://aom-access.cn-southwest-2.myhuaweicloud.com",
        inj.ENV_METRIC_TOKEN: "access-code",
        inj.ENV_PROJECT_ID: "project-1",
        inj.ENV_METRIC_PROM_ID: "prom-1",
        inj.ENV_DEPLOY_ENV: "prod",
        inj.ENV_NAMESPACE: "ns",
        inj.ENV_APP_NAME: "app",
    }
    settings.update(overrides)
    return settings


def test_metrics_config_from_complete_settings():
    config = inj._metrics_config(_settings(), "agent-1")
    assert isinstance(config, MetricsConfig)
    assert config.endpoint == "https://aom-access.cn-southwest-2.myhuaweicloud.com"
    assert config.protocol == "grpc"
    assert config.headers == {
        "authorization": "Bearer access-code",
        "projectid": "project-1",
        "promid": "prom-1",
    }
    assert config.attributes == {
        "env": "prod",
        "namespace": "ns",
        "app_name": "app",
        "agent_name": "agent-1",
    }


def test_optional_labels_are_added_when_set():
    config = inj._metrics_config(
        _settings(
            **{
                inj.ENV_AGENT_NAME: "My Agent",
                inj.ENV_REGION: "cn-southwest-2",
                inj.ENV_AGENT_VERSION: "1.2.3",
                inj.ENV_TENANT_ID: "tenant-1",
            }
        ),
        "agent-1",
    )
    assert config.attributes == {
        "env": "prod",
        "namespace": "ns",
        "app_name": "app",
        "agent_name": "My Agent",
        "region": "cn-southwest-2",
        "agent_version": "1.2.3",
        "tenant_id": "tenant-1",
    }


def test_probe_config_satisfies_the_required_labels():
    pipeline = MetricPipeline(
        inj._metrics_config(_settings(), "agent-1"),
        "svc",
        lambda span, attrs: (),
        reader=InMemoryMetricReader(),
    )
    pipeline.shutdown()


def test_metrics_off_without_any_metric_variable():
    assert inj._metrics_config({}, "agent-1") is None


@pytest.mark.parametrize(
    "missing",
    [
        inj.ENV_METRIC_ENDPOINT,
        inj.ENV_METRIC_TOKEN,
        inj.ENV_PROJECT_ID,
        inj.ENV_METRIC_PROM_ID,
        inj.ENV_DEPLOY_ENV,
        inj.ENV_NAMESPACE,
        inj.ENV_APP_NAME,
    ],
)
def test_metrics_off_when_incomplete(missing):
    settings = _settings()
    del settings[missing]
    assert inj._metrics_config(settings, "agent-1") is None


@pytest.mark.parametrize("value", ["false", "0", "no", "off", "OFF"])
def test_metrics_off_by_switch(value):
    assert inj._metrics_config(_settings(**{inj.ENV_AOM_ENABLE: value}), "agent-1") is None


def test_metrics_on_with_explicit_switch():
    assert inj._metrics_config(_settings(**{inj.ENV_AOM_ENABLE: "true"}), "agent-1") is not None
