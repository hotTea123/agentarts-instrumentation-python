# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the unmodified Jiuwen lifecycle, including callbacks that never end."""

import asyncio
import contextvars
import ctypes
import functools
import gc
import io
import os
import pickle
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import aiofiles
import aiofiles.os
import pytest
from agentarts_instrumentation.openjiuwen import _execution, agentsight
from openjiuwen.core.foundation.tool import LocalFunction, ToolCard
from openjiuwen.extensions.observability.config import ObservabilityConfig
from openjiuwen.extensions.observability.setup import (
    get_tracer,
    init_observability,
    shutdown_observability,
)
from openjiuwen.extensions.observability.span_context import (
    get_current_tool_span,
    reset_state,
    set_root_span,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


class Recorder:
    def __init__(self):
        self.local = threading.local()
        self.bound = []
        self.released = []
        self.declarations = []

    def resource(self, resource_id, resource_type):
        self.declarations.append((len(self.bound), resource_id, resource_type))
        return 0

    def bind(self, task, trace, span, flags):
        self.bound.append((task, bytes(trace), bytes(span), flags))
        return 0

    def unbind(self, task, span):
        self.released.append((task, bytes(span)))
        return 0

    def switch(self, task, owner, span, source):
        self.local.current = (task, owner, bytes(span), source) if source else None
        return 0

    def current(self):
        return getattr(self.local, "current", None)


@pytest.fixture
def runtime(monkeypatch):
    marker = Recorder()
    monkeypatch.setattr(agentsight, "_Marker", lambda _: marker)
    processor = agentsight.AgentSightSpanProcessor("/tmp/test.so")
    exporter = InMemorySpanExporter()
    init_observability(
        ObservabilityConfig(service_name="test", backend="otlp"),
        span_exporter_override=exporter,
        additional_span_processors=(processor,),
    )
    root = get_tracer("test").start_span("agent")
    set_root_span(root)
    try:
        yield marker, processor, exporter
    finally:
        root.end()
        reset_state()
        shutdown_observability()
        processor.shutdown()


def tool(fn):
    return LocalFunction(ToolCard(name="same", id="same", description="test"), fn)


@pytest.fixture
def worker_config(monkeypatch, tmp_path):
    config = tmp_path / ".env"
    config.write_text('agent_resource_id=file-id\nresource_type="workflow"\n', encoding="utf-8")
    monkeypatch.setenv("agentarts_env_file", str(config))
    monkeypatch.setenv("agent_resource_id", "worker-甲")
    monkeypatch.delenv("resource_type", raising=False)
    monkeypatch.delenv("RESOURCE_TYPE", raising=False)


def test_worker_resource_repeated_before_bind(worker_config, runtime, monkeypatch):
    marker, processor, _ = runtime
    monkeypatch.setenv("agent_resource_id", "changed-after-start")

    async def invoke():
        assert marker.current()

    async def run():
        await tool(invoke).invoke({})
        await tool(invoke).invoke({})
        processor._declare_resource = Mock(side_effect=RuntimeError("unavailable"))
        await tool(invoke).invoke({})

    asyncio.run(run())
    assert marker.declarations == [(i, "worker-甲".encode(), b"workflow") for i in range(2)]
    assert len(marker.bound) == len(marker.released) == 3


def test_worker_resource_boundaries():
    resource = agentsight._worker_resource
    assert resource("", "") == (None, b"agent")
    assert resource("甲" * 85, "a" * 63) == (("甲" * 85).encode(), b"a" * 63)
    assert resource("甲" * 86, "workflow") == (None, b"workflow")
    assert resource("id", "b" * 64) == (b"id", None)
    assert resource("one\x00two", "\ud800") == (None, None)


def test_marker_without_optional_resource(monkeypatch):
    library = Mock()
    library.agentsight_tool_marker_abi_version.return_value = 2
    del library.agentsight_tool_resource
    monkeypatch.setattr(ctypes, "CDLL", lambda _: library)
    assert agentsight._Marker("/test.so").resource is None


def test_exact_binding_and_parallel_slices(runtime):
    marker, processor, exporter = runtime

    async def invoke():
        owner = id(asyncio.current_task())
        span = get_current_tool_span().get_span_context()
        sid = span.span_id.to_bytes(8, "big")
        assert marker.current() == (owner, owner, sid, 1)
        await asyncio.sleep(0)
        assert marker.current() == (owner, owner, sid, 1)

        async def child():
            await asyncio.sleep(0)
            assert marker.current() == (id(asyncio.current_task()), owner, sid, 2)
            assert await asyncio.to_thread(marker.current) == (owner, owner, sid, 3)

        await asyncio.create_task(child())
        assert marker.current() == (owner, owner, sid, 1)
        return "ok"

    async def main():
        calls = [tool(invoke).invoke({}) for _ in range(2)]
        assert await asyncio.gather(*calls) == ["ok", "ok"]
        assert marker.current() is None
        assert await asyncio.to_thread(marker.current) is None

    asyncio.run(main())
    spans = exporter.get_finished_spans()
    assert len(spans) == len(marker.bound) == len(marker.released) == 2
    assert {(s.context.trace_id, s.context.span_id) for s in spans} == {
        (int.from_bytes(t, "big"), int.from_bytes(s, "big")) for _, t, s, _ in marker.bound
    }
    assert not processor._live


def test_aiofiles_only_selects_the_submitting_tool(runtime, tmp_path, monkeypatch):
    marker, processor, exporter = runtime
    business = contextvars.ContextVar("business", default=None)
    seen = {}

    def observe(path, operation):
        seen.setdefault(path, []).append((operation, marker.current(), business.get()))

    class File(io.FileIO):
        def write(self, data):
            observe(self.name, "write")
            return super().write(data)

        def read(self, size=-1):
            observe(self.name, "read")
            return super().read(size)

        def __exit__(self, *args):
            observe(self.name, "exit")
            return super().__exit__(*args)

    def open_file(path, mode, **kwargs):
        observe(path, "open")
        return File(path, mode)

    monkeypatch.setattr(aiofiles.threadpool, "sync_open", open_file)

    async def invoke():
        loop = asyncio.get_running_loop()
        owner = id(asyncio.current_task())
        sid = get_current_tool_span().get_span_context().span_id.to_bytes(8, "big")
        path = tmp_path / sid.hex()
        business.set("private")
        async with aiofiles.open(path, "w+b") as f:
            assert await f.write(b"data") == 4
            await f.seek(0)
            assert await f.read() == b"data"
        assert seen[path] == [
            (op, (owner, owner, sid, 3), None) for op in ("open", "write", "read", "exit")
        ]
        # The exact same callable submitted by application code stays isolated.
        other = path.with_suffix(".plain")
        f = await loop.run_in_executor(None, functools.partial(open_file, other, "wb"))
        f.close()
        assert seen[other] == [("open", None, None)]
        assert await loop.run_in_executor(None, contextvars.Context().run, marker.current) is None

    async def main():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        await asyncio.gather(tool(invoke).invoke({}), tool(invoke).invoke({}))
        assert await loop.run_in_executor(None, marker.current) is None

    asyncio.run(main())
    assert len(exporter.get_finished_spans()) == len(marker.bound) == len(marker.released) == 2
    assert not processor._live


def test_aiofiles_failure_and_queued_work_after_cancel(runtime):
    marker, processor, _ = runtime
    release = threading.Event()
    queued = []

    def fail():
        assert marker.current()[-1] == 3
        raise OSError("read failed")

    async def invoke():
        with pytest.raises(OSError, match="read failed"):
            await aiofiles.base.wrap(fail)(executor=pool)
        loop = asyncio.get_running_loop()
        assert await loop.run_in_executor(pool, marker.current) is None
        pool.submit(release.wait, 5)
        queued.append(asyncio.create_task(aiofiles.base.wrap(marker.current)(executor=pool)))
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    async def main():
        try:
            with pytest.raises(asyncio.CancelledError):
                await tool(invoke).invoke({})
            assert not processor._live
        finally:
            release.set()
        assert await queued[0] is None

    with ThreadPoolExecutor(max_workers=1) as pool:
        asyncio.run(main())


def test_aiofiles_preserves_serializable_jobs(runtime, tmp_path):
    class SerializingPool(ThreadPoolExecutor):
        def submit(self, fn, *args, **kwargs):
            pickle.dumps((fn, args, kwargs))
            return super().submit(fn, *args, **kwargs)

    async def invoke():
        pool = SerializingPool(max_workers=1)
        asyncio.get_running_loop().set_default_executor(pool)
        for executor in (pool, None):
            assert await aiofiles.os.stat(tmp_path, executor=executor) == tmp_path.stat()

    asyncio.run(tool(invoke).invoke({}))


def test_nested_error_and_cancel_release_before_next_io(runtime):
    marker, processor, exporter = runtime

    async def raise_error():
        raise ValueError("tool failed")

    async def cancel():
        asyncio.current_task().cancel()
        await asyncio.sleep(0)

    async def outer():
        before = marker.current()
        assert before
        with pytest.raises(ValueError, match="tool failed"):
            await tool(raise_error).invoke({})
        assert marker.current() == before
        with pytest.raises(asyncio.CancelledError):
            await tool(cancel).invoke({})
        assert marker.current() == before

    async def main():
        await tool(outer).invoke({})
        assert marker.current() is None
        assert not processor._live

    asyncio.run(main())
    assert len(marker.bound) == len(marker.released) == 3
    spans = exporter.get_finished_spans()
    assert len(spans) == 3
    assert {s.context.span_id for s in spans} == {
        int.from_bytes(s, "big") for _, s in marker.released
    }


def test_stream_close_and_late_child(runtime):
    marker, processor, _ = runtime
    children = []

    async def late():
        await asyncio.sleep(0)
        return marker.current()

    async def chunks():
        assert marker.current()
        children.append(asyncio.create_task(late()))
        yield 1
        yield 2

    async def main():
        stream = tool(chunks).stream({})
        assert await anext(stream) == 1
        assert marker.current() is None
        await stream.aclose()
        assert not processor._live
        assert await children[0] is None

    asyncio.run(main())
    assert len(marker.released) == 1


def test_no_bind_for_unrelated_or_unsampled_span(runtime):
    marker, processor, _ = runtime

    @_execution._invoke
    async def main():
        get_tracer("other").start_span("tool.same").end()
        get_tracer("openjiuwen.extensions.observability").start_span("llm.call").end()
        span = Mock()
        span.name = "execute_tool same"
        span.instrumentation_scope.name = "openjiuwen.extensions.observability"
        span.get_span_context.return_value.trace_flags = 0
        processor.on_start(span)
        assert not marker.bound
        get_tracer("openjiuwen.extensions.observability").start_span("execute_tool same").end()
        assert len(marker.bound) == len(marker.released) == 1

    asyncio.run(main())


def test_marker_rejected_before_hooks(monkeypatch):
    factory = type(LocalFunction).__call__
    library = Mock()
    library.agentsight_tool_marker_abi_version.return_value = 1
    load = Mock(return_value=library)
    monkeypatch.setattr(ctypes, "CDLL", load)
    assert not agentsight.AgentSightSpanProcessor("relative.so").available
    load.assert_not_called()
    assert not agentsight.AgentSightSpanProcessor("/test.so").available
    assert type(LocalFunction).__call__ is factory


def test_native_abi():
    path = os.getenv("AGENTSIGHT_TEST_MARKER")
    if not path:
        pytest.skip("set AGENTSIGHT_TEST_MARKER for real native ABI checks")
    marker = agentsight._Marker(path)
    trace = (ctypes.c_ubyte * 16)(1)
    span = (ctypes.c_ubyte * 8)(2)
    if marker.resource is not None:
        assert marker.resource(b"worker", b"agent") == 0
        assert marker.resource(None, None) == 0
    assert marker.bind(1, trace, span, 1) == 0
    assert marker.switch(1, 1, span, 1) == 0
    assert marker.switch(0, 0, None, 0) == 0
    assert marker.unbind(1, span) == 0


def test_callback_context_and_hostile_callable(runtime):
    marker, _, _ = runtime

    class Callback:
        @property
        def __self__(self):
            raise RuntimeError("unknown receiver")

        def __call__(self):
            return 42

    async def body():
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        values = []
        loop.call_soon(lambda: values.append(marker.current()))
        loop.call_soon(lambda: values.append(marker.current()), context=contextvars.Context())
        loop.call_soon(lambda: ready.set_result(True))
        await ready
        assert values[0][-1] == 3
        assert values[1] is None
        assert await loop.run_in_executor(None, Callback()) == 42

    asyncio.run(tool(body).invoke({}))


def test_preexisting_tools_bind_once_and_release_on_every_exit(monkeypatch):
    marker = Recorder()

    class LazyProxy:
        reads = 0

        @property
        def __class__(self):
            self.reads += 1
            return LocalFunction

    proxy = LazyProxy()

    async def success():
        await asyncio.sleep(0)
        assert marker.current()
        return "ok"

    async def chunks():
        assert marker.current()
        yield 1
        await asyncio.sleep(0)
        assert marker.current()
        yield 2

    async def failed():
        assert marker.current()
        raise ValueError("tool failed")

    async def cancelled():
        assert marker.current()
        raise asyncio.CancelledError

    normal, streaming, error, cancel = map(tool, (success, chunks, failed, cancelled))
    run = asyncio.Handle._run
    factory = type(LocalFunction).__call__
    monkeypatch.setattr(agentsight, "_Marker", lambda _: marker)
    first = agentsight.AgentSightSpanProcessor("/tmp/test.so")
    first.shutdown()
    invoke, stream = normal.invoke, streaming.stream
    exporter = InMemorySpanExporter()
    processor = agentsight.AgentSightSpanProcessor("/tmp/test.so")
    try:
        assert proxy.reads == 0
        assert normal.invoke is invoke and streaming.stream is stream
        init_observability(
            ObservabilityConfig(service_name="test"),
            span_exporter_override=exporter,
            additional_span_processors=(processor,),
        )
        set_root_span(get_tracer("test").start_span("agent"))

        async def main():
            assert await normal.invoke({}) == "ok"
            values = []
            async for value in streaming.stream({}):
                assert marker.current() is None
                values.append(value)
            assert values == [1, 2]
            with pytest.raises(ValueError, match="tool failed"):
                await error.invoke({})
            with pytest.raises(asyncio.CancelledError):
                await cancel.invoke({})
            assert marker.current() is None and not processor._live

        asyncio.run(main())
        spans = exporter.get_finished_spans()
        assert len(spans) == len(marker.bound) == len(marker.released) == 4
        assert [(task, sid) for task, _, sid, _ in marker.bound] == marker.released
        assert {(s.context.trace_id, s.context.span_id) for s in spans} == {
            (int.from_bytes(t, "big"), int.from_bytes(s, "big")) for _, t, s, _ in marker.bound
        }
    finally:
        reset_state()
        shutdown_observability()
        processor.shutdown()
    assert asyncio.Handle._run is run
    assert type(LocalFunction).__call__ is factory


def test_scan_failure_restores_hooks_and_allows_retry(monkeypatch):
    run = asyncio.Handle._run
    executor = asyncio.BaseEventLoop.run_in_executor
    factory = type(LocalFunction).__call__
    monkeypatch.setattr(agentsight, "_Marker", lambda _: Recorder())
    with monkeypatch.context() as patch:
        patch.setattr(gc, "get_objects", Mock(side_effect=RuntimeError("scan denied")))
        assert not agentsight.AgentSightSpanProcessor("/tmp/test.so").available
    assert asyncio.Handle._run is run
    assert asyncio.BaseEventLoop.run_in_executor is executor
    assert type(LocalFunction).__call__ is factory
    retry = agentsight.AgentSightSpanProcessor("/tmp/test.so")
    try:
        assert retry.available
    finally:
        retry.shutdown()
    assert type(LocalFunction).__call__ is factory


def test_tool_attribute_error_does_not_break_creation(runtime):
    class CustomTool(LocalFunction):
        def __getattr__(self, name):
            if name == "_agentsight_wrapped":
                raise RuntimeError("private attribute unavailable")
            raise AttributeError(name)

    async def body():
        return "ok"

    instance = CustomTool(ToolCard(name="custom", id="custom", description="test"), body)
    assert asyncio.run(instance.invoke({})) == "ok"


def test_partial_wrap_retries_only_the_failed_method(monkeypatch):
    class CustomTool(LocalFunction):
        reject_stream = False

        def __setattr__(self, name, value):
            if name == "stream" and self.reject_stream:
                raise RuntimeError("stream unavailable")
            super().__setattr__(name, value)

    async def chunks():
        yield "ok"

    existing = CustomTool(ToolCard(name="custom", id="custom", description="test"), chunks)
    old_invoke, old_stream = existing.invoke, existing.stream
    existing.reject_stream = True
    monkeypatch.setattr(agentsight, "_Marker", lambda _: Recorder())
    first = agentsight.AgentSightSpanProcessor("/tmp/test.so")
    try:
        assert first.available and existing.stream is old_stream
        invoke = existing.invoke
        assert invoke is not old_invoke
    finally:
        first.shutdown()
    existing.reject_stream = False
    retry = agentsight.AgentSightSpanProcessor("/tmp/test.so")
    try:
        assert retry.available and existing.stream is not old_stream
        assert existing.invoke is invoke
    finally:
        retry.shutdown()


def test_alternating_streams_with_same_tool_name(runtime):
    marker, processor, exporter = runtime

    async def chunks():
        current = marker.current()
        assert current
        yield current
        await asyncio.sleep(0)
        assert marker.current() == current
        assert get_current_tool_span().get_span_context().span_id == int.from_bytes(
            current[2], "big"
        )
        yield current

    async def main():
        first = tool(chunks).stream({})
        second = tool(chunks).stream({})
        a, b = await anext(first), await anext(second)
        assert a != b
        assert await anext(first) == a
        with pytest.raises(StopAsyncIteration):
            await anext(first)
        assert await anext(second) == b
        await second.aclose()
        assert marker.current() is None
        assert not processor._live and get_current_tool_span() is None

    asyncio.run(main())
    assert len(exporter.get_finished_spans()) == 2
    assert len(marker.bound) == len(marker.released) == 2


def test_auto_injection_without_apm_and_failed_init_rollback(monkeypatch):
    import sys
    from types import ModuleType

    from agentarts_instrumentation.openjiuwen import inject

    target = ModuleType("fake_setup")
    original = Mock(side_effect=RuntimeError("init failed"))
    target.init_observability = original
    monkeypatch.setitem(sys.modules, target.__name__, target)
    monkeypatch.setattr(inject, "_TARGET_MODULES", (target.__name__,))
    settings = {inject.ENV_APM_ENABLE: "off", inject.ENV_RESOURCE_ID: "auto-id"}
    monkeypatch.setattr(inject, "_load_settings", lambda **kwargs: settings)
    assert not inject.main()
    assert target.init_observability is original
    settings.update(
        {inject.ENV_AGENTSIGHT_ENABLED: "true", inject.ENV_AGENTSIGHT_MARKER: "/test.so"}
    )
    load = Mock(return_value=Recorder())
    monkeypatch.setattr(agentsight, "_Marker", load)
    assert inject.main()
    config = ObservabilityConfig(service_name="test")
    run = asyncio.Handle._run
    with pytest.raises(RuntimeError, match="init failed"):
        target.init_observability(config)
    assert asyncio.Handle._run is run
    assert _execution._processor is None

    original.side_effect = None
    existing = object()
    exporter = InMemorySpanExporter()
    try:
        for _ in range(2):
            target.init_observability(
                config, span_exporter_override=exporter, additional_span_processors=(existing,)
            )
            kwargs = original.call_args.kwargs
            assert kwargs["additional_span_processors"] == (existing, _execution._processor)
            assert kwargs["span_exporter_override"] is exporter
            assert _execution._processor._resource == (b"auto-id", b"agent")
        assert load.call_count == 2
    finally:
        if _execution._processor is not None:
            _execution._processor.shutdown()
    assert asyncio.Handle._run is run


def test_nested_bind_failure_never_borrows_parent(runtime, monkeypatch):
    marker, processor, exporter = runtime

    async def inner():
        assert marker.current() is None
        await asyncio.sleep(0)
        assert marker.current() is None
        assert await asyncio.to_thread(marker.current) is None
        return "ok"

    async def outer():
        before = marker.current()
        assert before
        monkeypatch.setattr(marker, "bind", lambda *args: -1)
        assert await tool(inner).invoke({}) == "ok"
        assert marker.current() == before

    asyncio.run(tool(outer).invoke({}))
    assert len(exporter.get_finished_spans()) == 2
    assert len(marker.bound) == len(marker.released) == 1
    assert not processor._live


def test_stream_resumes_on_a_new_task_per_chunk(runtime):
    marker, processor, exporter = runtime

    async def chunks():
        for _ in range(2):
            await asyncio.sleep(0)
            span = get_current_tool_span().get_span_context()
            assert marker.current()[2] == span.span_id.to_bytes(8, "big")
            yield span.span_id

    async def main():
        stream = tool(chunks).stream({})
        first = await asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        assert marker.current() is None
        assert await asyncio.create_task(anext(stream)) == first
        with pytest.raises(StopAsyncIteration):
            await asyncio.create_task(anext(stream))
        assert not processor._live

    asyncio.run(main())
    assert len(marker.bound) == len(marker.released) == 1
    assert len(exporter.get_finished_spans()) == 1


def test_rail_owned_span_is_reused_and_ended_only_by_jiuwen(runtime):
    from types import SimpleNamespace

    from openjiuwen.extensions.observability.callback_handler import OtelCallbackHandler

    if not hasattr(OtelCallbackHandler, "_matching_authoritative_tool_span"):
        pytest.skip("this Jiuwen version creates tool spans in the callback only")
    from openjiuwen.harness.observability import AgentObservabilityRail

    marker, processor, exporter = runtime

    async def main():
        rail = AgentObservabilityRail()
        ctx = SimpleNamespace(
            inputs=SimpleNamespace(tool_name="same", tool_args={}, tool_result="ok"),
            agent=SimpleNamespace(),
            extra={},
            exception=None,
        )
        await rail.before_tool_call(ctx)
        parent = get_current_tool_span()
        assert parent is not None
        assert marker.current() is None

        async def body():
            await asyncio.sleep(0)
            assert get_current_tool_span() is parent
            assert marker.current()[2] == parent.get_span_context().span_id.to_bytes(8, "big")
            return "ok"

        assert await tool(body).invoke({}) == "ok"
        assert marker.current() is None and not processor._live
        assert get_current_tool_span() is parent and parent.is_recording()
        await rail.after_tool_call(ctx)
        assert not parent.is_recording() and get_current_tool_span() is None

    asyncio.run(main())
    assert len(marker.bound) == len(marker.released) == 1
    assert len(exporter.get_finished_spans()) == 1
