"""Tests for how the build service runs builds and stages their output into the payloads folder.

Docker and Caldera's base service are replaced by small fakes, so the tests need neither a Docker daemon nor a
Caldera checkout. They run build commands and commands of agents for real, so they need `sh` and /bin/bash.
"""
import ast
import asyncio
import contextlib
import errno
import fcntl
import functools
import importlib.util
import inspect
import itertools
import logging
import os
import re
import shlex
import shutil
import stat
import string
import subprocess
import sys
import types
import unicodedata
from concurrent.futures import ThreadPoolExecutor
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
QUESTIONS = {'os.access', 'os.getuid', 'os.readlink', 'os.stat'}
# If one of these fails, there is nothing left that could clean up after a build
CLEAN_UP = {'_remove_build_directory', '_empty_folder', '_unlock_folder', '_remove_container',
            '_set_urllib3_logging', '_unset_urllib3_logging'}
# Why a container cannot pass anything on to another build with these options. The volumes have a check of their own.
HARMLESS_OPTIONS = {
    'image': 'containers do not change it',
    'command': 'has the names of this build only',
    'working_dir': 'is a path in the container',
    'user': 'is the user of the server, so the server can remove what a build writes',
    'labels': 'tell the next start which containers to remove',
    'detach': 'the server waits for the container itself',
}
# What cmd.exe or PowerShell reads as more than a letter of a name, or what no file name can have on Windows
WINDOWS_SIGNS = set('"$%&\'()*,/:;<=>?[\\]^`{|}') | set(string.whitespace)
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


class Killed(BaseException):
    """The server process does not exist any more."""


class ServerProcess:
    """Counts what the server does with files and with Docker, and can be interrupted at any of these steps."""

    def __init__(self):
        self.steps = 0
        self.interrupt_at = self.error = None
        self.others = lambda: None

    def step(self):
        """Every step comes here first. Nothing that a killed server does has an effect, not even its clean-up."""
        self.others()
        self.steps += 1
        if self.interrupt_at and (self.steps == self.interrupt_at or
                                  self.steps > self.interrupt_at and self.error is Killed):
            raise self.error('the server is interrupted here')

    def kill(self, *_):
        self.interrupt_at, self.error = self.steps, Killed
        raise Killed

    @contextlib.contextmanager
    def interrupted(self, step=None, error=Killed):
        """Interrupt what is done here at a step, or where it calls `kill`."""
        self.steps, self.interrupt_at, self.error = 0, step, error
        try:
            with contextlib.suppress(error):
                yield
        finally:
            self.interrupt_at = self.error = None


class FakeDocker:
    """Keeps containers like a Docker daemon does: they do not end when the server ends."""

    def __init__(self, process):
        self.process = process
        self.known = []
        self.created = []
        self.volumes = []
        self.exit_code = 0
        self.output = lambda folder: None
        self.client = types.SimpleNamespace(images=MagicMock(), containers=types.SimpleNamespace(
            create=self.create, run=self.run, list=self.list))

    def create(self, **options):
        self.process.step()
        container = FakeContainer(self, options)
        self.known.append(container)
        self.created.append(container)
        self.volumes.append(container)  # an image can ask for a volume without a name
        return container

    def run(self, remove=False, **options):
        container = self.create(**options)
        container.remove_at_end = remove
        container.start()
        return container

    def list(self, all=False, sparse=False):
        self.process.step()
        assert sparse, 'only a short list works while a container is being removed'
        return [container for container in self.known if all or container.status == 'running']


class FakeContainer:
    can_be_removed = True
    remove_at_end = False

    def __init__(self, docker, options):
        self.docker, self.options = docker, options
        self.status, self.short_id = 'created', uuid4().hex[:12]
        self.folder, = [Path(path) for path, volume in options['volumes'].items()
                        if volume['bind'] == options['working_dir']]
        self.attrs = dict(Labels=options.get('labels'),
                          Mounts=[dict(Type='volume', Source='/var/lib/docker/volumes/1/_data')] +
                                 [dict(Type='bind', Source=path, Destination=volume['bind'])
                                  for path, volume in options['volumes'].items()])
        self.seen = 0

    def start(self):
        self.docker.process.step()
        self.status = 'running'

    def wait(self, timeout=None):
        self.docker.process.step()
        self.docker.output(self.folder)
        if self.status == 'removed':
            return {'StatusCode': 137}
        self.status = 'exited'
        if self.remove_at_end:
            self.docker.known.remove(self)
        return {'StatusCode': self.docker.exit_code}

    def kill(self):
        self.remove(force=True)

    def remove(self, force=False, v=False):
        self.docker.process.step()
        if not self.can_be_removed or self.status == 'running' and not force:
            raise RuntimeError('this container cannot be removed')
        self.status = 'removed'
        self.docker.known.remove(self)
        if v:
            self.docker.volumes.remove(self)

    def write_on(self):
        """Write something else under every name that a build uses, as long as the container runs and has its folder.
        Some names are a folder and a link in turn, so what the server has just seen there is always out of date."""
        if self.status == 'running' and self.folder.is_dir():
            for name in (TARGET, ERROR_LOG, *REFERENCES):
                (self.folder / name).write_text(OUTSIDE_TEXT)
            self.seen += 1
            for number, (mode, target) in enumerate([(0o755, 'outside'), (0, 'outside/read-only')] * 2):
                path = self.folder / 'changing-{}'.format(number)
                if path.is_symlink():
                    path.unlink()
                elif path.exists():
                    path.chmod(0o700)
                    shutil.rmtree(path)
                if (self.seen + number // 2) % 2:
                    path.symlink_to(Path(target).resolve())
                else:
                    path.mkdir()
                    (path / 'file').write_text(OUTSIDE_TEXT)
                    path.chmod(mode)


class FileCalls:
    """Notes every call the service makes to a file function: the line of the call and where its paths lead."""

    def __init__(self, process, folders, files):
        self.process = process
        self.of_other_user = set()
        self.folders = [os.path.realpath(folder) for folder in folders]
        self.files = [os.path.realpath(file) for file in files]
        self.lines = set()
        self.outside = []
        self.opened = set()

    def close_all(self, apart_from=frozenset()):
        """What the system does when a process ends, however it ends."""
        for folder in self.opened - apart_from:
            os.close(folder)
            self.opened.remove(folder)

    @staticmethod
    def path_of(folder):
        """The path of a folder that is open."""
        if sys.platform == 'darwin':
            return os.fsdecode(fcntl.fcntl(folder, fcntl.F_GETPATH, bytes(1024)).rstrip(b'\0'))
        return os.readlink('/proc/self/fd/{}'.format(folder))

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
            self.process.step()
            if function is os.chmod and os.path.realpath(args[0]) in self.of_other_user:
                raise PermissionError(errno.EPERM, 'Operation not permitted', args[0])
            if function is open:
                assert not Path(args[0]).is_fifo(), 'opening a named pipe would never end'
            folders = [folder for name, folder in kwargs.items() if name.endswith('dir_fd')]
            for number, path in enumerate(args[:1] if function is open else (*args, *kwargs.values())):
                if function is os.scandir and isinstance(path, int):
                    path = self.path_of(path)
                if isinstance(path, (str, os.PathLike)):
                    if folders:
                        path = os.path.join(self.path_of(folders[min(number, len(folders) - 1)]), path)
                    self._check(function, path, kwargs)
            result = function(*args, **kwargs)
            if function is os.open:
                self.opened.add(result)
            elif function is os.close:
                self.opened.remove(args[0])
            return result
        return call

    def _check(self, function, path, options):
        removes = function.__name__ in ('remove', 'unlink', 'rmdir', 'rmtree')
        # Then a link leaves alone what it points to
        not_followed = removes or function is os.rename or not options.get('follow_symlinks', True)
        folder, name = os.path.split(os.path.normpath(os.path.abspath(path)))
        real = os.path.join(os.path.realpath(folder), name) if not_followed else os.path.realpath(path)
        allowed = [str(parent) for parent in Path(real).parents] + ([] if removes else [real])
        if real not in self.files and not set(self.folders) & set(allowed):
            self.outside.append((function.__name__, real))


async def find_file_path(name, location=''):
    """Look for a file like Caldera's file service does: everywhere in the plugins, then in the data folder."""
    for folder in ('plugins/builder', 'plugins/builder/data', 'plugins/other', 'plugins/other/data', 'data'):
        for root, _, files in os.walk(os.path.join(folder, location)):
            for found in (name, name + '.xored'):
                if found in files:
                    return None, os.path.join(root, found)
    return None, None


def load_build_svc_module(client):
    """Import app/build_svc.py with stand-ins for the modules it takes from Docker and from Caldera."""
    stubs = {name: types.ModuleType(name) for name in ('docker', 'app', 'app.utility', 'app.utility.base_service')}
    stubs['docker'].from_env = lambda: client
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
    logging.getLogger('urllib3').setLevel(logging.NOTSET)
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
def process():
    return ServerProcess()


@pytest.fixture
def fake_docker(process):
    return FakeDocker(process)


@pytest.fixture
def file_calls(process, server, payloads):
    calls = FileCalls(process, folders=[payloads, payloads.with_name('build')],
                      files=(server / 'plugins' / 'other' / 'payloads').iterdir())
    yield calls
    calls.close_all()


@pytest.fixture
def start(server, file_calls, fake_docker):
    """Start the plugin like Caldera does. A second call is the next start of the server, or another server that is
    started while the first one still runs."""
    def _start(first_one_still_runs=False):
        if not first_one_still_runs:
            file_calls.close_all()
        module = load_build_svc_module(fake_docker.client)
        file_calls.watch(module)
        file_svc = MagicMock(find_file_path=AsyncMock(side_effect=find_file_path))
        svc = module.BuildService(services=dict(file_svc=file_svc))
        asyncio.run(svc.stage_enabled_dockers())
        return svc
    return _start


@pytest.fixture
def build_svc(start):
    return start()


class AdditionalInfo(dict):
    """Notes every key that it is asked for and does not have, also if that raises nothing."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.missing = set()

    def __contains__(self, key):
        found = super().__contains__(key)
        if not found:
            self.missing.add(key)
        return found

    def __missing__(self, key):
        self.missing.add(key)
        raise KeyError(key)

    def get(self, key, default=None):
        return self[key] if key in self else default


class CalderaObject(types.SimpleNamespace):
    """Looks into its `additional_info` for a field that it does not have, like an ability or an executor of Caldera."""

    HOOKS = {}  # Caldera has one for all executors

    def __getattr__(self, name):
        try:
            return super().__getattribute__('additional_info')[name]
        except KeyError:
            raise AttributeError(name)


class CalderaAbility(CalderaObject):
    """Hands its executors out one after the other, like an ability of Caldera: they are no list."""

    @property
    def executors(self):
        yield from self.executor_list


def make_executor(target=TARGET, language=LANGUAGE, references=REFERENCES, code='source code', **additional_info):
    return CalderaObject(name='sh', platform='linux', language=language, code=code, command=None, build_target=target,
                         payloads=list(references), additional_info=AdditionalInfo(additional_info))


def run_build(svc, fake_docker, output, exit_code=0, executor=None, **kwargs):
    """Run one whole build; `output` plays the container and writes into the folder of the build."""
    fake_docker.output, fake_docker.exit_code = output, exit_code
    executor = executor or make_executor(**kwargs)
    asyncio.run(svc.generate_ability_execution_method(MagicMock(ability_id='123'), executor))
    return executor


@pytest.fixture
def build(payloads, build_svc, fake_docker):
    def _build(output, **kwargs):
        before = os.listdir(payloads.with_name('build'))
        try:
            return run_build(build_svc, fake_docker, output, **kwargs)
        finally:
            assert os.listdir(payloads.with_name('build')) == before, 'the build has removed its folder'
            assert fake_docker.known == fake_docker.volumes == [], 'nothing is left in Docker, however the build ended'
            assert logging.getLogger('urllib3').level == logging.NOTSET, 'the log level is as it was before'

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
    """Every path of the server with its mode and content, apart from what is in the given folders of the plugin, and
    from paths that are too long to use."""
    skipped = {server / 'plugins' / 'builder' / name for name in apart_from}
    paths = []
    for root, dirs, files in os.walk(server):
        paths += [Path(root, name) for name in dirs + files]
        dirs[:] = [name for name in dirs if Path(root, name) not in skipped]
    return {path: (path.lstat().st_mode, os.readlink(path) if path.is_symlink()
                   else path.is_file() and path.read_bytes()) for path in paths if len(os.fsencode(path)) < 1000}


def run_repair(text):
    """Do what the log says, like an administrator."""
    command = text.split('To repair them: ')[1]
    # Everything belongs to this user already, and only root could do it before the folder is open again
    subprocess.run(['sh', '-ec', 'sudo() { [ "$1" = chown ] || "$@"; }; ' + command], check=True)


def is_folder(path):
    return path.is_dir() and not path.is_symlink()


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
    def test_whatever_has_the_name_of_the_payload_is_replaced(self, kind, name, build, payloads, server, caplog):
        """Apart from a folder: that one is not from a build, so it stays with everything in it."""
        staged = payloads / name.replace('.donut', '.donut.exe')
        NOT_REGULAR_FILES[kind](staged)
        before = snapshot(server)
        build(write_file(name=name), target=name)
        if is_folder(staged):
            assert snapshot(server) == before
            assert caplog.text.count('is the name of a folder in plugins/builder/payloads') == 1
        else:
            assert is_build_output(staged)

    def test_part_of_a_payload_is_removed(self, build, build_svc, payloads):
        def disk_is_full(src, dst):
            Path(dst).write_text(BUILT[:5])
            raise OSError(errno.ENOSPC, 'No space left on device')

        with patch.object(type(build_svc)._stage_payload.__globals__['shutil'], 'move', disk_is_full):
            with pytest.raises(OSError, match='No space left'):
                build(write_file())
        assert list(payloads.iterdir()) == []

    @pytest.mark.parametrize('target', NOT_FILE_NAMES)
    def test_target_that_is_not_a_file_name_is_refused(self, target, build, build_svc, payloads, server, caplog):
        target = target.format(server=server)
        build(write_file())
        build(write_file('second'), target=target)
        assert caplog.text.count('Not building') == 1
        build_svc._stage_payload(str(payloads.with_name('build')), target)
        assert caplog.text.count('not staging') == 1
        assert is_build_output(payloads / TARGET), 'the payload of the build before is still there'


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

    def test_build_has_a_time_limit(self, build, build_svc):
        with patch.object(FakeContainer, 'wait', side_effect=OSError('timed out')) as wait:
            with pytest.raises(OSError, match='timed out'):
                build(write_file())
        assert wait.call_args.kwargs == dict(timeout=build_svc.build_time_limit)
        assert build_svc.build_time_limit > 0

    def test_reference_that_is_a_link_is_refused(self, build, payloads, server, caplog):
        (payloads / 'reference.dll').symlink_to(server / 'outside' / TARGET)
        build(copy_reference, language='csharp')
        assert "'reference.dll' is not a regular file" in caplog.text
        assert not (payloads / TARGET).exists()


class TestNextStart:

    def test_container_that_lives_on_is_removed(self, start, process, fake_docker, payloads):
        with process.interrupted():
            run_build(start(), fake_docker, process.kill)
        assert [container.status for container in fake_docker.known] == ['running']
        start()
        assert fake_docker.known == []

    def test_every_build_has_a_folder_of_its_own(self, build, fake_docker):
        build(write_file())
        build(write_file())
        first, second = [container.folder for container in fake_docker.created]
        assert first != second

    def test_container_of_another_installation_stays(self, start, process, fake_docker, tmp_path_factory, monkeypatch):
        with process.interrupted():
            run_build(start(), fake_docker, process.kill)
        containers = list(fake_docker.known)
        other = tmp_path_factory.mktemp('other')
        for folder in ('build', 'payloads'):
            (other / 'plugins' / 'builder' / folder).mkdir(parents=True)
        monkeypatch.chdir(other)
        start()
        assert fake_docker.known == containers != []

    @pytest.mark.parametrize('prefix', ['', '/host_mnt'])
    def test_container_of_an_older_version_is_removed(self, prefix, start, fake_docker, payloads):
        """It has no label, but it has the folder of its environment in the build folder. Any other container stays."""
        build_dir = payloads.with_name('build')
        workdir = ENVIRONMENTS[LANGUAGE]['workdir']
        containers = [fake_docker.create(working_dir=path, volumes={str(folder): dict(bind=path)}) for folder, path in [
            *((build_dir / language, env['workdir']) for language, env in ENVIRONMENTS.items()),
            (build_dir / LANGUAGE, '/elsewhere'), (build_dir / 'other', workdir), (build_dir, workdir),
            (payloads, workdir), (build_dir.with_name('build-other') / LANGUAGE, workdir)]]
        for container in containers:
            for mount in container.attrs['Mounts']:
                mount['Source'] = prefix + mount['Source']
        start()
        assert fake_docker.known == containers[len(ENVIRONMENTS):]

    def test_label_is_the_same_through_a_link(self, start, process, fake_docker, server):
        with process.interrupted():
            run_build(start(), fake_docker, process.kill)
        fake_docker.known[0].attrs['Mounts'] = []
        (server / 'plugins' / 'builder').rename(server / 'plugins' / 'moved')
        (server / 'plugins' / 'builder').symlink_to('moved')
        labels = fake_docker.known[0].attrs['Labels']
        labels.update({name: value.replace('/plugins/builder/', '/plugins/moved/') for name, value in labels.items()})
        start()
        assert fake_docker.known == []

    @pytest.mark.parametrize('call', ['list', 'remove'])
    def test_builds_work_if_docker_cannot_clean_up(self, call, start, process, fake_docker, payloads, caplog):
        with process.interrupted():
            run_build(start(), fake_docker, process.kill)
        failing = fake_docker.client.containers if call == 'list' else FakeContainer
        with patch.object(failing, call, side_effect=OSError('no connection')):
            svc = start()
        assert caplog.text.count('no connection') == 1
        run_build(svc, fake_docker, write_file())
        assert is_build_output(payloads / TARGET)

    @pytest.mark.parametrize('folder', ['', 'folder'])
    @pytest.mark.parametrize('kind', BUILD_OUTPUT)
    def test_payloads_are_regular_files_after_a_start(self, kind, folder, start, payloads, server, caplog):
        (payloads / folder).mkdir(exist_ok=True)
        (payloads / folder / 'ordinary').write_text('ordinary')
        BUILD_OUTPUT[kind](payloads / folder / TARGET)

        def find_payloads():
            """Look through the folder like Caldera does, with the folders that a path leads to."""
            paths = [os.path.join(root, name) for root, folders, files in os.walk(payloads) for name in folders + files]
            return {path: os.path.islink(path) and os.readlink(path) for path in paths}

        before = find_payloads()
        links = {path: target for path, target in before.items() if target}
        assert links or kind in ('regular file', 'hard link to another build output', 'named pipe',
                                 'folder without access')
        if kind == 'folder without access' and os.getuid() != 0:
            with pytest.raises(OSError, match='cannot look for links') as error:
                start()
            run_repair(str(error.value))
            links = {path: os.readlink(path) for path in find_payloads() if os.path.islink(path)}
            before = find_payloads()
            assert links
        start()
        assert find_payloads() == {path: target for path, target in before.items() if not target}
        for path, target in links.items():
            assert '{} to {}.'.format(os.path.relpath(path, server), target) in caplog.text
        assert caplog.text.count('Removed the link') == len(links)
        assert (server / 'outside' / TARGET).read_text() == OUTSIDE_TEXT

    @pytest.mark.parametrize('code', [errno.EACCES, errno.EPERM, errno.EIO])
    def test_plugin_stays_disabled_if_the_search_for_links_fails(self, code, start):
        with patch('os.scandir', side_effect=OSError(code, 'no answer', 'some folder')):
            with pytest.raises(OSError, match='cannot look for links in some folder .no answer'):
                start()

    def test_repair_moves_a_file_without_replacing_another(self, start, payloads):
        payloads.with_name('build').rmdir()
        for name in ('build', 'build.old1'):
            payloads.with_name(name).write_text(name)
        run_repair(start()._find_folder_problem())
        assert payloads.with_name('build').is_dir()
        assert [payloads.with_name('build.old{}'.format(number)).read_text() for number in (1, 2)] == \
            ['build.old1', 'build']

    @NOT_FOR_ROOT
    def test_plugin_stays_disabled_while_a_link_cannot_be_removed(self, start, file_calls, payloads):
        (payloads / 'link').symlink_to('missing')
        of_other_user(payloads, file_calls)
        with pytest.raises(OSError, match='please remove the link plugins/builder/payloads/link to missing'):
            start()

    @NOT_FOR_ROOT
    def test_builds_are_refused_with_a_reason_while_a_folder_is_locked(self, start, fake_docker, payloads, caplog):
        folder = payloads.with_name('build')
        folder.chmod(0o500)
        svc = start()
        executor = run_build(svc, fake_docker, write_file())
        assert [record.getMessage().count('sudo chown') for record in caplog.records] == [1, 1]
        assert (executor.command, executor.payloads) == (None, list(REFERENCES)), 'Caldera skips such an ability'
        folder.chmod(0o755)
        run_build(svc, fake_docker, write_file(), executor=executor)
        assert is_build_output(payloads / TARGET)


class TestEveryPayloadIsComplete:
    """One rule for every way a build can end and everything that can lie in the payloads folder: an agent gets the
    whole result of a build that ended well, or nothing."""

    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_exit_code(self, language, build, payloads, caplog):
        for exit_code in range(1, 256):
            (payloads / TARGET).write_text('earlier build')
            executor = make_executor(language=language)
            caplog.clear()
            if exit_code > 128:  # a signal ended the build, so another try can work
                with pytest.raises(RuntimeError, match=str(exit_code)):
                    build(write_file('part'), exit_code=exit_code, executor=executor)
                assert not executor.additional_info.get('built') and not executor.command
                assert (payloads / TARGET).read_text() == 'earlier build'
            else:
                build(write_file('part'), exit_code=exit_code, executor=executor)
                assert not (payloads / TARGET).exists()
            assert 'exit code {}'.format(exit_code) in caplog.text
            build(write_file(), executor=make_executor(language=language))
            assert is_build_output(payloads / TARGET)

    @pytest.mark.parametrize('command', [None, './%s with a word' % TARGET])
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_there_is_a_command_only_for_a_program(self, language, command, build, payloads):
        """Without a command Caldera gives no step, and refuses one that somebody adds by hand. The command that the
        author of an ability wrote stays."""
        builds = {'with an error': (write_file('part'), 1), 'without output': (lambda build_dir: None, 0), 'good': (write_file(), 0)}
        for name in ('with an error', 'without output', 'good', 'with an error', 'good'):
            output, exit_code = builds[name]
            executor = make_executor(language=language, code=name)
            executor.command = command
            for _ in range(2):  # the second time there is nothing to build
                build(output, exit_code=exit_code, executor=executor)
                assert is_build_output(payloads / TARGET) == (name == 'good')
                assert bool(executor.command) == bool(command or name == 'good')
                assert not command or executor.command == command

    def test_build_with_an_error_is_tried_once(self, build, fake_docker):
        executor = make_executor()
        for _ in range(3):
            build(write_file('part'), exit_code=1, executor=executor)
        assert len(fake_docker.created) == 1

    @pytest.mark.parametrize('target, name', [(TARGET, TARGET), ('payload.donut', 'payload.donut.exe')])
    @pytest.mark.parametrize('kind', ['missing', *BUILD_OUTPUT])
    def test_every_ability_that_was_saved_as_built(self, kind, target, name, start, fake_docker, payloads):
        svc = start()
        if kind != 'missing':
            BUILD_OUTPUT[kind](payloads / name)
        executor = make_executor(target=target, built='True')
        for _ in range(3):
            run_build(svc, fake_docker, write_file(name=target), executor=executor)
        assert is_build_output(payloads / name) or is_folder(payloads / name)
        assert len(fake_docker.created) == (kind not in BUILD_OUTPUT or kind in NOT_REGULAR_FILES)

    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_step_of_a_second_server(self, language, start, process, file_calls, fake_docker, payloads, caplog):
        """While one server is building, another one starts in the same folder and ends at each of its steps."""
        svc = start()
        opened = set(file_calls.opened)

        def output(folder):
            (folder / TARGET).write_text('part')
            process.steps, process.interrupt_at, process.error = 0, step, Killed
            with ThreadPoolExecutor(1) as other_server, contextlib.suppress(Killed):
                other_server.submit(start, first_one_still_runs=True).result()
            file_calls.close_all(apart_from=opened)
            ended.append(process.interrupt_at is None or process.steps < step)
            process.interrupt_at = process.error = None
            assert [container.status for container in fake_docker.known] == ['running']
            (folder / TARGET).write_text(BUILT)

        ended, step = [], 0
        while not ended or not ended[-1]:
            step += 1
            (payloads / 'link').symlink_to('missing')
            executor = run_build(svc, fake_docker, output, language=language)
            assert is_build_output(payloads / TARGET) and executor.additional_info['built']
            with contextlib.suppress(FileNotFoundError):
                (payloads / 'link').unlink()
        assert step >= 5
        assert caplog.text.count('another server uses plugins/builder/build') >= 1
        caplog.clear()
        start()
        assert 'another server' not in caplog.text, 'the lock ends with the server'


class TestCommandFitsTheSystem:
    """One rule for every environment and every system an agent can run on: a command that the plugin writes starts the
    payload on that system. An agent runs the command in the folder that it put the payload in."""

    # What an agent calls its system. Only Windows has a backslash between a folder and a file.
    SYSTEMS = ('windows', 'linux', 'darwin', 'freebsd')
    # What an ability calls the shell of its command
    SHELLS = ('sh', 'psh', 'cmd')
    PROGRAM = '#!/bin/sh\necho started\n'

    @classmethod
    def starts_payload(cls, system, command, folder, name=TARGET):
        """Tell if a command starts the payload in a folder. For every system but Windows a real shell runs it."""
        if system == 'windows':
            return command == '.\\' + name and not set(name) & WINDOWS_SIGNS
        (folder / name).write_text(cls.PROGRAM)
        (folder / name).chmod(0o700)
        done = subprocess.run(['sh', '-c', command], cwd=folder, env=dict(PATH='/usr/bin:/bin'), capture_output=True,
                              text=True, timeout=30)
        return (done.returncode, done.stdout) == (0, 'started\n')

    @staticmethod
    def make_executor_for(system, command=None, shell='sh', **options):
        executor = make_executor(**options)
        executor.platform, executor.command, executor.name = system, command, shell
        return executor

    def test_subjects_are_found(self):
        words = {word for language, env in ENVIRONMENTS.items()
                 for word in language.split('_') + re.findall(r'GOOS=(\w+)', env['build_command'])}
        languages = {'csharp', 'cpp', 'c', 'go', 'x64', 'x86'}
        assert words - languages <= set(self.SYSTEMS), 'add the system of a new environment'
        assert len(ENVIRONMENTS) >= 7

    @pytest.mark.parametrize('system', SYSTEMS)
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_system(self, language, system, build, tmp_path_factory):
        for shell in self.SHELLS:
            executor = self.make_executor_for(system, shell=shell, language=language)
            build(write_file(self.PROGRAM), executor=executor)
            assert TARGET in executor.payloads
            assert self.starts_payload(system, executor.command, tmp_path_factory.mktemp('agent')), executor.command

    @pytest.mark.parametrize('command', ['.\\' + TARGET + ' --option', './' + TARGET + ' --option', 'echo ' + TARGET])
    @pytest.mark.parametrize('shell', SHELLS)
    @pytest.mark.parametrize('system', SYSTEMS)
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_command_of_the_ability_stays(self, language, system, shell, command, build, payloads):
        # An ability that was saved after an earlier build can have lost its program since, so it is built again
        for saved in ({'built': 'True'}, {}):
            executor = self.make_executor_for(system, command, shell, language=language, **saved)
            assert build(write_file(), executor=executor).command == command
            assert is_build_output(payloads / TARGET), 'there was no build'
            (payloads / TARGET).unlink()

    @pytest.mark.parametrize('has_payload', [True, False])
    @pytest.mark.parametrize('shell', SHELLS)
    @pytest.mark.parametrize('system', SYSTEMS)
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_command_that_was_saved_after_an_earlier_build(self, language, system, shell, has_payload, build, payloads,
                                                           tmp_path_factory):
        """Earlier versions wrote the command for Windows on every system, and saving the ability kept it."""
        if has_payload:
            (payloads / TARGET).write_text(self.PROGRAM)
        executor = self.make_executor_for(system, '.\\' + TARGET, shell, language=language, built='True')
        executor.payloads.append(TARGET)
        build(write_file(self.PROGRAM), executor=executor)
        assert executor.payloads.count(TARGET) == 1
        assert self.starts_payload(system, executor.command, tmp_path_factory.mktemp('agent')), executor.command


class TestNamesInTheBuildCommand:
    """One rule for every value of an ability that goes into a build command, every environment, every system and every
    shell: each program of the build and the shell of the agent get it unchanged and as one word, or the plugin refuses the
    build. A value of another kind than the build needs is refused too. A refusal changes nothing, the log names the value, and
    it is no error, because an operation does not go on after one."""

    PLAIN = 'plain'
    SIGNS = string.punctuation + string.whitespace + '\0\x1b\u00a0\u3000\u200b\u202e'
    # The last two join the letters beside them
    IN_NAMES = '._-+@\u00e9\u0416\u6d4b\u200c\u200d'
    # A value of every kind that the file of an ability can give a field, under the name that YAML has for the kind
    KINDS = {'null': '', 'bool': 'yes', 'int': '42', 'float': '4.2', 'str': 'text', 'timestamp': '2026-12-23',
             'binary': '!!binary dGV4dA==', 'seq': '[]', 'map': '{key: value}', 'set': '!!set {key}',
             'omap': '!!omap [key: value]', 'pairs': '!!pairs [key: value]'}
    MADE_BY_CALDERA = {'name': 'is a text', 'platform': 'is a text', 'additional_info': 'is a dictionary with texts'}
    # What stands before and after a name in a list. Without anything it is a list with one name, as most of them are.
    OTHERS = ((), REFERENCES)
    SYSTEMS, SHELLS = TestCommandFitsTheSystem.SYSTEMS, TestCommandFitsTheSystem.SHELLS
    # What stands in a build command for the references of one kind, with the names of two. A module can be compressed.
    KINDS_OF_REFERENCES = {'#{references}': (REFERENCES[0], 'reference-2.dll'), '#{modules}': (REFERENCES[-1], 'module-2.tar.gz')}
    # An ability can bring a command of its own
    COMMANDS_AND_SHELLS = tuple(itertools.product((None, './' + TARGET + ' --option'), SHELLS))

    @staticmethod
    @functools.lru_cache
    def find_signs():
        """The first sign of every category that Unicode has, with the category as the key."""
        signs = {}
        for number in range(sys.maxunicode + 1):
            signs.setdefault(unicodedata.category(chr(number)), chr(number))
        return signs

    @classmethod
    def find_signs_in_names(cls):
        """What has to be accepted in a name: letters, the marks that belong to them, numbers and a few other signs."""
        return {*cls.IN_NAMES, *(sign for category, sign in cls.find_signs().items() if category[0] in 'LMN')}

    @classmethod
    def find_names(cls):
        """Every sign at every place of a name, and names that are something else in a folder or in a build command."""
        signs = sorted({*cls.SIGNS, *cls.IN_NAMES, *cls.find_signs().values()})
        names = [name for sign in signs for name in ('x' + sign + 'y', sign + 'xy', 'xy' + sign, sign)]
        words = {word for env in ENVIRONMENTS.values() for word in re.findall(r'#{\w+}|\$\w+', env['build_command'])}
        return names + sorted(words) + [name for name in NOT_FILE_NAMES if 'server' not in name] + [' ' * 200, '...']

    @classmethod
    @functools.lru_cache
    def find_ends(cls):
        """Everything in the texts of the plugin and in its settings that can be the end of a file name: what begins with
        a dot, and each word of a text without blanks, because a program can look for an end without its dot."""
        texts = set(cls.find_texts(ENVIRONMENTS))
        for path in (PLUGIN_DIR / 'app').rglob('*.py'):
            texts |= {node.value for node in ast.walk(ast.parse(path.read_text(encoding='utf-8')))
                      if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        ends = {end for text in texts for pattern in (r'\.\w+', r'(?:\.\w+)+') for end in re.findall(pattern, text)}
        words = {word for text in texts if not re.search(r'\s', text) for word in re.findall(r'\w+', text)}
        return ['', *sorted(ends | {'.' + word for word in words})]

    @classmethod
    def find_texts(cls, data):
        """Every text in settings, however deep it lies in their lists and dictionaries."""
        if isinstance(data, (dict, list, tuple, set)):
            for item in data.items() if isinstance(data, dict) else data:
                yield from cls.find_texts(item)
        else:
            yield str(data)

    @classmethod
    def find_values(cls):
        """A value of every kind, by itself, in a list of its own and between two texts in a list, and the names of the
        references without a list."""
        values = [yaml.safe_load(text) for text in cls.KINDS.values()]
        in_lists = [[*others, value, *others] for others in ((), ['text']) for value in values]
        return values + in_lists + [*REFERENCES, dict.fromkeys(REFERENCES), set(REFERENCES)]

    @staticmethod
    def make_ability(field=None, value=None, language=LANGUAGE, system='linux', others=(), command=None, shell='sh'):
        """An ability and its executor with a value in one field, also if that is a dictionary, or a list: there it stands
        between the others. A field that they do not have goes where Caldera keeps it, into their `additional_info`."""
        ability = CalderaAbility(ability_id='123', additional_info=AdditionalInfo())
        executor = make_executor(language=language, references=())
        executor.platform, executor.command, executor.name = system, command, shell
        for item in (ability, executor):
            if field in vars(item):
                kind = type(vars(item)[field])
                setattr(item, field, [*others, value, *others] if kind is list else
                        kind({value: value}) if issubclass(kind, dict) else value)
            elif field:
                item.additional_info[field] = value
        return ability, executor

    @classmethod
    def find_fields(cls, svc, fake_docker, language, system='linux', of_agent=False):
        """The fields of an ability whose value gets into the build command, or into the command of the agent, with each
        end that a value needs to get there and with what else stands in its list."""
        def gets_there(field, end, others):
            ability, executor = cls.make_ability(field, cls.PLAIN + end, language, system, others)
            command = cls.find_command(svc, fake_docker, ability, executor)
            return bool(command) and cls.PLAIN in (executor.command if of_agent else command)

        ability, executor = cls.make_ability(language=language, system=system)
        cls.find_command(svc, fake_docker, ability, executor)
        # The language chooses the environment, so only the names of environments get further. The plugin writes the
        # command of the agent only if the ability has none.
        fields = {*vars(ability), *vars(executor), *ability.additional_info.missing, *executor.additional_info.missing}
        in_lists = {field for field, value in vars(executor).items() if isinstance(value, list)}
        found = []
        for field in sorted(fields - {'language', 'command'}):
            for others in cls.OTHERS if field in in_lists else [()]:
                every_name = gets_there(field, '', others)
                ends = [''] if every_name else [end for end in cls.find_ends() if gets_there(field, end, others)]
                # The plugin can look for an end without regard to capitals
                ends += [end.upper() for end in ends if end.upper() not in ends and gets_there(field, end.upper(), others)]
                found += [(field, end, others) for end in ends]
        return found

    @classmethod
    def find_fields_of_any_kind(cls, svc, fake_docker, language):
        """The fields that can have a value of any kind: those of an executor, and every key that the plugin asks the
        ability for, because Caldera keeps there what it does not know in the file of an ability."""
        ability, executor = cls.make_ability(language=language)
        cls.start_with([(ability, executor)], svc)
        cls.find_command(svc, fake_docker, ability, executor)
        return sorted((vars(executor).keys() - cls.MADE_BY_CALDERA.keys()) | ability.additional_info.missing)

    @classmethod
    def make_ability_with_a_value(cls, field, value, language, system, svc, fake_docker, is_saved, command=None, shell='sh'):
        """An ability and its executor with a value in one field. If they were saved after a build, they have what the
        plugin wrote into them, with texts in their `additional_info`."""
        ability, executor = cls.make_ability(language=language, system=system, command=command, shell=shell)
        if is_saved:
            assert cls.find_command(svc, fake_docker, ability, executor)
            for item in (ability, executor):
                item.additional_info = AdditionalInfo({key: str(info) for key, info in item.additional_info.items()})
        if field in vars(executor):
            setattr(executor, field, value)
        else:
            ability.additional_info[field] = value
        return ability, executor

    @staticmethod
    def start_with(abilities, svc):
        """Let the plugin register the languages of abilities, each with its executors, and get what it registered."""
        CalderaObject.HOOKS.clear()
        for ability, *executors in abilities:
            ability.executor_list = executors
        before = repr(abilities)
        svc.data_svc = types.SimpleNamespace(locate=AsyncMock(return_value=[ability for ability, *_ in abilities]))
        asyncio.run(svc.initialize_code_hook_functions())
        assert repr(abilities) == before, 'the start changes no ability'
        svc.data_svc.locate.assert_awaited_once_with('abilities')  # all of them, without a filter
        return dict(CalderaObject.HOOKS)

    @staticmethod
    def find_command(svc, fake_docker, ability, executor):
        """Build, with a file for each reference, and get the build command, or None if there was no build. The folder of
        the build has to have the file of every reference in that command."""
        files, not_there = [], []
        payloads = executor.payloads if isinstance(executor.payloads, list) else []
        noted = filter(None, str(executor.additional_info.get(svc.MODULES_NOTE) or '').split(','))
        references = [name for name in (*payloads, *noted) if name != executor.build_target]
        for name in references:
            with contextlib.suppress(OSError, ValueError, TypeError):
                path = Path('plugins', 'other', 'payloads', name)
                if not path.exists():
                    path.write_text('reference')
                    files.append(path)
        before = len(fake_docker.created)

        def output(folder):
            words = re.split(r'[\s,:"]', fake_docker.created[-1].options['command'])
            not_there.extend(name for name in references if name in words and not (folder / name).is_file())
            write_file(name=executor.build_target)(folder)

        fake_docker.output = output
        try:
            asyncio.run(svc.generate_ability_execution_method(ability, executor))
        finally:
            for path in files:
                path.unlink()
        assert not_there == []
        return ''.join(container.options['command'] for container in fake_docker.created[before:]) or None

    @staticmethod
    def make_container(command, folder):
        """Get a function that runs a build command like Docker does and tells how it called each program. For every
        word of the given command there is a program that notes this."""
        note = folder / 'note'
        note.write_text('#!/bin/sh\nprintf "%s\\\\0" "${0##*/}" "$@" >> "$NOTES"\n')
        note.chmod(0o700)
        for word in set(re.findall(r'\w+', command)):
            (folder / word).symlink_to(note)
        notes = folder / 'notes'
        variables = dict.fromkeys(re.findall(r'\$(\w+)', command), 'note')
        variables.update(PATH=str(folder), NOTES=str(notes))

        def run(command):
            notes.write_text('')
            subprocess.run(shlex.split(command), cwd=folder, env=variables, timeout=60, stdin=subprocess.DEVNULL,
                           capture_output=True)
            return notes.read_text(encoding='utf-8').split('\0')
        return run

    @staticmethod
    def run_like_agent(system, executor, folder):
        """Run the command of an executor in a folder with its payload, and get the words that the payload is called
        with. There is no Windows here: a command for it is one word, as it has no sign that Windows reads as more."""
        if system == 'windows':
            return [executor.command]
        payload = folder / executor.build_target
        payload.write_text('#!/bin/sh\nprintf "%s\\\\0" "$0" "$@"\n')
        payload.chmod(0o700)
        return subprocess.run(['sh', '-c', executor.command], cwd=folder, env=dict(PATH='/usr/bin:/bin'), timeout=30,
                              stdin=subprocess.DEVNULL, capture_output=True).stdout.decode().split('\0')

    def test_subjects_are_found(self, build_svc, fake_docker):
        fields = [(language, *field) for language in ENVIRONMENTS
                  for field in self.find_fields(build_svc, fake_docker, language)]
        assert len(fields) >= 13
        assert 'build_target' in {field for _, field, *_ in fields}
        assert {others for _, field, _, others in fields if field == 'payloads'} == set(self.OTHERS)
        assert len(self.find_names()) >= 250
        assert len(self.find_signs_in_names()) >= 20
        assert {tag.split(':')[-1] for tag in yaml.SafeLoader.yaml_constructors if tag} == set(self.KINDS)
        assert self.MADE_BY_CALDERA.keys() < vars(make_executor()).keys()
        assert {Path(name).suffix for name in REFERENCES} <= set(self.find_ends())
        assert len(self.find_ends()) >= 80

    @pytest.mark.parametrize('system', SYSTEMS)
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_name(self, language, system, build_svc, fake_docker, server, tmp_path_factory, caplog):
        for field, end, others in self.find_fields(build_svc, fake_docker, language, system):
            command = self.find_command(build_svc, fake_docker,
                                        *self.make_ability(field, self.PLAIN + end, language, system, others))
            run = self.make_container(command, tmp_path_factory.mktemp('container'))
            plain = run(command)
            assert self.PLAIN in ''.join(plain), 'the programs were not called'
            refused, accepted = [], []
            # The note about modules is a list: a comma stands between two names, and without a name there is no module
            names = [name + end for name in self.find_names() if field != build_svc.MODULES_NOTE or name and ',' not in name]
            for name, command_and_shell in zip(names, itertools.cycle(self.COMMANDS_AND_SHELLS)):
                ability, executor = self.make_ability(field, name, language, system, others, *command_and_shell)
                state = repr((ability, executor))
                before = snapshot(server / 'plugins' / 'builder')
                caplog.clear()
                command = self.find_command(build_svc, fake_docker, ability, executor)
                if command is None:
                    refused.append(name)
                    assert repr((ability, executor)) == state, name
                    assert snapshot(server / 'plugins' / 'builder') == before
                    message, = [record.getMessage() for record in caplog.records if record.levelname == 'ERROR']
                    assert '123' in message and repr(name)[:50] in message
                else:
                    accepted.append(name)
                    called = run(command)
                    assert called == [word.replace(self.PLAIN + end, name) for word in plain], name
                    assert [word[:1] == '-' for word in called] == [word[:1] == '-' for word in plain], 'no option'
            assert len(refused) >= 100
            assert {'x' + sign + 'y' + end for sign in self.find_signs_in_names()} <= set(accepted)

    @pytest.mark.parametrize('system', SYSTEMS)
    def test_every_name_in_the_command_of_the_agent(self, system, build_svc, fake_docker, tmp_path_factory):
        subjects = {}
        for language in ENVIRONMENTS:
            for field, end, others in self.find_fields(build_svc, fake_docker, language, system, of_agent=True):
                ability, executor = self.make_ability(field, self.PLAIN + end, language, system, others)
                self.find_command(build_svc, fake_docker, ability, executor)
                subjects[field, end, others, executor.command] = language, executor
        assert 'build_target' in {field for field, *_ in subjects}
        for (field, end, others, _), (language, executor) in subjects.items():
            plain = self.run_like_agent(system, executor, tmp_path_factory.mktemp('agent'))
            assert self.PLAIN in ''.join(plain), 'the payload was not started'
            started = []
            for name in [name + end for name in self.find_names()]:
                ability, executor = self.make_ability(field, name, language, system, others)
                if self.find_command(build_svc, fake_docker, ability, executor):
                    called = self.run_like_agent(system, executor, tmp_path_factory.mktemp('agent'))
                    assert called == [word.replace(self.PLAIN + end, name) for word in plain], executor.command
                    assert system != 'windows' or not set(name) & WINDOWS_SIGNS, executor.command
                    started.append(name)
            assert {'x' + sign + 'y' + end for sign in self.find_signs_in_names()} <= set(started)

    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_kind_of_value(self, language, build_svc, fake_docker, server, caplog):
        for field in self.find_fields_of_any_kind(build_svc, fake_docker, language):
            refused = {(system, is_saved): [] for system in self.SYSTEMS for is_saved in (False, True)}
            shells = itertools.cycle(self.SHELLS)
            for value, (system, is_saved) in itertools.product(self.find_values(), refused):
                if field == 'language' and isinstance(value, str):
                    continue  # is another environment, or none
                ability, executor = self.make_ability_with_a_value(field, value, language, system, build_svc, fake_docker,
                                                                   is_saved, shell=next(shells))
                state = repr((ability, executor))
                before = snapshot(server / 'plugins' / 'builder')
                caplog.clear()
                command = self.find_command(build_svc, fake_docker, ability, executor)
                errors = [record.getMessage() for record in caplog.records if record.levelname == 'ERROR']
                if not errors:
                    assert command or is_saved, 'a new one is built'
                    assert executor.command and executor.payloads[-1] == executor.build_target
                    continue
                # What the plugin added goes, so that no agent runs the program from before the change
                left = re.sub(r"command='[^']*'", 'command=None', state).replace(repr([TARGET]), '[]') if is_saved else state
                assert (repr((ability, executor)), command) == (left, None), value
                assert snapshot(server / 'plugins' / 'builder') == before
                if errors or not is_saved:
                    refused[system, is_saved].append(value)
                    message, = errors
                    assert '123' in message and field in message and repr(value) in message
            first, *others = refused.values()
            assert others == [first] * len(others), 'every system needs the same values, also after a build was saved'
            # The plugin leaves every command that the ability has alone
            assert len(first) >= (20 if field in vars(make_executor()) and field != 'command' else 0), field

    def test_every_kind_of_value_at_the_start(self, build_svc, fake_docker, caplog):
        """Every language is registered, whatever the ability or the executor before it has in any field. An ability can
        have no executor, one or several, for one system or for several, with a command of their own or without."""
        systems, commands_and_shells = itertools.cycle(self.SYSTEMS), itertools.cycle(self.COMMANDS_AND_SHELLS)
        fields = {field for language in ENVIRONMENTS for field in self.find_fields_of_any_kind(build_svc, fake_docker, language)}
        for field, value, is_saved in itertools.product(sorted(fields), self.find_values(), (False, True)):
            one_each = []
            for language, system, (command, shell) in zip(ENVIRONMENTS, systems, commands_and_shells):
                one_each += [self.make_ability_with_a_value(field, value, language, system, build_svc, fake_docker, is_saved,
                                                            command, shell),
                             self.make_ability(language=language, system=system, command=command, shell=shell)]
            _, without_language = self.make_ability(language=None)
            (with_none, _), _, (with_all, _), *_ = one_each
            all_in_one = [(with_none,), (with_all, without_language, *(executor for _, executor in one_each))]
            for abilities in (one_each, all_in_one):
                caplog.clear()
                languages = self.start_with(abilities, build_svc)
                assert all(isinstance(language, str) for language in languages), value
                assert {language: languages.get(language) for language in ENVIRONMENTS} == \
                    dict.fromkeys(ENVIRONMENTS, build_svc.generate_ability_execution_method), (field, value)
                errors = [record.getMessage() for record in caplog.records if record.levelname == 'ERROR']
                if field == 'language' and value is not None and not isinstance(value, str):
                    assert len(errors) == len(ENVIRONMENTS)
                    assert all('123' in message and field in message and repr(value) in message for message in errors)
                else:
                    assert errors == [], (field, value)

    @pytest.mark.parametrize('value', [['go_linux'], {'go_linux': None}, 42, [], None], ids=repr)
    def test_ability_is_built_after_one_with_another_kind_of_language(self, value, build_svc, fake_docker, payloads,
                                                                      caplog):
        abilities = [self.make_ability(language=value), self.make_ability()]
        languages = self.start_with(abilities, build_svc)
        assert list(languages) == [LANGUAGE]
        assert (value is None) == ('Its language has to be a text, not {!r}.'.format(value) not in caplog.text)
        ability, executor = abilities[1]
        fake_docker.output = write_file()
        asyncio.run(languages[LANGUAGE](ability, executor))
        assert is_build_output(payloads / TARGET) and executor.command == './' + TARGET

    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_executor_of_an_entry(self, language, build_svc, fake_docker):
        """Caldera makes several executors out of an entry such as `psh,cmd` or `darwin,linux`, and they have the same
        lists, with one name or with several. Each is built like the only executor of an entry, the others stay as they are,
        and the agents of every system get the same payloads."""
        single = [[self.PLAIN + end] for field, end, others in self.find_fields(build_svc, fake_docker, language)
                  if field == 'payloads' and not others]
        for names in [[self.PLAIN + end for end in self.find_ends()], *single]:
            ability, first = self.make_ability(language=language)
            first.payloads.extend(names)
            executors = []
            for system, shell in itertools.product(self.SYSTEMS, self.SHELLS):
                _, executor = self.make_ability(language=language, system=system, shell=shell)
                for field in [field for field, value in vars(first).items() if isinstance(value, list)]:
                    setattr(executor, field, getattr(first, field))
                executors.append(executor)
            for executor in executors:
                _, alone = self.make_ability(language=language, system=executor.platform, shell=executor.name)
                alone.payloads = list(names)
                command = self.find_command(build_svc, fake_docker, ability, alone)
                others = [other for other in executors if other is not executor]
                before = repr(others)
                assert self.find_command(build_svc, fake_docker, ability, executor) == command is not None
                assert (repr(executor), repr(others)) == (repr(alone), before)
                assert executor.payloads == executors[0].payloads

    def test_every_kind_of_reference_is_known(self):
        found = {word for env in ENVIRONMENTS.values() for word in re.findall(r'#{\w+}', env['build_command'])}
        assert found == {'#{code}', '#{build_target}', *self.KINDS_OF_REFERENCES}, 'add the kind of a new environment'

    @staticmethod
    def join_files(names, folder):
        (folder / TARGET).write_text('\n'.join(['program', *((folder / name).read_text() for name in names)]))

    @pytest.mark.parametrize('system', SYSTEMS)
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_shell_of_an_entry_is_built_with_its_references(self, language, system, build, fake_docker, payloads):
        """An entry can have no payload, one or several, also some that its build does not need. The program here is made of
        all its references. The agent gets it and every payload of the entry, but no Go module that the build has used."""
        kinds = self.KINDS_OF_REFERENCES
        used = [name for kind, names in kinds.items() if kind in ENVIRONMENTS[language]['build_command'] for name in names]
        several = [*(name for pair in zip(*kinds.values()) for name in pair), 'notes.txt']
        for name in several:
            Path('plugins', 'other', 'payloads', name).write_text('text of ' + name)

        for names in [[], *([name] for name in several), several]:
            references = [name for name in names if name in used]
            for_agent = [name for name in names if name not in used or name not in kinds['#{modules}']]
            output = functools.partial(self.join_files, references)
            for shell in self.SHELLS:
                executor = TestCommandFitsTheSystem.make_executor_for(system, shell=shell, language=language)
                executor.payloads = names  # Caldera gives every shell of an entry the same list
                build(output, executor=executor)
                command = fake_docker.created[-1].options['command']
                assert [name for name in names if name in command] == references
                assert '#{' not in command, 'a compiler takes what is left of the settings for the name of a file'
                assert executor.payloads == [*for_agent, TARGET]
                assert (payloads / TARGET).read_text() == '\n'.join(['program', *('text of ' + name for name in references)])

    @pytest.mark.parametrize('value', [*REFERENCES, [None], [42]], ids=repr)
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_payloads_that_are_not_a_list_of_names_are_refused(self, language, value, build, fake_docker, caplog):
        executor = make_executor(language=language)
        executor.payloads = value
        build(write_file(), executor=executor)
        assert (executor.command, executor.payloads, fake_docker.created) == (None, value, [])
        assert 'Its payloads have to be a list of texts, not {!r}.'.format(value) in caplog.text

    @pytest.mark.parametrize('name', [
        pytest.param('pru\u0308f', id='accent of its own'),
        pytest.param('\u0939\u093f\u0928\u094d\u0926\u0940', id='Hindi'),
        pytest.param('\u0e17\u0e35\u0e48', id='Thai'),
        pytest.param('\u05e9\u05b8\u05dc\u05d5\u05b9\u05dd', id='Hebrew'),
        pytest.param('\u0646\u0627\u0645\u0647\u200c\u0647\u0627', id='Persian'),
    ])
    def test_letters_of_more_than_one_sign_are_accepted(self, name, build, payloads):
        executor = build(write_file(name=name + '.bin'), target=name + '.bin')
        assert executor.command == './' + name + '.bin' and is_build_output(payloads / (name + '.bin'))

    def test_name_that_begins_with_an_accent_is_refused(self, build, fake_docker):
        assert build(write_file(), target='\u0308' + TARGET).command is None and fake_docker.created == []

    @pytest.mark.parametrize('name', [ERROR_LOG, ERROR_LOG.upper()])
    @pytest.mark.parametrize('system', SYSTEMS)
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_name_of_the_error_log_is_refused(self, language, system, name, build, fake_docker, caplog):
        executor = TestCommandFitsTheSystem.make_executor_for(system, target=name, language=language)
        build(write_file(name=name), executor=executor)
        assert fake_docker.created == [] and executor.command is None
        assert 'is the name of the log' in caplog.text

    def test_every_reference_without_a_file_is_refused(self, build_svc, fake_docker, server, caplog):
        references = [(language, system, 'missing' + end, others)
                      for language, system in itertools.product(ENVIRONMENTS, self.SYSTEMS)
                      for field, end, others in self.find_fields(build_svc, fake_docker, language, system)
                      if field == 'payloads']
        assert len(references) >= 24
        builds = len(fake_docker.created)
        for language, system, name, others in references:
            for command, shell in itertools.product((None, '.\\' + TARGET, './' + TARGET), self.SHELLS):
                caplog.clear()
                ability, executor = self.make_ability('payloads', name, language, system, others, command, shell)
                state = repr((ability, executor))
                asyncio.run(build_svc.generate_ability_execution_method(ability, executor))
                assert repr((ability, executor)) == state
                assert '{!r} is not a regular file'.format(name) in caplog.text
        assert len(fake_docker.created) == builds

    @pytest.mark.parametrize('command', [None, './my payload --option'])
    def test_refused_ability_works_after_a_correction(self, command, build, payloads):
        executor = make_executor(target='my payload')
        executor.command = command
        build(write_file(), executor=executor)
        assert (executor.command, executor.payloads) == (command, list(REFERENCES))
        executor.build_target = TARGET
        build(write_file(), executor=executor)
        assert is_build_output(payloads / TARGET) and TARGET in executor.payloads


class TestNamesOnThisComputer:
    """The names that the examples and abilities in the plugins on this computer give their builds are accepted."""

    @staticmethod
    def find_builds(folder):
        """Everything with a build target in the abilities and the documents of a plugin, with its references."""
        def find_all(data, key):
            if isinstance(data, dict):
                yield from [data] if data.get(key) else []
            for value in data.values() if isinstance(data, dict) else data if isinstance(data, list) else ():
                yield from find_all(value, key)

        for root, folders, files in os.walk(folder):
            folders[:] = [name for name in folders if name not in ('.git', 'node_modules', 'tests')]
            for path in [Path(root, name) for name in files if name.endswith(('.md', '.yml'))]:
                text = path.read_text(encoding='utf-8', errors='replace')
                if 'build_target' in text and '#{build_target}' not in text:
                    texts = re.findall(r'```ya?ml\n(.*?)```', text, re.DOTALL) if path.suffix == '.md' else [text]
                    for data in [list(yaml.safe_load_all(text)) for text in texts if 'build_target' in text]:
                        payloads = [name for entry in find_all(data, 'payloads') for name in entry['payloads']]
                        for entry in find_all(data, 'build_target'):
                            yield path, entry['build_target'], entry['language'], payloads

    @staticmethod
    def check(builds, build, fake_docker):
        for path, target, language, payloads in builds:
            for name in payloads:
                Path('plugins', 'other', 'payloads', name).write_text('reference')
            before = len(fake_docker.created)
            executor = build(write_file(name=target), target=target, language=language, references=payloads)
            assert len(fake_docker.created) == before + 1 and target in executor.payloads, path

    def test_examples_of_this_plugin(self, build, fake_docker):
        builds = list(self.find_builds(PLUGIN_DIR))
        assert len(builds) >= 1
        self.check(builds, build, fake_docker)

    def test_abilities_of_the_other_plugins(self, build, fake_docker):
        others = [path.parent for path in PLUGIN_DIR.parent.glob('*/hook.py') if path.parent != PLUGIN_DIR]
        if not {'stockpile', 'fieldmanual'} <= {path.name for path in others}:
            pytest.skip('the other plugins are not beside this one')
        builds = [found for path in others for found in self.find_builds(path)]
        assert len(builds) >= 6
        self.check(builds, build, fake_docker)


class TestBuildStaysInItsFolders:
    """One rule for every environment, every kind of output, every way to end, every name an ability can give and every
    file operation of the plugin: a build works in the build folder and the payloads folder, only its own output and
    regular files are used, and nothing stays in the build folder."""

    @staticmethod
    def build_every_name(kind, language, build, build_svc, payloads):
        """Run a build that leaves `kind` under every name the service uses, with `kind` in the payloads folder too."""
        names = {TARGET, build_svc.error_file}
        subprocess.run(['chmod', '-R', 'u+rwx', str(payloads)], check=True)

        def output(build_dir):
            for path in list(build_dir.iterdir()):
                names.add(path.name)
                path.unlink()
            for name in names:
                BUILD_OUTPUT[kind](build_dir / name)

        for path in payloads.iterdir():
            subprocess.run(['rm', '-r', str(path)], check=True)
        BUILD_OUTPUT[kind](payloads / TARGET)
        others = snapshot(payloads)
        if not is_folder(payloads / TARGET):
            del others[payloads / TARGET]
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
        after = snapshot(payloads)
        if kind not in NOT_REGULAR_FILES:
            assert is_build_output(after.pop(payloads / TARGET) and payloads / TARGET)
        assert after == others, 'a build changes nothing in the payloads folder apart from its own payload'

        build(write_file(), language=language)
        after = snapshot(payloads)
        if payloads / TARGET not in others:
            assert is_build_output(after.pop(payloads / TARGET) and payloads / TARGET)
        assert after == others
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

    def test_folders_of_earlier_builds_are_gone_after_a_start(self, start, payloads):
        build_dir = payloads.with_name('build')
        prefix = start().build_prefix
        for number, kind in enumerate(BUILD_OUTPUT.values()):
            kind(build_dir / (prefix + str(number)))
            for language in ENVIRONMENTS:
                (build_dir / language).mkdir(exist_ok=True)
                kind(build_dir / language / 'left-behind-{}'.format(number))
        ordinary = build_dir / 'ordinary'
        ordinary.touch()
        start()
        assert {path for path in build_dir.rglob('*') if not path.name.startswith('other-')} == {ordinary}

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
            folder.mkdir(exist_ok=True)
            for name in REFERENCES:
                BUILD_OUTPUT[kind](folder / name)

        caplog.set_level(logging.DEBUG)
        before = snapshot(server, 'build', 'payloads')
        if place == 'payloads':
            leave_behind(payloads)
        for language in ENVIRONMENTS:
            if place == 'build':
                leave_behind(payloads.with_name('build') / 'other build for {}'.format(language))
            build_svc.file_svc.find_file_path.reset_mock()
            executor = build(copy_reference, language=language)
            found = [asyncio.run(find_file_path(*call.args, **call.kwargs))[1]
                     for call in build_svc.file_svc.find_file_path.await_args_list]
            if all(stat.S_ISREG(os.lstat(path).st_mode) for path in found):
                assert (payloads / TARGET).read_text() in ('reference', BUILT)
                (payloads / TARGET).unlink()
            else:
                assert (executor.command, executor.payloads) == (None, list(REFERENCES)), 'Caldera skips it'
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
    def test_every_file_operation(self, build, build_svc, file_calls, payloads, start):
        for language in ENVIRONMENTS:
            self.build_every_name('regular file', language, build, build_svc, payloads)
        for kind in BUILD_OUTPUT:
            self.build_every_name(kind, LANGUAGE, build, build_svc, payloads)
        with patch.object(type(build_svc)._stage_payload.__globals__['shutil'], 'move', side_effect=OSError('full')):
            with pytest.raises(OSError, match='full'):
                build(write_file())
        build(lambda build_dir: build_dir.chmod(0))
        (payloads / 'link').symlink_to(TARGET)
        (payloads.with_name('build') / (build_svc.build_prefix + 'file')).touch()
        start(first_one_still_runs=True)
        (payloads / 'link').symlink_to(TARGET)
        start()
        operations, _ = find_file_operations()
        not_reached = [(called, path, first) for (path, first, last), called in operations.items()
                       if not any(path == file and first <= line <= last for file, line in file_calls.lines)]
        assert not_reached == [], 'these file operations are not covered by the builds of this test'
        assert file_calls.outside == []


class TestInterruptedRuns:
    """One rule for every step of a run, every way to be interrupted there and every environment: whatever an
    interrupted run left behind, containers included, does not change a later build."""

    @pytest.mark.parametrize('error', [Killed, KeyboardInterrupt, OSError])
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_step(self, language, error, start, process, fake_docker, payloads, server):
        def output(folder):
            (folder / TARGET).write_text('interrupted')
            for name in REFERENCES:
                (folder / name).write_text('interrupted')
            process.step()

        def list_everything(folder):
            files = sorted((path.name, path.read_text()) for path in folder.iterdir())
            (folder / TARGET).write_text(str(files))

        def interrupted_run(step=None):
            with process.interrupted(step, error):
                svc = start()
                run_build(svc, fake_docker, output, language=language, code='interrupted')
            return svc if error is OSError and process.steps > steps_of_start else None

        def later_builds(svc=None):
            """What two later builds give, after a new start or in the same server, and what they leave."""
            svc = svc or start()
            outputs = []
            for _ in range(2):
                executor = run_build(svc, fake_docker, list_everything, language=language)
                outputs.append(((payloads / TARGET).read_text(), executor.command, executor.payloads))
                (payloads / TARGET).unlink()
            return outputs, snapshot(server, 'build')

        with process.interrupted():
            start()
        steps_of_start = process.steps
        expected = later_builds()
        interrupted_run()
        steps = process.steps
        assert steps - steps_of_start >= 10
        lived_on = 0
        for step in range(1, steps + 1):
            for can_be_removed in (True, False):
                same_server = interrupted_run(step)
                left = [container for container in fake_docker.known if container.status == 'running']
                lived_on += len(left)
                for container in left:
                    container.can_be_removed = can_be_removed
                process.others = lambda: [container.write_on() for container in left]
                if same_server:
                    assert later_builds(same_server) == expected
                assert later_builds() == expected
                process.others = lambda: None
                assert fake_docker.known == fake_docker.volumes == ([] if can_be_removed else left)
                if can_be_removed:
                    assert [path for path in payloads.with_name('build').rglob('*') if not path.is_dir()] == []
                fake_docker.known.clear()
                fake_docker.volumes.clear()
        assert lived_on > 0 or error is not Killed

    def test_every_container_option(self, build, fake_docker, payloads):
        """An option can connect a container with something outside of it, so every option needs a reason."""
        for language in ENVIRONMENTS:
            build(write_file(), language=language)
            build(write_file(), language=language)
        assert len(fake_docker.created) == 2 * len(ENVIRONMENTS)
        folders = [container.options['volumes'] for container in fake_docker.created]
        assert all(len(volumes) == 1 for volumes in folders), 'a container can only write into the folder of its build'
        folders = [Path(folder) for volumes in folders for folder in volumes]
        assert len(set(folders)) == len(folders), 'no folder is used twice'
        assert {folder.parent for folder in folders} == {payloads.with_name('build')}
        assert {option for container in fake_docker.created for option in container.options} == \
            {'volumes', *HARMLESS_OPTIONS}, 'add the reason why a new option is harmless, remove what is not used'


def not_writable(mode):
    def _not_writable(path, file_calls):
        path.mkdir(exist_ok=True)
        path.chmod(mode)
    return _not_writable


def of_other_user(path, file_calls):
    not_writable(0o555)(path, file_calls)
    file_calls.of_other_user.add(os.path.realpath(path))


def replaced_by(kind):
    def _replaced_by(path, file_calls):
        shutil.rmtree(path, ignore_errors=True)
        BUILD_OUTPUT[kind](path)
    return _replaced_by


FOLDER_STATES = {
    'as it was': lambda path, file_calls: None,
    'missing': lambda path, file_calls: shutil.rmtree(path, ignore_errors=True),
    'of another user': of_other_user,
    **{'mode {:o}'.format(mode): not_writable(mode) for mode in (0o500, 0o600, 0o300, 0)},
    **{kind: replaced_by(kind) for kind in BUILD_OUTPUT},
}


class TestFolderStates:
    """One rule for every folder of the plugin that the service uses and every state it can be in: the server starts,
    a build either works or is refused with a reason, and it works after the repair that the reason describes."""

    @staticmethod
    def find_folders(svc):
        """The folders that the service has, and the folders that a build and older versions make in them."""
        folders = {value for name, value in vars(svc).items() if name.endswith('_directory')}
        assert len(folders) >= 2
        return folders | {os.path.join(folder, name) for folder in folders for name in ('old', LANGUAGE)}

    @pytest.mark.parametrize('state', FOLDER_STATES)
    def test_every_folder(self, state, start, build_svc, file_calls, fake_docker, payloads, server, caplog):
        (server / 'outside' / 'notes').write_text('notes')
        for folder in sorted(self.find_folders(build_svc)):
            path = server / folder
            keep = server / 'keep'
            shutil.copytree(server / 'plugins', keep)
            FOLDER_STATES[state](path, file_calls)
            in_payloads = payloads in (path, *path.parents)
            can_be_searched = not is_folder(path) or os.access(path, os.R_OK | os.X_OK)
            caplog.clear()
            try:
                svc = start()
            except OSError as e:
                assert in_payloads and not can_be_searched, 'only this keeps the plugin disabled'
                file_calls.of_other_user.clear()
                assert folder in str(e)
                run_repair(str(e))
                caplog.clear()
                svc = start()
            else:
                assert not in_payloads or can_be_searched, 'a link could be in there'
            executor = run_build(svc, fake_docker, write_file())
            refusals = [record.getMessage() for record in caplog.records if 'sudo chown' in record.getMessage()]
            assert len(refusals) == (0 if executor.command else 2), 'one per start and build'
            if state in ('as it was', 'missing', 'link to a folder') or folder not in vars(build_svc).values():
                assert executor.command, 'nothing is wrong with this one, or nothing needs it'
            if refusals:
                file_calls.of_other_user.clear()
                assert all(folder in refusal for refusal in refusals)
                run_repair(refusals[1])
                run_build(svc, fake_docker, write_file(), executor=executor)
                caplog.clear()
                start(first_one_still_runs=True)
                assert 'another server' in caplog.text, 'the repaired folder is locked too'
            assert executor.command and is_build_output(payloads / TARGET)
            file_calls.of_other_user.clear()
            subprocess.run(['chmod', '-R', 'u+rwx', str(server / 'plugins')], check=True)
            subprocess.run(['rm', '-r', str(server / 'plugins')], check=True)
            keep.rename(server / 'plugins')
        assert (server / 'outside' / 'notes').read_text() == 'notes'
