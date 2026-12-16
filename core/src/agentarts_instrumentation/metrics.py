# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Metric pipeline building blocks (spec §3.3).

``WindowGaugeMetrics`` keeps every metric in process-local window buckets
behind ObservableGauges: the reader's collect is the window boundary, so
every window is snapshotted and zeroed exactly once. ``MetricPipeline``
owns the private MeterProvider that ships those window values to the AOM
channel.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from opentelemetry.metrics import Meter, Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    Gauge,
    Metric,
    MetricExporter,
    MetricReader,
    MetricsData,
    NumberDataPoint,
    PeriodicExportingMetricReader,
    ResourceMetrics,
    ScopeMetrics,
    Sum,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan

from ._version import __version__
from .config import MetricsConfig
from .exporter.otlp_metrics import build_otlp_metric_exporter
from .semconv import REQUIRED_METRIC_LABELS

logger = logging.getLogger(__name__)

#: Per-metric cap on distinct dimension sets per window: tool / model names
#: can be dynamic, and an unbounded set would grow for the process lifetime.
MAX_SERIES_PER_METRIC = 1024


class WindowGaugeMetrics:
    """In-process window counters exported as ObservableGauges.

    ``add`` runs on the export thread; the gauge callback runs on the
    reader's collection thread and takes the whole bucket under the same
    lock, so no window is exported twice and none is lost. A cycle with no
    events yields nothing — the SDK does not re-emit the previous value.

    The unit is empty on purpose: AOM appends a suffix derived from the
    unit (``1`` → ``_ratio``, ``s`` → ``_seconds``), so only an empty unit
    keeps the metric name as the platform queries it (spec §2.1).
    """

    def __init__(
        self,
        meter: Meter,
        attributes: Mapping[str, str] | None = None,
        max_series: int = MAX_SERIES_PER_METRIC,
    ) -> None:
        self._meter = meter
        self._attributes = dict(attributes or {})
        self._max_series = max_series
        self._lock = threading.Lock()
        self._windows: dict[str, dict[tuple, list]] = {}
        self._gauges: dict[str, Any] = {}
        self._overflow_warned: set[str] = set()

    def add(self, name: str, delta: float, dimensions: Mapping[str, Any]) -> None:
        """Count ``delta`` into the current window for one dimension set."""
        key = tuple(sorted(dimensions.items()))
        with self._lock:
            window = self._windows.setdefault(name, {})
            entry = window.get(key)
            if entry is None:
                if len(window) >= self._max_series:
                    if name not in self._overflow_warned:
                        self._overflow_warned.add(name)
                        logger.warning(
                            "metric %s reached %s dimension sets; dropping new ones",
                            name,
                            self._max_series,
                        )
                    return
                window[key] = [dict(dimensions), delta]
            else:
                entry[1] += delta
            if name not in self._gauges:
                self._gauges[name] = self._meter.create_observable_gauge(
                    name, unit="", callbacks=[self._snapshot(name)]
                )

    def _snapshot(self, name: str):
        def callback(options):
            with self._lock:
                window = self._windows.get(name)
                if not window:
                    return
                series = list(window.values())
                window.clear()
            for dims, value in series:
                yield Observation(value, {**self._attributes, **dims})

        return callback


def _without_exemplars(metrics_data: MetricsData) -> MetricsData:
    """Copy of ``metrics_data`` whose gauge / sum points carry no exemplars."""
    resource_metrics = []
    for rm in metrics_data.resource_metrics:
        scope_metrics = []
        for sm in rm.scope_metrics:
            metrics = []
            for metric in sm.metrics:
                data = metric.data
                if isinstance(data, (Gauge, Sum)):
                    points = [
                        NumberDataPoint(
                            attributes=point.attributes,
                            start_time_unix_nano=point.start_time_unix_nano,
                            time_unix_nano=point.time_unix_nano,
                            value=point.value,
                        )
                        for point in data.data_points
                    ]
                    data = (
                        Gauge(data_points=points)
                        if isinstance(data, Gauge)
                        else Sum(
                            data_points=points,
                            aggregation_temporality=data.aggregation_temporality,
                            is_monotonic=data.is_monotonic,
                        )
                    )
                metrics.append(
                    Metric(
                        name=metric.name,
                        description=metric.description,
                        unit=metric.unit,
                        data=data,
                    )
                )
            scope_metrics.append(
                ScopeMetrics(scope=sm.scope, metrics=metrics, schema_url=sm.schema_url)
            )
        resource_metrics.append(
            ResourceMetrics(
                resource=rm.resource, scope_metrics=scope_metrics, schema_url=rm.schema_url
            )
        )
    return MetricsData(resource_metrics=resource_metrics)


class _ExemplarFreeExporter(MetricExporter):
    """Official exporter wrapper that drops exemplars (spec §3.3).

    otel 1.28's official metrics encoder raises on an exemplar without a
    span id, and the window-gauge callback thread never has a span. An
    exemplar on a window aggregate would point at one arbitrary span
    anyway.
    """

    def __init__(self, inner: MetricExporter) -> None:
        super().__init__()
        self._inner = inner

    def export(self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs):
        return self._inner.export(
            _without_exemplars(metrics_data), timeout_millis=timeout_millis, **kwargs
        )

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        return self._inner.force_flush(timeout_millis=timeout_millis)

    def shutdown(self, timeout_millis: float = 30_000, **kwargs) -> None:
        self._inner.shutdown(timeout_millis=timeout_millis, **kwargs)


#: ``(span, attrs) -> [(metric name, window delta, labels)]``.
MetricDerivation = Callable[
    [ReadableSpan, Mapping[str, Any]], Iterable[tuple[str, float, Mapping[str, Any]]]
]

_METRIC_DERIVATIONS: dict[str, MetricDerivation] = {}


def register_metric_derivation(name: str, derivation: MetricDerivation) -> None:
    """Register a preset's metric derivation (last registration wins)."""
    _METRIC_DERIVATIONS[name] = derivation


def get_metric_derivation(name: str) -> MetricDerivation:
    """Resolve a preset name to its metric derivation.

    Raises ValueError when nothing is registered — the caller learns at
    construction time instead of running an empty metric channel.
    """
    try:
        return _METRIC_DERIVATIONS[name]
    except KeyError:
        available = ", ".join(sorted(_METRIC_DERIVATIONS)) or "none"
        raise ValueError(
            f"unknown projection preset {name!r}: no metric derivation registered under this "
            f"name (available: {available}). The 'agentarts' preset is provided by "
            f"agentarts-instrumentation-openjiuwen — install it and import "
            f"agentarts_instrumentation.openjiuwen."
        ) from None


class MetricPipeline:
    """Private MeterProvider fed by the trace export path.

    The derivation turns each projected span into window deltas kept in
    :class:`WindowGaugeMetrics`; the periodic reader and the official OTLP
    exporter ship them to the AOM channel once per window. The global
    meter provider is never touched. ``reader`` exists for tests (e.g.
    ``InMemoryMetricReader``).
    """

    def __init__(
        self,
        config: MetricsConfig,
        service_name: str,
        derivation: MetricDerivation,
        reader: MetricReader | None = None,
    ) -> None:
        missing = [label for label in REQUIRED_METRIC_LABELS if not config.attributes.get(label)]
        if missing:
            # The platform filters data without these; failing here beats
            # exporting a channel that silently goes nowhere.
            raise ValueError(f"metrics attributes miss required label(s): {', '.join(missing)}")
        if reader is None:
            reader = PeriodicExportingMetricReader(
                _ExemplarFreeExporter(build_otlp_metric_exporter(config)),
                export_interval_millis=config.export_interval_ms,
                export_timeout_millis=config.export_timeout_ms,
            )
        self._provider = MeterProvider(
            metric_readers=[reader],
            resource=Resource.create({"service.name": service_name} if service_name else {}),
        )
        self._derivation = derivation
        self._window = WindowGaugeMetrics(
            self._provider.get_meter("agentarts_instrumentation", __version__),
            config.attributes,
        )

    def observe(self, span: ReadableSpan) -> None:
        """Record one projected span (called on the export thread)."""
        attrs = span.attributes or {}
        for name, delta, dims in self._derivation(span, attrs):
            self._window.add(name, delta, dims)

    def shutdown(self) -> None:
        """Final collect + export of the last window, then close the channel."""
        try:
            self._provider.shutdown()
        except Exception as exc:  # noqa: BLE001 - shutdown must stay idempotent
            logger.warning("metric pipeline shutdown failed: %s", exc)


__all__ = [
    "MAX_SERIES_PER_METRIC",
    "MetricDerivation",
    "MetricPipeline",
    "WindowGaugeMetrics",
    "get_metric_derivation",
    "register_metric_derivation",
]
