"""Import ownership, reuse and control-loop responsiveness regressions."""

import asyncio
import sys
import threading
from unittest.mock import AsyncMock

import pytest

from rov_firmware.custom_actions import preparation
from rov_firmware.custom_actions.preparation import ScriptPreparation
from rov_firmware.custom_actions.runtime import CustomActionRuntime


SOURCE = 'from manafish_sdk import Script\nscript = Script("test")\n'


def test_validation_install_enable_share_one_import_and_reload_resets_state(
    rov_state, tmp_path
):
    counter = tmp_path / "imports"
    source = f"""
from pathlib import Path
from manafish_sdk import Script
counter = Path({str(counter)!r})
counter.write_text(str(int(counter.read_text()) + 1) if counter.exists() else "1")
script = Script("test")
"""
    runtime = CustomActionRuntime(rov_state, tmp_path / "custom_actions")

    async def scenario():
        try:
            await runtime.validate(source)
            await runtime.validate(source)
            await runtime.install(source)
            await runtime.enable("test", True)
            assert counter.read_text() == "1"
            await runtime.enable("test", False)
            await runtime.enable("test", True)
            assert counter.read_text() == "2"
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def _block_import(monkeypatch):
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()
    original = preparation.load_script
    caller = threading.get_ident()

    def slow_load(source):
        loop.call_soon_threadsafe(started.set)
        if threading.get_ident() != caller:
            release.wait()
        return original(source)

    monkeypatch.setattr(preparation, "load_script", slow_load)
    return started, release


def test_slow_import_does_not_block_loop_or_builtin_controls(
    rov_state, tmp_path, monkeypatch
):
    invoke = AsyncMock()
    monkeypatch.setattr("rov_firmware.custom_actions.runtime.builtins.invoke", invoke)
    runtime = CustomActionRuntime(rov_state, tmp_path)

    async def scenario():
        started, release = _block_import(monkeypatch)
        loading = asyncio.create_task(runtime.validate(SOURCE))
        try:
            await started.wait()
            runtime.refresh_builtins()
            await runtime.invoke("rov.depthHold.toggle")
            invoke.assert_awaited_once()
            assert not loading.done()
            release.set()
            await loading
        finally:
            release.set()
            await asyncio.gather(loading, return_exceptions=True)
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_abandoned_import_stays_owned_and_discards_late_result(monkeypatch, cancel):
    loader = ScriptPreparation()

    async def scenario():
        started, release = _block_import(monkeypatch)
        try:
            if cancel:
                task = asyncio.create_task(loader.prepare(SOURCE))
                await started.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with monkeypatch.context() as timeout:
                    timeout.setattr(preparation, "IMPORT_TIMEOUT", 0)
                    with pytest.raises(TimeoutError, match="import exceeded"):
                        await loader.prepare(SOURCE)
            with pytest.raises(RuntimeError, match="still running"):
                await loader.prepare(SOURCE)
            assert loader._pending is not None
            release.set()
            discarded = await loader._pending
            assert discarded.module.__name__ not in sys.modules
            assert await loader.prepare(SOURCE) is not discarded
        finally:
            release.set()
            loader.close()

    asyncio.run(scenario())


def test_cache_eviction_never_closes_a_runner_owned_module(monkeypatch):
    monkeypatch.setattr(preparation, "MAX_PREPARED_SCRIPTS", 1)
    loader = ScriptPreparation()

    async def scenario():
        active = await loader.take(SOURCE)
        first = await loader.prepare(SOURCE + "# first")
        second = await loader.prepare(SOURCE + "# second")
        assert first.module.__name__ not in sys.modules
        assert sys.modules[active.module.__name__] is active.module
        loader.close()
        assert second.module.__name__ not in sys.modules
        assert sys.modules[active.module.__name__] is active.module
        active.close()

    asyncio.run(scenario())
