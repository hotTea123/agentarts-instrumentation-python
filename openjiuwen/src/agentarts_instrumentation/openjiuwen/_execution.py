# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Runtime hooks owned by the optional AgentSight processor.

The active span lives in the Task's Context, while BPF needs a selector only
during execution on the current thread. Never leave it set across an await.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import logging
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

_lock = threading.Lock()
_processor = None
_originals = []
_local = threading.local()
_call = contextvars.ContextVar("agentsight_call", default=None)
_LOG = logging.getLogger(__name__)
_AIOFILES_SUBMITTERS = {"aiofiles.threadpool", "aiofiles.threadpool.utils", "aiofiles.base"}


def supported(task):
    # Alternative event loops need their own dispatch boundary.
    return (
        _call.get() == id(task)
        and isinstance(task.get_loop(), asyncio.BaseEventLoop)
        and isinstance(task, asyncio.Task)
    )


def _run_handle(original):
    @functools.wraps(original)
    def run(handle):
        proc = _processor
        if proc is None or not proc.available:
            return original(handle)
        try:
            binding = proc._current(handle._context)
            if binding or getattr(_local, "selected", False):
                receiver = getattr(handle._callback, "__self__", None)
                task = receiver if isinstance(receiver, asyncio.Task) else None
                proc._switch(binding, task)
        except Exception:
            proc._switch(None)
        try:
            return original(handle)
        finally:
            if getattr(_local, "selected", False):
                proc._switch(None)

    return run


def _executor(original):
    @functools.wraps(original)
    def submit(loop, executor, func, *args):
        proc = _processor
        if proc is None or not proc.available:
            return original(loop, executor, func, *args)
        try:
            run = func.func if isinstance(func, functools.partial) else func
            context = getattr(run, "__self__", None)
            if isinstance(context, contextvars.Context) and run == context.run:
                # The explicit Context (including an empty one) takes precedence.
                binding = proc._current(context)
            else:
                # aiofiles submits open, file methods and __exit__ without a
                # Context. Select only the tool marker for its own thread jobs.
                binding = proc._current()
                if binding is not None:
                    caller = sys._getframe(1).f_globals.get("__name__")
                    pool = executor if executor is not None else loop._default_executor
                    # Subclasses such as InterpreterPoolExecutor can serialize jobs.
                    if caller not in _AIOFILES_SUBMITTERS or (
                        pool is not None and type(pool) is not ThreadPoolExecutor
                    ):
                        binding = None
        except Exception:
            binding = None
        if binding is None:
            return original(loop, executor, func, *args)

        def worker(*call_args):
            proc._switch(binding)
            try:
                return func(*call_args)
            finally:
                proc._switch(None)

        return original(loop, executor, worker, *args)

    return submit


def _task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@contextmanager
def _scope(proc, bindings=(), card=None):
    # A nested call that is unsampled, or fails to bind, must never borrow
    # its caller's span. Only a child outside a new tool inherits it.
    task = _task()
    token = _call.set(id(task))
    previous = proc._stack.set(bindings)
    proc._switch(proc._current(), task)
    try:
        if not bindings and card is not None:
            proc._borrow(card)
        yield
    finally:
        try:
            for binding in reversed(proc._stack.get()):
                proc._abandon(binding)
        finally:
            _call.reset(token)
            proc._stack.reset(previous)
            proc._switch(proc._current(), task)


def _invoke(original, card=None):
    @functools.wraps(original)
    async def invoke(*args, **kwargs):
        proc = _processor
        if proc is None or not proc.available or _task() is None:
            return await original(*args, **kwargs)
        with _scope(proc, card=card):
            return await original(*args, **kwargs)

    return invoke


def _resume(detached):
    try:
        from openjiuwen.extensions.observability.span_context import push_tool_span

        for binding in reversed(detached):
            if binding.active:
                push_tool_span(binding.name, binding.span)
    except Exception as exc:
        _LOG.warning("AgentSight stream resume failed: %s", exc)
    detached.clear()


def _stream(original, card):
    @functools.wraps(original)
    async def stream(*args, **kwargs):
        proc = _processor
        if proc is None or not proc.available or _task() is None:
            async for item in original(*args, **kwargs):
                yield item
            return

        iterator = original(*args, **kwargs)
        owned = ()
        detached = []
        while True:
            with _scope(proc, owned, card):
                if detached:
                    _resume(detached)
                try:
                    item = await anext(iterator)
                except StopAsyncIteration:
                    return
                # Jiuwen keeps a name-keyed stack in the caller's Context.
                # Suspend the exact span when yielding to a sibling stream.
                owned = proc._stack.get()
                try:
                    for binding in reversed(owned):
                        if binding.detach():
                            detached.append(binding)
                except Exception as exc:
                    _LOG.warning("AgentSight stream suspend failed: %s", exc)
                proc._stack.set(())
            try:
                yield item
            except BaseException:
                with _scope(proc, owned):
                    if detached:
                        _resume(detached)
                    await iterator.aclose()
                raise

    return stream


def _wrap_tool(tool):
    # Mark each wrapper, not the tool: a failed stream hook must not cause
    # invoke to be wrapped twice when the processor is installed again.
    for name, supported_method, wrap in (
        ("invoke", inspect.iscoroutinefunction, _invoke),
        ("stream", inspect.isasyncgenfunction, _stream),
    ):
        try:
            method = getattr(tool, name)
            if not supported_method(method) or getattr(method, "_agentsight_wrapped", False):
                continue
            wrapped = wrap(method, tool.card)
            wrapped._agentsight_wrapped = True
            setattr(tool, name, wrapped)
        except Exception as exc:
            _LOG.warning("AgentSight could not wrap tool.%s: %s", name, exc)


def _tool_factory(original):
    @functools.wraps(original)
    def create(cls, *args, **kwargs):
        tool = original(cls, *args, **kwargs)
        _wrap_tool(tool)
        return tool

    return create


def _wrap_existing_tools(Tool):
    """Wrap Tool instances created before this processor was installed.

    Jiuwen hosts may create their tool registry before observability (and so
    before this probe) is initialized.
    """
    import gc

    # Check the actual class first. isinstance(obj, Tool) would consult
    # arbitrary proxy objects' __class__ and trigger lazy initialization.
    tool_meta = type(Tool)
    for obj in gc.get_objects():
        cls = type(obj)
        if not issubclass(type(cls), tool_meta):
            continue
        if issubclass(cls, Tool):
            _wrap_tool(obj)


def install(processor):
    global _processor
    with _lock:
        if _processor is not None:
            raise RuntimeError("AgentSight already registered in this process")
        from openjiuwen.core.foundation.tool.base import Tool

        if type(Tool).__module__ != "openjiuwen.core.foundation.tool.base":
            raise RuntimeError("unsupported Jiuwen Tool factory")
        hooks = [
            (asyncio.Handle, "_run", _run_handle),
            (asyncio.BaseEventLoop, "run_in_executor", _executor),
            (type(Tool), "__call__", _tool_factory),
        ]
        try:
            for owner, name, wrap in hooks:
                original = getattr(owner, name)
                wrapped = wrap(original)
                setattr(owner, name, wrapped)
                _originals.append((owner, name, original, wrapped))
            _wrap_existing_tools(Tool)
        except Exception:
            _restore()
            raise
        _processor = processor


def _restore():
    while _originals:
        owner, name, original, wrapped = _originals.pop()
        if getattr(owner, name) is wrapped:
            setattr(owner, name, original)


def uninstall(processor):
    global _processor
    with _lock:
        if processor is _processor:
            _processor = None
            _restore()
