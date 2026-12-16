# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""AgentArts official access credential resolution.

Official access variables (issued by the console access guide; aligned
2026-11-20). Values can come from the process environment or from an
env file — ``agentarts_env_file`` when set, else a framework-supplied
default (e.g. the host's own env file); the process environment wins.
Framework packs consume these to arm their runtime injection.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

#: AgentArts official access variables (issued by the console access
#: guide; aligned 2026-11-20). Can be carried by process environment
#: or by an env file — ``agentarts_env_file`` when set, else the
#: framework-supplied default; process environment wins.
ENV_TOKEN = "agentarts_agentops_apm_token"
ENV_ENDPOINT = "agentarts_agentops_apm_exporter_endpoint"
ENV_RESOURCE_ID = "agent_resource_id"
ENV_RESOURCE_TYPE = "resource_type"
ENV_DOMAIN_ID = "agent_domain_id"
ENV_PROJECT_ID = "agentarts_project_id"
ENV_APM_ENABLE = "agentarts_agentops_otel_agent_apm_enable"
#: Display-only variables (probe-owned, no official counterpart).
ENV_AGENT_NAME = "agentarts_agent_name"
ENV_USER_ID = "agentarts_user_id"
ENV_FILE = "agentarts_env_file"
ENV_AGENTSIGHT_ENABLED = "agentsight_tool_enhancement_enabled"
ENV_AGENTSIGHT_MARKER = "agentsight_marker_library"

#: Metric (AOM) channel variables — the access-guide names, as used by the
#: DSH probe's config.
ENV_METRIC_ENDPOINT = "agentarts_agentops_aom_exporter_endpoint"
ENV_METRIC_TOKEN = "agentarts_agentops_aom_access_code"
ENV_METRIC_PROM_ID = "agentarts_agentops_aom_prometheus_id"
ENV_AOM_ENABLE = "agentarts_agentops_otel_agent_aom_enable"

#: Public metric labels (probe-owned names): ``env`` / ``namespace`` /
#: ``app_name`` are required by the platform, the rest are optional.
ENV_DEPLOY_ENV = "agentarts_deploy_env"
ENV_NAMESPACE = "agentarts_namespace"
ENV_APP_NAME = "agentarts_app_name"
ENV_REGION = "agentarts_region"
ENV_AGENT_VERSION = "agentarts_agent_version"
ENV_TENANT_ID = "agentarts_tenant_id"

#: Default AgentArts access gateway (cn-southwest-2); AgentArts only
#: exposes a gRPC channel there (measured 2026-11).
DEFAULT_ENDPOINT = "https://apm-access.cn-southwest-2.myhuaweicloud.com"

#: Variable names considered when resolving settings.
_SETTINGS_KEYS = (
    ENV_AGENTSIGHT_ENABLED,
    ENV_AGENTSIGHT_MARKER,
    ENV_TOKEN,
    ENV_ENDPOINT,
    ENV_RESOURCE_ID,
    ENV_RESOURCE_TYPE,
    ENV_DOMAIN_ID,
    ENV_PROJECT_ID,
    ENV_APM_ENABLE,
    ENV_AGENT_NAME,
    ENV_USER_ID,
    ENV_METRIC_ENDPOINT,
    ENV_METRIC_TOKEN,
    ENV_METRIC_PROM_ID,
    ENV_AOM_ENABLE,
    ENV_DEPLOY_ENV,
    ENV_NAMESPACE,
    ENV_APP_NAME,
    ENV_REGION,
    ENV_AGENT_VERSION,
    ENV_TENANT_ID,
)


def _lookup(source: Mapping[str, str], key: str) -> str:
    """Case-insensitive lookup: exact spelling first, then a folded scan.

    Official access variables are lowercase while probe-owned ones are
    uppercase; requiring an exact case per name is a needless trap (and
    Windows already folds, so behavior would differ across platforms).
    """
    if key in source:
        return source[key]
    folded = key.casefold()
    for name, value in source.items():
        if name.casefold() == folded:
            return value
    return ""


def env_value(name: str, default: str = "") -> str:
    """Read a probe variable from the process environment, case-insensitively."""
    return _lookup(os.environ, name) or default


def _read_env_file(path: str) -> dict[str, str]:
    """Minimal .env parser: ``KEY=VALUE`` lines, skip comments/blanks;
    first occurrence wins for duplicate keys.

    Quote handling is unified with python-dotenv: a matched pair of
    surrounding single/double quotes is stripped, so the same file can
    mix quoted values (the host's dotenv templates) and bare values
    (the official access guide) and both parse identically. No full
    dotenv semantics (interpolation/multiline) — access config is all
    single-line KV. ``utf-8-sig`` tolerates BOM written by Windows
    Notepad.
    """
    settings: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8-sig") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                settings.setdefault(key.strip(), value)
    except OSError:
        pass
    return settings


def _load_settings(default_env_file: str = "") -> dict[str, str]:
    """Resolve access config: process environment first, then an env
    file — ``agentarts_env_file`` when set, otherwise the
    framework-supplied ``default_env_file`` (e.g. the host's own
    official env file); a user-specified file replaces the default
    entirely. Both files parse identically.

    Returns **resolved key-values** (not the full source map): each key
    keeps the first source that hit (env var > env file), values are
    stripped. Keys that hit nothing are absent from the result.
    """
    env_file = _lookup(os.environ, ENV_FILE).strip() or default_env_file
    file_settings = _read_env_file(env_file) if env_file else {}
    settings: dict[str, str] = {}
    for key in _SETTINGS_KEYS:
        for source in (os.environ, file_settings):
            value = _lookup(source, key).strip()
            if value:
                settings[key] = value
                break
    return settings
