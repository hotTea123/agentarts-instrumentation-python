# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Official OTLP metric exporter construction (the AOM channel).

Same protocol / TLS inference as the trace exporter (exporter/otlp.py):
``https://`` endpoints get a secure channel, bare ``host:port`` endpoints
plaintext.
"""

from __future__ import annotations

from opentelemetry.sdk.metrics.export import MetricExporter

from ..config import MetricsConfig


def _insecure(endpoint: str) -> bool:
    """Plaintext channel unless the endpoint explicitly asks for TLS."""
    return not endpoint.startswith("https://")


def build_otlp_metric_exporter(config: MetricsConfig) -> MetricExporter:
    """Build the official OTLP metric exporter (timeout in seconds)."""
    timeout = config.export_timeout_ms / 1000.0
    if config.protocol == "http":
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter as HttpExporter,
        )

        return HttpExporter(
            endpoint=config.endpoint,
            headers=dict(config.headers),
            timeout=timeout,
        )
    from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
        OTLPMetricExporter as GrpcExporter,
    )

    return GrpcExporter(
        endpoint=config.endpoint,
        insecure=_insecure(config.endpoint),
        headers=dict(config.headers),
        timeout=timeout,
    )


__all__ = ["build_otlp_metric_exporter"]
