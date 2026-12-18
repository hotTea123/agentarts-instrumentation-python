# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional synchronous tool-span correlation. No exporter or network I/O."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from opentelemetry.sdk.trace import SpanProcessor
from opentelemetry.trace import Span, Status, StatusCode, TraceFlags

from . import _execution

_LOG = logging.getLogger(__name__)
_TASK, _CHILD, _THREAD = 1, 2, 3  # enum async_correlation_source in process.h
_U64 = ctypes.c_uint64
_BYTES = ctypes.POINTER(ctypes.c_ubyte)


def _resource_bytes(value: str | None, limit: int) -> bytes | None:
    # Never report a truncated identity, including a partial UTF-8 character.
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    try:
        data = value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return data if len(data) <= limit else None


def _worker_resource(resource_id, resource_type):
    if resource_id is None and resource_type is None:
        # Manual registration uses the same precedence as automatic injection.
        try:
            from agentarts_instrumentation.credentials import load_access_settings

            settings = load_access_settings(str(Path.home() / ".jiuwenswarm" / "config" / ".env"))
            resource_id, resource_type = settings.resource_id, settings.resource_type
        except Exception:
            _LOG.warning("AgentSight worker resource settings unavailable")
            return None, None
    return _resource_bytes(resource_id, 255), _resource_bytes(resource_type or "agent", 63)


class _Marker:
    def __init__(self, path: str):
        if not Path(path).is_absolute():
            raise ValueError("agentsight_marker_library must be an absolute path")
        library = ctypes.CDLL(path)
        version = library.agentsight_tool_marker_abi_version
        version.argtypes = []
        version.restype = ctypes.c_uint32
        if version() != 2:
            raise ValueError("AgentSight requires marker ABI 2")
        self.bind = library.agentsight_tool_context_bind
        self.bind.argtypes = [_U64, _BYTES, _BYTES, _U64]
        self.unbind = library.agentsight_tool_context_unbind
        self.unbind.argtypes = [_U64, _BYTES]
        self.switch = library.agentsight_tool_context_switch
        self.switch.argtypes = [_U64, _U64, _BYTES, _U64]
        self.resource = getattr(library, "agentsight_tool_resource", None)
        if self.resource is not None:
            self.resource.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
            self.resource.restype = ctypes.c_int
        for function in (self.bind, self.unbind, self.switch):
            function.restype = ctypes.c_int


@dataclass(eq=False)
class _Binding:
    key: tuple[int, int]
    # A suspended stream can resume on a different Task. Its binding belongs
    # to the original owner until the stream completes or is closed.
    task: asyncio.Task | None
    span_bytes: ctypes.Array
    span: Span | None
    borrowed: bool

    @property
    def active(self):
        return self.span is not None

    @property
    def name(self):
        name = self.span.name
        return name.split("." if name.startswith("tool.") else " ", 1)[1]

    def detach(self):
        """Pop only our own Jiuwen span, leaving unrelated callbacks alone."""
        from openjiuwen.extensions.observability import span_context

        if (
            self.borrowed
            or not self.active
            or span_context.get_current_tool_span() is not self.span
        ):
            return False
        popped = span_context.pop_tool_span(self.name)
        if popped is self.span:
            return True
        if popped is not None:
            span_context.push_tool_span(self.name, popped)
        return False


class AgentSightSpanProcessor(SpanProcessor):
    """Register once via init_observability(additional_span_processors=...)."""

    def __init__(
        self, marker_library: str, *, resource_id: str | None = None, resource_type: str | None = None
    ):
        self._marker = None
        self._pid = os.getpid()
        self._lock = threading.RLock()
        self._live: dict[tuple[int, int], _Binding] = {}
        self._stack: ContextVar[tuple[_Binding, ...]] = ContextVar("agentsight", default=())
        self._closed = False
        try:
            marker = _Marker(marker_library)
            self._declare_resource = getattr(marker, "resource", None)
            if self._declare_resource is not None:
                self._resource = _worker_resource(resource_id, resource_type)
            _execution.install(self)
            self._marker = marker
        except Exception as exc:
            _LOG.warning("AgentSight enhancement unavailable: %s", exc)

    @property
    def closed(self):
        return self._closed

    @property
    def available(self):
        return self._marker is not None and not self._closed and os.getpid() == self._pid

    def _switch(self, binding, task=None):
        if not self.available:
            return
        try:
            owner = binding.task if binding and binding.active else None
            _execution._local.selected = owner is not None
            if owner is None:
                rc = self._marker.switch(0, 0, None, 0)
            else:
                source = _THREAD if task is None else (_TASK if task is owner else _CHILD)
                rc = self._marker.switch(
                    id(owner if task is None else task), id(owner), binding.span_bytes, source
                )
            if rc:
                _LOG.warning("AgentSight switch failed (%s)", rc)
        except Exception as exc:
            _LOG.warning("AgentSight switch unavailable: %s", exc)

    def _current(self, context=None):
        stack = self._stack.get() if context is None else context.get(self._stack, ())
        # Never fall back to an ancestor when an inherited binding expires.
        return stack[-1] if stack and stack[-1].active else None

    def on_start(self, span, parent_context=None):
        if not self.available:
            return
        # Tool attributes are set *after* start_span returns in both Jiuwen dialects.
        scope = getattr(span, "instrumentation_scope", None)
        if getattr(scope, "name", "") != "openjiuwen.extensions.observability":
            return
        if not span.name.startswith(("tool.", "execute_tool ")):
            return
        self._bind(span, borrowed=False)

    def _borrow(self, card):
        # Newer Jiuwen rails open the authoritative span before invoking the
        # tool. Use exactly the same resolver as its callback, never a name lookup.
        try:
            from openjiuwen.extensions.observability.callback_handler import OtelCallbackHandler

            resolve = getattr(OtelCallbackHandler, "_matching_authoritative_tool_span", None)
            if resolve is not None:
                span = resolve(card.name, card.id)
                if span is not None:
                    self._bind(span, borrowed=True)
        except Exception as exc:
            _LOG.warning("AgentSight could not resolve the active tool: %s", exc)

    def _bind(self, span, *, borrowed):
        ctx = span.get_span_context()
        if not ctx.is_valid or not ctx.trace_flags & TraceFlags.SAMPLED:
            return
        try:
            task = asyncio.current_task()
        except RuntimeError:
            return
        if task is None or not _execution.supported(task):
            return
        key = (ctx.trace_id, ctx.span_id)
        with self._lock:
            if self._closed or key in self._live:
                return
            trace = (ctypes.c_ubyte * 16).from_buffer_copy(ctx.trace_id.to_bytes(16, "big"))
            sid = (ctypes.c_ubyte * 8).from_buffer_copy(ctx.span_id.to_bytes(8, "big"))
            binding = _Binding(key, task, sid, span, borrowed)
            # Repeat before each bind so a late or restarted collector sees it.
            if self._declare_resource is not None:
                try:
                    self._declare_resource(*self._resource)
                except Exception:
                    _LOG.warning("AgentSight resource declaration failed")
            try:
                rc = self._marker.bind(id(task), trace, sid, int(ctx.trace_flags))
                if rc:
                    _LOG.warning("AgentSight bind failed (%s)", rc)
                    return
                self._live[key] = binding
                self._stack.set((*self._stack.get(), binding))
                self._switch(binding, task)
            except Exception as exc:
                self._release(key)
                _LOG.warning("AgentSight bind unavailable: %s", exc)

    def _abandon(self, binding):
        """Unbind on scope exit. Only end a span the interrupted callback owned."""
        if not binding.active:
            return
        span = binding.span
        try:
            if not binding.detach():
                return
            if span.is_recording():
                span.set_status(Status(StatusCode.ERROR, "tool interrupted"))
                span.end()
        except Exception as exc:
            _LOG.warning("AgentSight interrupted tool cleanup failed: %s", exc)
        finally:
            self._release(binding.key)

    def _release(self, key):
        with self._lock:
            binding = self._live.pop(key, None)
            if binding is None:
                return
            # Copied Contexts may outlive the tool. Drop their strong Span reference.
            binding.span = None
            task, binding.task = binding.task, None
            stack = self._stack.get()
            if binding in stack:
                self._stack.set(tuple(b for b in stack if b is not binding))
                if binding is stack[-1]:
                    self._switch(self._current(), task)
            if task is None:
                return
            try:
                rc = self._marker.unbind(id(task), binding.span_bytes)
                if rc:
                    _LOG.warning("AgentSight unbind failed (%s)", rc)
            except Exception as exc:
                _LOG.warning("AgentSight unbind unavailable: %s", exc)

    def on_end(self, span):
        if self.available:
            ctx = span.get_span_context()
            self._release((ctx.trace_id, ctx.span_id))

    def shutdown(self):
        with self._lock:
            if not self.available:
                return
            for key in reversed(list(self._live)):
                self._release(key)
            self._closed = True
            _execution.uninstall(self)

    def force_flush(self, timeout_millis=30000):
        return True
