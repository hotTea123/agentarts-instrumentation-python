# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""WindowGaugeMetrics: the reader's collect is the window boundary (spec V1)."""

from __future__ import annotations

import logging
import threading

import pytest
from agentarts_instrumentation.metrics import WindowGaugeMetrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader


def collect(reader) -> dict:
    """``{metric: (unit, [(labels, value)])}`` for one collection cycle."""
    data = reader.get_metrics_data()
    out: dict = {}
    if data is None:
        return out
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                out[m.name] = (m.unit, [(dict(p.attributes), p.value) for p in m.data.data_points])
    return out


@pytest.fixture
def window():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    gauges = WindowGaugeMetrics(provider.get_meter("test"), attributes={"env": "prod"})
    return gauges, reader


def test_snapshot_and_zero(window):
    gauges, reader = window
    gauges.add("calls", 5, {"k": "a"})
    gauges.add("seconds", 1.5, {"k": "a"})
    gauges.add("calls", 2, {"k": "a"})
    first = collect(reader)
    # Empty unit: AOM appends _ratio / _seconds to gauges that carry one.
    assert first["calls"] == ("", [({"env": "prod", "k": "a"}, 7)])
    assert first["seconds"] == ("", [({"env": "prod", "k": "a"}, 1.5)])
    # The window is zeroed: nothing carries into the next cycle, and the
    # SDK does not re-emit the previous value.
    assert collect(reader) == {}
    gauges.add("calls", 1, {"k": "b"})
    assert collect(reader) == {"calls": ("", [({"env": "prod", "k": "b"}, 1)])}


def test_metrics_are_independent(window):
    gauges, reader = window
    gauges.add("a", 1, {"k": "x"})
    gauges.add("b", 2, {"k": "x"})
    assert collect(reader) == {
        "a": ("", [({"env": "prod", "k": "x"}, 1)]),
        "b": ("", [({"env": "prod", "k": "x"}, 2)]),
    }


def test_series_cap_drops_new_sets_and_warns_once(caplog):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    gauges = WindowGaugeMetrics(provider.get_meter("test"), max_series=2)
    with caplog.at_level(logging.WARNING):
        for index in range(5):
            gauges.add("m", 1, {"k": index})
        gauges.add("m", 1, {"k": 0})  # an existing set still counts
    assert len(collect(reader)["m"][1]) == 2
    assert sum("dimension sets" in record.getMessage() for record in caplog.records) == 1


def test_concurrent_adds(window):
    gauges, reader = window

    def worker():
        for _ in range(1000):
            gauges.add("m", 1, {"k": "a"})

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert collect(reader) == {"m": ("", [({"env": "prod", "k": "a"}, 8000)])}
