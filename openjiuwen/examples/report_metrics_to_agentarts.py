# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""AgentArts metric connectivity test (trace chain + metric channel).

Emits one synthetic openjiuwen-shaped trace (AGENT root -> LLM + TOOL with
skill) through the SDK exporter and shuts the provider down, which flushes
the last metric window. The metric channel is a separate AOM endpoint with
its own access code / project / prom id; without those four variables and
the three required public labels only the trace is reported.

Usage:
    set agentarts_agentops_apm_token=...            # trace token
    set agent_resource_id=...                       # agent id
    set agentarts_agentops_aom_exporter_endpoint=https://aom-access.cn-southwest-2.myhuaweicloud.com
    set agentarts_agentops_aom_access_code=...
    set agentarts_project_id=...
    set agentarts_agentops_aom_prometheus_id=...
    set agentarts_deploy_env=prod
    set agentarts_namespace=...
    set agentarts_app_name=...
    python openjiuwen/examples/report_metrics_to_agentarts.py
"""

from __future__ import annotations

import json
import os

import agentarts_instrumentation.openjiuwen  # noqa: E402, F401 - registers the agentarts derivations

# Requires the workspace packages to be installed (uv sync, or
# pip install -e core -e openjiuwen).
from agentarts_instrumentation import (  # noqa: E402
    ExporterConfig,
    MetricsConfig,
    Projection,
    build_exporter,
)
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.trace import Status, StatusCode  # noqa: E402


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def main() -> None:
    agent_id = _env("agent_resource_id")
    trace_token = _env("agentarts_agentops_apm_token")
    if not agent_id or not trace_token:
        raise SystemExit("Missing agent_resource_id / agentarts_agentops_apm_token")

    common = {"gen_ai.resource.id": agent_id, "gen_ai.resource.type": "agent"}
    endpoint = _env("agentarts_agentops_aom_exporter_endpoint")
    access_code = _env("agentarts_agentops_aom_access_code")
    project_id = _env("agentarts_project_id")
    prom_id = _env("agentarts_agentops_aom_prometheus_id")
    labels = {
        "env": _env("agentarts_deploy_env"),
        "namespace": _env("agentarts_namespace"),
        "app_name": _env("agentarts_app_name"),
        "agent_name": _env("agentarts_agent_name") or agent_id,
    }
    metrics = None
    if endpoint and access_code and project_id and prom_id and all(labels.values()):
        metrics = MetricsConfig(
            endpoint=endpoint,
            # gRPC metadata keys must be lowercase (the DSH probe's header form).
            headers={
                "authorization": f"Bearer {access_code}",
                "projectid": project_id,
                "promid": prom_id,
            },
            attributes=labels,
        )
    else:
        print("metric variables incomplete: reporting the trace only")

    exporter = build_exporter(
        ExporterConfig(
            endpoint=_env("agentarts_agentops_apm_exporter_endpoint")
            or "https://apm-access.cn-southwest-2.myhuaweicloud.com",
            protocol="grpc",
            headers={"authentication": trace_token},
            projection=Projection(
                preset="agentarts",
                service_name=f"AgentArts.{agent_id}.default",
                attributes=common,
            ),
            metrics=metrics,
        )
    )
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("agentarts-metrics-connectivity")

    with tracer.start_as_current_span("agent.main.metric-test") as root:
        root.set_attribute("openjiuwen.trace.root", True)
        root.set_attribute("openjiuwen.agent.mode", "main")
        with tracer.start_as_current_span("llm") as llm:
            llm.set_attribute("gen_ai.operation.name", "chat")
            llm.set_attribute("gen_ai.system", "openjiuwen")
            llm.set_attribute("gen_ai.provider.name", "demo-provider")
            llm.set_attribute("gen_ai.request.model", "demo-model")
            llm.set_attribute("gen_ai.usage.input_tokens", 100)
            llm.set_attribute("gen_ai.usage.output_tokens", 20)
            llm.set_status(Status(StatusCode.OK))
        with tracer.start_as_current_span("tool.read") as tool:
            tool.set_attribute("gen_ai.tool.name", "read_file")
            tool.set_attribute(
                "gen_ai.tool.call.arguments",
                json.dumps({"file_path": "/work/skills/demo/SKILL.md"}),
            )
            tool.set_status(Status(StatusCode.OK))

    # Drains the trace queue, then flushes the last metric window.
    provider.shutdown()
    print("reported one trace; metric channel:", "on" if metrics else "off")


if __name__ == "__main__":
    main()
