"""Tests for how the build service stages build output into the payloads folder.

The Docker client and Caldera's base service are replaced by small fakes, so the tests need neither a Docker
daemon nor a Caldera checkout.
"""
import ast
import asyncio
import contextlib
import importlib.util
import inspect
import logging
import os
import shutil
import stat
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import yaml

PLUGIN_DIR = Path(__file__).resolve().parent.parent
LANGUAGE = 'go_linux'
TARGET = 'payload.bin'
REFERENCES = ('reference.dll', 'module.tar')
ERROR_LOG = 'error.log'
BUILT = '{"runs": [{"results": []}], "note": "built"}'
OUTSIDE_TEXT = '{"runs": [{"results": [{"level": "note", "message": "not part of the build"}]}]}'
FILE_MODULES = {'glob', 'io', 'os', 'pathlib', 'shutil', 'tarfile', 'tempfile', 'zipfile'}
# These only answer a question, they neither read nor change a file
QUESTIONS = {'os.access', 'os.getuid', 'os.stat'}
# If one of these fails, there is nothing left that could empty the build folder
CLEAN_UP = {'_purge_build_directory', '_empty_folder', '_unlock_folder'}
NOT_FOR_ROOT = pytest.mark.skipif(os.getuid() == 0, reason='no folder is locked for root')

with open(PLUGIN_DIR / 'conf' / 'environments.yml', encoding='utf-8') as fh:
    ENVIRONMENTS = yaml.safe_load(fh)['enabled']


class FakeBaseService:
    def add_service(self, name, svc):
        return logging.getLogger(name)

    @staticmethod
    def get_config(prop, name):
        return {('enabled', 'build'): ENVIRONMENTS}[prop, name]

    @staticmethod
    def is_uuid4(name):
        return False

    @staticmethod
    def generate_name():
        return uuid4().hex


class FileCalls:
    """Notes every call the service makes to a file function: the line of the call and where its paths lead."""

    def __init__(self, folders, files):
        self.folders = [os.path.realpath(folder) for folder in folders]
        self.files = [os.path.realpath(file) for file in files]
        self.lines = set()
        self.outside = []

    def watch(self, module):
        module.open = self._noted(open)
        for name, value in list(vars(module).items()):
            if isinstance(value, types.ModuleType) and value.__name__ in FILE_MODULES:
                functions = {key: self._noted(function) for key, function in vars(value).items()
                             if inspect.isroutine(function) and '{}.{}'.format(value.__name__, key) not in QUESTIONS}
                setattr(module, name, types.SimpleNamespace(**{**vars(value), **functions}))

    def _noted(self, function):
        def call(*args, **kwargs):
            caller = sys._getframe(1)
            self.lines.add((os.path.realpath(caller.f_code.co_filename), caller.f_lineno))
            if function is open:
                assert not Path(args[0]).is_fifo(), 'opening a named pipe would never end'
            for path in args[:1] if function is open else (*args, *kwargs.values()):
                if isinstance(path, (str, os.PathLike)):
                    self._check(function.__name__, path)
            return function(*args, **kwargs)
        return call

    def _check(self, function, path):
        removes = function in ('remove', 'unlink', 'rmdir', 'rmtree')
        folder, name = os.path.split(os.path.abspath(path))
        # Removing a link leaves alone what it points to
        real = os.path.join(os.path.realpath(folder), name) if removes else os.path.realpath(path)
        allowed = [str(parent) for parent in Path(real).parents] + ([] if removes else [real])
        if real not in self.files and not set(self.folders) & set(allowed):
            self.outside.append((function, real))


async def find_file_path(name, location=''):
    """Look for a file like Caldera's file service does: everywhere in the plugins, then in the data folder."""
    for folder in ('plugins/builder', 'plugins/builder/data', 'plugins/other', 'plugins/other/data', 'data'):
        for root, _, files in os.walk(os.path.join(folder, location)):
            for found in (name, name + '.xored'):
                if found in files:
                    return None, os.path.join(root, found)
    return None, None


def load_build_svc_module():
    """Import app/build_svc.py with stand-ins for the modules it takes from Docker and from Caldera."""
    stubs = {name: types.ModuleType(name) for name in ('docker', 'app', 'app.utility', 'app.utility.base_service')}
    stubs['docker'].from_env = MagicMock()
    stubs['app.utility.base_service'].BaseService = FakeBaseService
    spec = importlib.util.spec_from_file_location('builder_build_svc', PLUGIN_DIR / 'app' / 'build_svc.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A Caldera folder with an empty builder plugin, another plugin with the references and some other files."""
    monkeypatch.chdir(tmp_path)
    for folder in ('plugins/builder/build', 'plugins/builder/payloads', 'plugins/other/payloads', 'outside'):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / 'outside' / 'read-only').mkdir(mode=0o500)
    (tmp_path / 'outside' / TARGET).write_text(OUTSIDE_TEXT)
    for name in REFERENCES:
        (tmp_path / 'plugins' / 'other' / 'payloads' / name).write_text('reference')
    yield tmp_path
    shutil.rmtree(tmp_path / 'plugins', ignore_errors=True)
    if (tmp_path / 'plugins').exists():
        # Python cannot remove every folder that these tests make
        subprocess.run(['chmod', '-R', 'u+rwx', str(tmp_path / 'plugins')], check=True)
        subprocess.run(['rm', '-r', str(tmp_path / 'plugins')], check=True)


@pytest.fixture
def payloads(server):
    return server / 'plugins' / 'builder' / 'payloads'


@pytest.fixture
def file_calls(server, payloads):
    return FileCalls(folders=[payloads, payloads.with_name('build')],
                     files=(server / 'plugins' / 'other' / 'payloads').iterdir())


@pytest.fixture
def build_svc(server, file_calls):
    module = load_build_svc_module()
    file_calls.watch(module)
    svc = module.BuildService(services=dict(file_svc=MagicMock(find_file_path=AsyncMock(side_effect=find_file_path))))
    asyncio.run(svc.stage_enabled_dockers())
    return svc


@pytest.fixture
def build(payloads, build_svc):
    """Run one whole build; `output` plays the container and writes into the build folder."""
    def _build(output, target=TARGET, language=LANGUAGE, references=REFERENCES):
        build_dir = payloads.with_name('build')
        container = build_svc.docker_client.containers.run.return_value
        container.wait.side_effect = lambda: output(build_dir / language)
        executor = types.SimpleNamespace(name='sh', platform='linux', language=language, code='source code',
                                         command=None, build_target=target, payloads=list(references),
                                         additional_info=dict())
        try:
            asyncio.run(build_svc.generate_ability_execution_method(MagicMock(ability_id='123'), executor))
        finally:
            assert set(os.listdir(build_dir)) == set(ENVIRONMENTS), 'a build leaves nothing beside the build folders'
            if language in ENVIRONMENTS:
                assert os.listdir(build_dir / language) == [], 'the build folder is empty, however the build ended'

    return _build


def write_file(text=BUILT, name=TARGET):
    return lambda build_dir: (build_dir / name).write_text(text)


def copy_reference(build_dir):
    """Build something out of the first reference, or out of nothing if there is none."""
    references = [build_dir / name for name in REFERENCES if (build_dir / name).exists()]
    (build_dir / TARGET).write_text(references[0].read_text() if references else BUILT)


def hard_link_to_other_output(path):
    other = path.with_name('other-' + path.name)
    other.write_text(BUILT)
    path.hardlink_to(other)


def link_to_other_output(path):
    other = path.with_name('other-' + path.name)
    other.write_text(BUILT)
    path.symlink_to(other.name)


def make_folder(path, mode=0o755):
    (path / 'folder').mkdir(parents=True)
    (path / 'folder' / 'file').write_text(BUILT)
    (path / 'folder' / 'linked folder').symlink_to(Path('outside', 'read-only').resolve())
    (path / path.name).symlink_to(Path('outside', TARGET).resolve())
    (path / 'folder').chmod(mode)
    path.chmod(mode)


def make_nested_folders(path, name='folder' * 40, levels=20):
    """Put a read-only folder in so many folders that its path is too long to use."""
    make_folder(path / 'innermost', mode=0o500)
    for _ in range(levels):
        outer = path.with_name('outer')
        outer.mkdir()
        path.rename(outer / name)
        outer.rename(path)
    (path / path.name).symlink_to(Path('outside', TARGET).resolve())


# Everything a build can leave behind under a name, other than a regular file
NOT_REGULAR_FILES = {
    'absolute link to a file': lambda path: path.symlink_to(Path('outside', TARGET).resolve()),
    'relative link to a file': lambda path: path.symlink_to(os.path.relpath(Path('outside', TARGET), path.parent)),
    'link to a folder': lambda path: path.symlink_to(Path('outside').resolve()),
    'link to another build output': link_to_other_output,
    'link to nothing': lambda path: path.symlink_to('missing'),
    'link to itself': lambda path: path.symlink_to(path.name),
    'folder': make_folder,
    'read-only folder': lambda path: make_folder(path, mode=0o500),
    'folder without access': lambda path: make_folder(path, mode=0),
    'nested folders': make_nested_folders,
    'named pipe': os.mkfifo,
}
BUILD_OUTPUT = {'regular file': lambda path: path.write_text(BUILT),
                'hard link to another build output': hard_link_to_other_output, **NOT_REGULAR_FILES}


def stop(error):
    def _stop(build_dir):
        raise error('the build ends here')
    return _stop


# Everything a build can do to end before its output is staged
EARLY_ENDS = {
    'error log that is not text': lambda build_dir: (build_dir / ERROR_LOG).write_bytes(b'\xff\xfe\xff'),
    'error log that is not JSON': lambda build_dir: (build_dir / ERROR_LOG).write_text('not JSON'),
    'error log with other JSON': lambda build_dir: (build_dir / ERROR_LOG).write_text('{}'),
    'read-only build folder': lambda build_dir: build_dir.chmod(0o500),
    'build folder without access': lambda build_dir: build_dir.chmod(0),
    'error of the Docker client': stop(OSError),
    'stop of the server': stop(KeyboardInterrupt),
}

NOT_FILE_NAMES = ['', '.', '..', '../..', './' + TARGET, TARGET + '/', 'out/' + TARGET, 'out/../' + TARGET,
                  '../../../outside/' + TARGET, '../../../../outside/' + TARGET, '{server}/outside/' + TARGET]


def snapshot(server, *apart_from):
    """Every path of the server with its mode and content, apart from what is in the given folders of the plugin."""
    skipped = {server / 'plugins' / 'builder' / name for name in apart_from}
    paths = []
    for root, dirs, files in os.walk(server):
        paths += [Path(root, name) for name in dirs + files]
        dirs[:] = [name for name in dirs if Path(root, name) not in skipped]
    return {path: (path.lstat().st_mode, os.readlink(path) if path.is_symlink()
                   else path.is_file() and path.read_bytes()) for path in paths}


def is_build_output(path):
    return path.is_file() and not path.is_symlink() and path.read_text() == BUILT


def find_file_operations():
    """Every call in the plugin that works on a file or folder, by place, and the names of all calls seen."""
    operations, calls = {}, set()
    for path in PLUGIN_DIR.rglob('*.py'):
        if {'tests', 'build', 'payloads'} & set(path.relative_to(PLUGIN_DIR).parts):
            continue
        nodes = list(ast.walk(ast.parse(path.read_text(encoding='utf-8'))))
        names = {'open'}
        for node in nodes:
            if isinstance(node, ast.Import):
                names |= {alias.asname or alias.name for alias in node.names if alias.name in FILE_MODULES}
            elif isinstance(node, ast.ImportFrom) and node.module in FILE_MODULES:
                names |= {alias.asname or alias.name for alias in node.names}
        for node in nodes:
            called = ast.unparse(node.func) if isinstance(node, ast.Call) else ''
            if called.split('.')[0] in names and not called.startswith('os.path.'):
                calls.add(called)
                if called not in QUESTIONS:
                    operations[os.path.realpath(path), node.lineno, node.end_lineno] = called
    return operations, calls


class TestStagePayload:

    def test_regular_file_is_staged(self, build, payloads):
        build(write_file())
        assert [p.name for p in payloads.iterdir()] == [TARGET]
        assert is_build_output(payloads / TARGET)

    def test_donut_file_is_staged_as_exe(self, build, payloads):
        build(write_file(name='payload.donut'), target='payload.donut')
        assert [p.name for p in payloads.iterdir()] == ['payload.donut.exe']

    def test_new_build_replaces_staged_payload(self, build, payloads):
        build(write_file('first'))
        build(write_file('second'))
        assert (payloads / TARGET).read_text() == 'second'

    def test_build_without_output_stages_nothing(self, build, payloads, caplog):
        build(write_file())
        build(lambda build_dir: None)
        assert list(payloads.iterdir()) == []
        assert 'not staging' not in caplog.text

    @pytest.mark.parametrize('kind', NOT_REGULAR_FILES)
    def test_other_output_is_not_staged(self, kind, build, payloads, caplog):
        build(lambda build_dir: NOT_REGULAR_FILES[kind](build_dir / TARGET))
        assert list(payloads.iterdir()) == []
        assert caplog.text.count('not staging') == 1

    @pytest.mark.parametrize('name', [TARGET, 'payload.donut'])
    @pytest.mark.parametrize('kind', NOT_REGULAR_FILES)
    def test_whatever_has_the_name_of_the_payload_is_replaced(self, kind, name, build, payloads):
        staged = payloads / name.replace('.donut', '.donut.exe')
        NOT_REGULAR_FILES[kind](staged)
        build(write_file(name=name), target=name)
        assert is_build_output(staged)

    @pytest.mark.parametrize('target', NOT_FILE_NAMES)
    def test_target_that_is_not_a_file_name_is_refused(self, target, build, payloads, server, caplog):
        build(write_file())
        build(write_file('second'), target=target.format(server=server))
        assert is_build_output(payloads / TARGET), 'the payload of the build before is still there'
        assert caplog.text.count('not staging') == 1


class TestBuildFolder:

    @pytest.mark.parametrize('kind', BUILD_OUTPUT)
    def test_error_log_is_read_if_it_is_a_regular_file(self, kind, build, build_svc, caplog):
        caplog.set_level(logging.DEBUG)
        build(lambda build_dir: BUILD_OUTPUT[kind](build_dir / build_svc.error_file))
        assert (BUILT in caplog.text) == (kind not in NOT_REGULAR_FILES)

    @pytest.mark.parametrize('mode', [0o500, 0o300, 0])
    def test_later_builds_work_after_a_build_locks_its_folder(self, mode, build, payloads):
        build(lambda build_dir: build_dir.chmod(mode))
        build(write_file())
        assert is_build_output(payloads / TARGET)

    def test_later_builds_work_after_a_build_leaves_many_nested_folders(self, build, payloads):
        build(lambda build_dir: make_nested_folders(build_dir / 'nested', name='f', levels=sys.getrecursionlimit()))
        build(write_file())
        assert is_build_output(payloads / TARGET)

    @pytest.mark.parametrize('end, language, error', [
        ('error log that is not text', 'go_linux', UnicodeDecodeError),
        ('error log that is not JSON', 'csharp', ValueError),
        pytest.param('read-only build folder', 'go_linux', PermissionError, marks=NOT_FOR_ROOT),
        ('stop of the server', 'go_linux', KeyboardInterrupt),
    ])
    def test_build_folder_is_empty_after_a_build_that_ends_early(self, end, language, error, build, payloads, server):
        def output(build_dir):
            write_file()(build_dir)
            (build_dir / 'left-behind.dll').symlink_to(server / 'outside' / TARGET)
            EARLY_ENDS[end](build_dir)

        with pytest.raises(error):
            build(output, language=language)
        build(write_file('second'), language=language)
        assert (payloads / TARGET).read_text() == 'second'

    def test_container_is_stopped_if_the_server_does_not_wait_for_it(self, build, build_svc):
        container = build_svc.docker_client.containers.run.return_value
        build(write_file())
        container.kill.assert_not_called()
        container.kill.side_effect = OSError('no connection')
        with pytest.raises(KeyboardInterrupt):
            build(stop(KeyboardInterrupt))
        container.kill.assert_called_once_with()

    def test_reference_that_is_a_link_is_refused(self, build, payloads, server):
        (payloads / 'reference.dll').symlink_to(server / 'outside' / TARGET)
        with pytest.raises(FileNotFoundError, match='reference.dll'):
            build(copy_reference, language='csharp')
        assert not (payloads / TARGET).exists()


class TestBuildStaysInItsFolders:
    """One rule for every environment, every kind of output, every way to end, every name an ability can give and every
    file operation of the plugin: a build works in the build folder and the payloads folder, only its own output and
    regular files are used, and nothing stays in the build folder."""

    @staticmethod
    def build_every_name(kind, language, build, build_svc, payloads):
        """Run a build that leaves `kind` under every name the service uses, with `kind` in the payloads folder too."""
        names = {TARGET, build_svc.error_file}

        def output(build_dir):
            for path in list(build_dir.iterdir()):
                names.add(path.name)
                path.unlink()
            for name in names:
                BUILD_OUTPUT[kind](build_dir / name)

        for path in payloads.iterdir():
            path.unlink()
        BUILD_OUTPUT[kind](payloads / TARGET)
        others = set(payloads.iterdir()) - {payloads / TARGET}
        build(output, language=language)
        assert any(name.startswith(build_svc.build_file) for name in names), 'the source file was not found'
        return others

    @staticmethod
    def find_steps(build, build_svc, language):
        """The methods of the service that a build calls."""
        methods = [name for name, _ in inspect.getmembers(type(build_svc), inspect.isfunction)
                   if name in vars(type(build_svc)) and name != '__init__']
        with contextlib.ExitStack() as patches:
            spies = {name: patches.enter_context(patch.object(build_svc, name, wraps=getattr(build_svc, name)))
                     for name in methods}
            build(write_file(), language=language)
        return {name for name, spy in spies.items() if spy.called}

    def test_subjects_are_found(self, build, build_svc):
        operations, calls = find_file_operations()
        assert len(ENVIRONMENTS) >= 5
        assert len(operations) >= 10
        assert QUESTIONS <= calls, 'remove what the plugin no longer calls'
        assert ERROR_LOG == build_svc.error_file
        with_references = set()
        for language in ENVIRONMENTS:
            build_svc.file_svc.find_file_path.reset_mock()
            steps = self.find_steps(build, build_svc, language)
            assert len(steps - CLEAN_UP) >= 8
            assert CLEAN_UP <= steps, 'remove what a build no longer calls'
            if build_svc.file_svc.find_file_path.called:
                with_references.add(language)
        assert len(with_references) >= 3

    @pytest.mark.parametrize('kind', BUILD_OUTPUT)
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_kind_of_output(self, language, kind, build, build_svc, file_calls, payloads, server, caplog):
        caplog.set_level(logging.DEBUG)
        before = snapshot(server, 'build', 'payloads')
        others = self.build_every_name(kind, language, build, build_svc, payloads)
        staged = set() if kind in NOT_REGULAR_FILES else {payloads / TARGET}
        assert set(payloads.rglob('*')) == others | staged

        build(write_file(), language=language)
        assert set(payloads.rglob('*')) == others | {payloads / TARGET}
        assert all(is_build_output(path) for path in payloads.iterdir())
        assert snapshot(server, 'build', 'payloads') == before
        assert file_calls.outside == []
        assert 'Container for' in caplog.text and 'not part of the build' not in caplog.text

    @pytest.mark.parametrize('end', EARLY_ENDS)
    def test_every_early_end(self, end, build, file_calls, payloads, server, caplog):
        """The build folder is checked after every build, in the `build` fixture."""
        caplog.set_level(logging.DEBUG)
        before = snapshot(server, 'build', 'payloads')
        ended = []
        for language in ENVIRONMENTS:
            def output(build_dir):
                write_file()(build_dir)
                for number, kind in enumerate(BUILD_OUTPUT.values()):
                    kind(build_dir / 'left-behind-{}'.format(number))
                ended.append(language)
                EARLY_ENDS[end](build_dir)

            with contextlib.suppress(OSError, ValueError, LookupError, KeyboardInterrupt):
                build(output, language=language)
            assert ended[-1] == language
            assert all(is_build_output(path) for path in payloads.iterdir())

        for language in ENVIRONMENTS:
            build(copy_reference, language=language)
            assert (payloads / TARGET).read_text() in ('reference', BUILT)
        assert snapshot(server, 'build', 'payloads') == before
        assert file_calls.outside == []
        assert 'not part of the build' not in caplog.text

    def test_every_build_folder_is_empty_after_a_start(self, build_svc, payloads):
        build_dir = payloads.with_name('build')
        for language in ENVIRONMENTS:
            for number, kind in enumerate(BUILD_OUTPUT.values()):
                kind(build_dir / language / 'left-behind-{}'.format(number))
        asyncio.run(build_svc.stage_enabled_dockers())
        assert set(build_dir.rglob('*')) == {build_dir / language for language in ENVIRONMENTS}

    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_step_that_fails(self, language, build, build_svc):
        """Each step fails before and after its work. The build folder is checked in the `build` fixture."""
        def failing(function, works_first, error):
            async def fail_async(*args, **kwargs):
                if works_first:
                    await function(*args, **kwargs)
                raise error('this step fails')

            def fail(*args, **kwargs):
                if works_first:
                    function(*args, **kwargs)
                raise error('this step fails')

            return fail_async if inspect.iscoroutinefunction(function) else fail

        for step in self.find_steps(build, build_svc, language) - CLEAN_UP:
            for works_first, error in ((False, OSError), (True, KeyboardInterrupt)):
                with patch.object(build_svc, step, failing(getattr(build_svc, step), works_first, error)):
                    with pytest.raises(error, match='this step fails'):
                        build(write_file(), language=language)

    @pytest.mark.parametrize('place', ['build', 'payloads'])
    @pytest.mark.parametrize('kind', BUILD_OUTPUT)
    def test_every_leftover_with_the_name_of_a_reference(self, kind, place, build, build_svc, file_calls, payloads,
                                                         server, caplog):
        """The references are looked up in all plugins, so what is left behind in this one can be found first."""
        def leave_behind(folder):
            for name in REFERENCES:
                BUILD_OUTPUT[kind](folder / name)

        caplog.set_level(logging.DEBUG)
        before = snapshot(server, 'build', 'payloads')
        if place == 'payloads':
            leave_behind(payloads)
        languages = list(ENVIRONMENTS)
        for language, other in zip(languages, languages[1:] + languages[:1]):
            if place == 'build':
                leave_behind(payloads.with_name('build') / other)
            build_svc.file_svc.find_file_path.reset_mock()
            with contextlib.suppress(FileNotFoundError):
                build(copy_reference, language=language)
            found = [asyncio.run(find_file_path(*call.args))[1]
                     for call in build_svc.file_svc.find_file_path.await_args_list]
            if all(stat.S_ISREG(os.lstat(path).st_mode) for path in found):
                assert (payloads / TARGET).read_text() in ('reference', BUILT)
                (payloads / TARGET).unlink()
            assert not (payloads / TARGET).exists(), 'a build without its reference has no output'
        assert snapshot(server, 'build', 'payloads') == before
        assert file_calls.outside == []
        assert 'not part of the build' not in caplog.text

    @pytest.mark.parametrize('name', NOT_FILE_NAMES)
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_name(self, language, name, build, file_calls, payloads, server, caplog):
        def output(build_dir):
            write_file()(build_dir)
            (build_dir / 'out').symlink_to(server / 'outside')

        caplog.set_level(logging.DEBUG)
        (payloads / 'out').symlink_to(server / 'outside')
        (payloads / TARGET).write_text('first')
        name = name.format(server=server)
        before = snapshot(server, 'build')
        build(output, target=name, language=language)
        assert snapshot(server, 'build') == before

        with contextlib.suppress(FileNotFoundError):  # core knows no payload with such a name, and the build stops
            build(lambda build_dir: None, target='other', language=language, references=[name + '.dll', name + '.tar'])
        assert snapshot(server, 'build') == before
        assert file_calls.outside == []
        assert 'not part of the build' not in caplog.text

    @pytest.mark.parametrize('language', NOT_FILE_NAMES)
    def test_every_environment_name(self, language, build, file_calls, server):
        before = snapshot(server)
        file_calls.lines.clear()
        build(write_file(), language=language.format(server=server))
        assert file_calls.lines == set()
        assert snapshot(server) == before

    @NOT_FOR_ROOT
    def test_every_file_operation(self, build, build_svc, file_calls, payloads):
        for language in ENVIRONMENTS:
            self.build_every_name('regular file', language, build, build_svc, payloads)
        for kind in BUILD_OUTPUT:
            self.build_every_name(kind, LANGUAGE, build, build_svc, payloads)
        operations, _ = find_file_operations()
        not_reached = [(called, path, first) for (path, first, last), called in operations.items()
                       if not any(path == file and first <= line <= last for file, line in file_calls.lines)]
        assert not_reached == [], 'these file operations are not covered by the builds of this test'
        assert file_calls.outside == []
