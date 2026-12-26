import functools
from importlib import import_module
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def start_core(aiohttp_client, monkeypatch, tmp_path):
    """Starts Core.start() of core.py. The other tests here need no Caldera around the plugin."""
    pytest.importorskip('app.service.app_svc', reason='needs Caldera around the plugin')
    monkeypatch.setattr('docker.from_env', MagicMock())
    monkeypatch.setattr('app.objects.secondclass.c_executor.Executor.HOOKS', {})
    return functools.partial(import_module('plugins.builder.tests.core').Core().start, aiohttp_client, monkeypatch, tmp_path)


@pytest.fixture
async def core(start_core):
    return await start_core()
