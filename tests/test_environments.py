"""The page shows the environments of the settings file. Core asks who wants to know them."""
from pathlib import Path

import pytest
import yaml

ADDRESS = '/api/v2/plugins/builder/environment'
SETTINGS = Path(__file__).resolve().parents[1] / 'conf' / 'environments.yml'


@pytest.mark.parametrize('team', ['red', 'blue'])
async def test_every_user_gets_the_environments(core, team):
    environments = yaml.safe_load(SETTINGS.read_text(encoding='utf-8'))['enabled']
    assert await core.ask('GET', ADDRESS, team) == (200, environments) and environments


async def test_a_body_changes_nothing(core):
    """The request needs none, so it does not matter whether it can be read. There is nothing to write to."""
    environments = await core.ask('GET', ADDRESS)
    for body in ('{', '[]', b'\xff'):
        assert await core.ask('GET', ADDRESS, data=body) == environments, body
        for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            assert (await core.ask(method, ADDRESS, data=body))[0] == 405, (method, body)
    assert await core.ask('GET', ADDRESS) == environments
