"""The page shows the environments of the settings file. Core asks who wants to know them."""
from pathlib import Path

import pytest
import yaml

pytest.importorskip('app.service.auth_svc', reason='needs Caldera around the plugin')

from app.service.auth_svc import HEADER_API_KEY  # noqa: E402
from plugins.builder.tests.pages import needs_node, read_table  # noqa: E402

ADDRESS = '/api/v2/plugins/builder/environment'
SETTINGS = Path(__file__).resolve().parents[1] / 'conf' / 'environments.yml'
COLUMNS = {'Docker image': 'docker', 'File extension': 'extension', 'Working directory': 'workdir', 'Build command': 'build_command'}


def _environments():
    return yaml.safe_load(SETTINGS.read_text(encoding='utf-8'))['enabled']


@pytest.mark.parametrize('team', ['red', 'blue'])
async def test_every_user_gets_the_environments(core, team):
    environments = _environments()
    assert await core.ask('GET', ADDRESS, team) == (200, environments) and environments


async def test_a_body_changes_nothing(core):
    """The request needs none, so it does not matter whether it can be read. There is nothing to write to."""
    environments = await core.ask('GET', ADDRESS)
    for body in ('{', '[]', b'\xff'):
        assert await core.ask('GET', ADDRESS, data=body) == environments, body
        for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            assert (await core.ask(method, ADDRESS, data=body))[0] == 405, (method, body)
    assert await core.ask('GET', ADDRESS) == environments


@needs_node
async def test_page_shows_every_environment(core):
    head, rows, told = await read_table(str(core.client.make_url('')).rstrip('/'), {HEADER_API_KEY: core.keys['red']})
    assert (head, told) == (['Name', *COLUMNS], [])
    assert rows == [[name, *(environment[key] for key in COLUMNS.values())] for name, environment in _environments().items()]


@needs_node
@pytest.mark.parametrize('refusal', [{}, dict(error='The reason.')], ids=['without a reason', 'with a reason'])
async def test_page_says_that_the_environments_could_not_be_read(refusal):
    _, rows, (told,) = await read_table(refusal=refusal)
    assert (rows, told.strip()) == ([], ' '.join(['The list of environments could not be read.', *refusal.values()]))
