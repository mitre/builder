"""Tests for what an agent gets from an ability that was used, saved or changed before, also after a new start.

Docker and Caldera are replaced by small stand-ins, so the tests need neither a Docker daemon nor a Caldera checkout.
"""
import ast
import asyncio
import copy
import functools
import itertools
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
import yaml

PLUGIN_DIR = Path(__file__).resolve().parent.parent
SETTINGS = Path('plugins', 'builder', 'conf', 'environments.yml')
PROGRAMS = Path('plugins', 'builder', 'payloads')
FILES = Path('data', 'payloads')
PROGRAM = 'program.bin'
MODULE = 'module.tar'
MODULES = [MODULE, 'second.tar']
# Two payloads for every use, references of C# and modules of Go, and one that no build needs
PAYLOADS = ('reference.dll', 'second.dll', *MODULES, 'notes.txt')
OTHER = 'other-'
CODE = 'first line\n second line'
BROKEN_CODE = 'code that gives no program'
OWN_COMMAND = './{} --option'.format(PROGRAM)
LANGUAGE = 'go_linux'
NO_ENVIRONMENT = 'pascal'
SYSTEMS = ('linux', 'windows')
ABILITY_ID = '123'
# What Caldera 5.3.0 has in the file of an ability that was built
NOTE_OF_AN_EARLIER_VERSION = {'built': 'True', 'build_error': 'False'}

with open(PLUGIN_DIR / 'conf' / 'environments.yml', encoding='utf-8') as fh:
    ENVIRONMENTS = yaml.safe_load(fh)['enabled']


def find_ends():
    """Every end of a file name that the plugin knows, because some of them have a meaning for it."""
    texts = [node.value for path in (PLUGIN_DIR / 'app').rglob('*.py')
             for node in ast.walk(ast.parse(path.read_text(encoding='utf-8')))
             if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    return sorted({end for text in texts if not re.search(r'\s', text) for end in re.findall(r'\.[a-z]+', text)})


class Executor:
    """An executor of Caldera. All of them share the hooks."""

    HOOKS = {}

    def __init__(self, language=LANGUAGE, payloads=PAYLOADS, command=None, code=CODE, build_target=PROGRAM, name='sh',
                 platform='linux', **additional_info):
        self.name, self.platform, self.language, self.code = name, platform, language, code
        self.command, self.build_target, self.payloads = command, build_target, payloads
        self.additional_info = additional_info


class Ability:

    def __init__(self, executors, ability_id=ABILITY_ID):
        self.kept, self.ability_id = list(executors), ability_id

    @property
    def executors(self):
        yield from self.kept

    def save(self):
        """What Caldera reads from the file of the ability. In the file everything in `additional_info` is a text."""
        saved = copy.deepcopy(self)
        for executor in saved.executors:
            executor.additional_info = {key: str(value) for key, value in executor.additional_info.items()}
        return saved


def is_go(language):
    return language.startswith('go_')


def make_ability(shells=('sh',), payloads=PAYLOADS, language=LANGUAGE, **values):
    """An ability as its author writes it. The shells of one entry have the same list of payloads. Only Go has modules."""
    payloads = [name for name in payloads if name not in MODULES or is_go(language)]
    return Ability(Executor(name=shell, payloads=payloads, language=language, **values) for shell in shells)


class Docker:
    """Builds a program that tells what its container got. As with most compilers, no two programs are the same."""

    def __init__(self):
        self.builds, self.exit_code, self.target = [], 0, PROGRAM
        self.images = types.SimpleNamespace(list=lambda name: [types.SimpleNamespace(short_id=name)])
        self.containers = types.SimpleNamespace(create=self.create, list=lambda **_: [])

    def create(self, image, command, working_dir, volumes, **_):
        (folder, volume), = volumes.items()

        def wait(timeout):
            files = {path.name: path.read_bytes().decode() for path in sorted(Path(folder).iterdir())}
            self.builds.append(dict(image=image, command=command, files=files, folders=[working_dir, volume['bind']]))
            Path(folder, self.target).write_text(json.dumps(self.builds[-1]) + '\n' + uuid4().hex)
            return dict(StatusCode=1 if BROKEN_CODE in files.values() else self.exit_code)
        return types.SimpleNamespace(start=lambda: None, wait=wait, remove=lambda **_: None, short_id='1')


class CalderaService:
    """What the plugin uses of Caldera's base service."""

    Access = MagicMock()
    config = {}

    def add_service(self, name, service):
        SERVICES[name] = service
        return logging.getLogger(name)

    @classmethod
    def get_config(cls, prop, name):
        return cls.config[name][prop]

    @classmethod
    def apply_config(cls, name, config):
        cls.config[name] = config

    @staticmethod
    def strip_yml(path):
        return [yaml.safe_load(Path(path).read_text(encoding='utf-8'))]

    @staticmethod
    def is_uuid4(name):
        return False

    @staticmethod
    def generate_name():
        return uuid4().hex


SERVICES = {}
SERVERS = []


@functools.cache
def compile_file(path):
    return compile((PLUGIN_DIR / path).read_text(encoding='utf-8'), path, 'exec')


def load(path, stubs):
    """Load a file of the plugin anew, as every start of the server does."""
    module = types.ModuleType(Path(path).stem)
    with patch.dict(sys.modules, stubs):
        exec(compile_file(path), vars(module))
    return module


async def find_file_path(name, location):
    # The plugin writes the program `a.donut` into the file `a.donut.exe`
    names = [name] + [name + '.exe'] * name.endswith('.donut')
    return None, next((str(folder / name) for folder in (PROGRAMS, FILES) for name in names if (folder / name).exists()), None)


class Server:
    """Caldera with the plugin and one or several abilities, in the current folder."""

    def __init__(self, *abilities):
        SERVERS.append(self)
        self.docker = Docker()
        self.written, self.saved = abilities, self.save_all(abilities)
        self.lock = None
        self.start()

    @staticmethod
    def save_all(abilities):
        return [ability.save() for ability in abilities]

    @staticmethod
    def list_executors(abilities):
        return [executor for ability in abilities for executor in ability.executors]

    @property
    def executors(self):
        return self.list_executors(self.abilities)

    @property
    def owners(self):
        """The id of the ability of every executor."""
        return [ability.ability_id for ability in self.abilities for _ in ability.executors]

    async def locate(self, kind):
        return list(self.abilities)

    def start(self):
        """Start with the files of the abilities. Everything that only the memory had is gone."""
        self.stop()
        self.abilities = self.save_all(self.saved)
        Executor.HOOKS = {}
        stubs = {name: types.ModuleType(name) for name in (
            'docker', 'app', 'app.utility', 'app.utility.base_service', 'app.utility.base_world', 'app.objects',
            'app.objects.secondclass', 'app.objects.secondclass.c_executor', 'plugins', 'plugins.builder',
            'plugins.builder.app', 'plugins.builder.app.builder_gui')}
        stubs['docker'].from_env = lambda: self.docker
        stubs['app.utility.base_service'].BaseService = CalderaService
        stubs['app.utility.base_world'].BaseWorld = CalderaService
        stubs['app.objects.secondclass.c_executor'].Executor = Executor
        stubs['plugins.builder.app.builder_gui'].BuilderGUI = MagicMock()
        stubs['plugins.builder.app.build_svc'] = load('app/build_svc.py', stubs)
        hook = load('hook.py', stubs)
        SERVICES.update(app_svc=MagicMock(), data_svc=types.SimpleNamespace(locate=self.locate),
                        file_svc=types.SimpleNamespace(find_file_path=find_file_path))
        asyncio.run(hook.enable(SERVICES))
        asyncio.run(hook.expansion(SERVICES))
        self.lock = SERVICES['build_svc'].build_lock

    def stop(self):
        """The lock of the build folder ends with the server."""
        if self.lock is not None:
            os.close(self.lock)
            self.lock = None

    def save(self, change=lambda executor: None, numbers=None):
        """Do what the page of an ability does: get the ability, change it and send all of it back. Only the executors with
        these numbers are changed, or all of them."""
        self.abilities = self.save_all(self.abilities)
        for executors in (self.executors, self.list_executors(self.written)):
            for number, executor in enumerate(executors):
                if numbers is None or number in numbers:
                    change(executor)
        self.saved = self.save_all(self.abilities)

    def use(self):
        """Get what every executor gives its agent, as Caldera's planner finds it out: a command and the content of the
        payloads, or None without a command. And the number of builds."""
        before, given = len(self.docker.builds), []
        for ability in self.abilities:
            for executor in ability.executors:
                self.docker.target = str(executor.build_target)
                if executor.language and executor.language in executor.HOOKS:
                    asyncio.run(executor.HOOKS[executor.language](ability, executor))
                given.append(executor.command and (executor.command, {
                    name: self.read_first_line(asyncio.run(find_file_path(name, 'payloads'))[1])
                    for name in executor.payloads}))
        return given, len(self.docker.builds) - before

    @staticmethod
    def read_first_line(path):
        return path and Path(path).read_text().splitlines()[0]


def start_with(saved):
    """Start a server with one ability for each of the saved executors."""
    return Server(*(Ability([Executor(**{**values, **values.pop('additional_info')})]) for values in saved))


def make_folder(path, settings=ENVIRONMENTS):
    for name in (PROGRAMS, PROGRAMS.with_name('build'), SETTINGS.parent, FILES):
        (path / name).mkdir(parents=True)
    (path / SETTINGS).write_text(yaml.safe_dump(dict(enabled=settings)))
    for name in PAYLOADS:
        (path / FILES / name).write_text('content of ' + name)
        (path / FILES / (OTHER + name)).write_text('content of another ' + name)


@pytest.fixture
def folder(tmp_path, monkeypatch):
    make_folder(tmp_path / 'server')
    monkeypatch.chdir(tmp_path / 'server')
    yield tmp_path
    while SERVERS:
        SERVERS.pop().stop()
    Executor.HOOKS = {}
    monkeypatch.undo()
    shutil.rmtree(tmp_path)  # one test can have hundreds of servers, and pytest keeps the folders of its last runs


@pytest.fixture
def start(folder):
    return lambda **values: Server(make_ability(**values))


@pytest.fixture
def use_new_one(folder):
    """Get what a new ability with the same values gives on a new server with the same files and settings."""
    def _use(server):
        files = {path: path.read_text() for path in (SETTINGS, *FILES.iterdir())}
        key = repr(([vars(executor) for executor in server.list_executors(server.written)], sorted(files.items())))
        if key not in given:
            path = folder / uuid4().hex
            make_folder(path)
            here, hooks = os.getcwd(), Executor.HOOKS
            os.chdir(path)
            try:
                for file, text in files.items():
                    file.write_text(text)
                given[key] = Server(*server.save_all(server.written)).use()[0]
            finally:
                os.chdir(here)
                Executor.HOOKS = hooks
        return given[key]
    given = {}
    return _use


def set_field(field, value):
    return lambda server: server.save(lambda executor: setattr(executor, field, value))


def set_language(language):
    def change(executor):
        executor.language = language
        executor.payloads = [name for name in executor.payloads if name not in MODULES] + MODULES * is_go(language)

    def change_and_start(server):
        server.save(change)
        if language not in Executor.HOOKS:
            server.start()  # Caldera does not ask the plugin about a language that it hears of for the first time
    return change_and_start


def add_payload(*names):
    def change(executor):
        kept = [payload for payload in executor.payloads if payload not in names]
        if names[0].endswith('.tar') and is_go(executor.language):
            # The list of a built ability does not show its modules. Modules that are added there take their place.
            kept = [payload for payload in kept if not payload.endswith('.tar')]
        executor.payloads = [*kept, *names]
    return lambda server: server.save(change)


def remove_payload(name):
    def change(executor):
        executor.payloads = [payload for payload in executor.payloads if payload != name]
    return lambda server: server.save(change)


def order_payloads(step):
    """Name all payloads in the order of `PAYLOADS`, or from the last to the first."""
    def change(executor):
        names = [name for name in PAYLOADS if name in executor.payloads or name in MODULES and is_go(executor.language)]
        executor.payloads = names[::step]
    return lambda server: server.save(change)


def write_file(name, text):
    return lambda server: (FILES / name).write_text(text)


def write_setting(language, key, value):
    def change(server):
        settings = yaml.safe_load(SETTINGS.read_text())
        settings['enabled'][language][key] = value
        SETTINGS.write_text(yaml.safe_dump(settings))
        server.start()  # the plugin reads its settings at the start
    return change


def find_changes(language):
    """Everything that can be changed about an ability, by name: every field that its executor has, every payload,
    every file and every setting of its environment. With each change there is one that takes it back."""
    executor = Executor(language=language)
    values = {'language': [*ENVIRONMENTS, NO_ENVIRONMENT], 'platform': SYSTEMS, 'command': [OWN_COMMAND],
              'build_target': [OTHER + PROGRAM, 'program.dll', 'program.tar', 'no plain name', None],
              'code': [CODE + ' and more', CODE.upper(), CODE.replace(' ', '  '), CODE + '\n', None]}
    changes = {'order of payloads': (order_payloads(-1), order_payloads(1))}
    for field, value in vars(executor).items():
        if field == 'payloads':
            for name in PAYLOADS:
                if name in MODULES and is_go(language):
                    others = [OTHER + module if module == name else module for module in MODULES]
                    changes['add ' + name] = add_payload(*others), add_payload(*MODULES)
                else:
                    changes['add ' + name] = add_payload(OTHER + name), remove_payload(OTHER + name)
                text = 'content of ' + name
                changes['length of ' + name] = write_file(name, 'other content'), write_file(name, text)
                changes['content of ' + name] = write_file(name, text.swapcase()), write_file(name, text)
            changes['add missing payload'] = add_payload('missing.dll'), remove_payload('missing.dll')
            changes['remove payload'] = remove_payload('notes.txt'), add_payload('notes.txt')
        elif field != 'additional_info':  # that is where the plugin keeps its notes
            for other in values.get(field, [OTHER + str(value)]):
                if other != value:
                    changes['{} {}'.format(field, other)] = \
                        (set_language(other), set_language(value)) if field == 'language' else \
                        (set_field(field, other), set_field(field, value))
    for key, value in ENVIRONMENTS[language].items():
        changes['setting ' + key] = write_setting(language, key, OTHER + value), write_setting(language, key, value)
    return changes


def get_program(given):
    """The content of the program that a command starts, or None if there is no program or no command."""
    command, files = given or (None, {})
    return command and files[command[2:].split()[0]]


def find_orders(steps, length):
    """Every order of up to so many steps."""
    return [order for number in range(length + 1) for order in itertools.product(steps, repeat=number)]


class TestAgentGetsWhatTheAbilitySays:
    """One rule for every environment, everything that can be changed about an ability and every order of uses, saves,
    changes and starts: an agent gets what a new ability with the same values gives it, and only a change leads to
    another build."""

    # What can go wrong only after several steps
    LONG_ORDERS = [('change', 'use', 'start', 'back'), ('change', 'use', 'back', 'start')]
    STEPS = ('use', 'start', 'change', 'back')

    @staticmethod
    def follow(server, order, change, back):
        steps = dict(use=server.use, start=server.start, save=server.save,
                     change=lambda: change(server), back=lambda: back(server))
        for step in order:
            steps[step]()

    def test_subjects_are_found(self):
        assert len(ENVIRONMENTS) >= 7
        assert {'language', 'code', 'build_target', 'payloads', 'command', 'name', 'platform'} | {'additional_info'} == \
            set(vars(Executor()))
        assert all(len(find_changes(language)) >= 40 for language in ENVIRONMENTS)

    @pytest.mark.parametrize('language, change', [
        (language, change) for language in ENVIRONMENTS for change in find_changes(language)])
    def test_every_change(self, language, change, folder, use_new_one):
        short_orders = [('change',), ('change', 'start')]
        orders = find_orders(self.STEPS, 2) if language in (LANGUAGE, 'csharp') else short_orders
        self.check(language, change, [*orders, *self.LONG_ORDERS], folder, use_new_one)
        self.check(language, change, short_orders, folder, use_new_one, command=OWN_COMMAND)

    def test_every_order_of_a_change(self, folder, use_new_one):
        self.check(LANGUAGE, 'code ' + CODE.upper(), find_orders(self.STEPS, 3), folder, use_new_one)

    @staticmethod
    def leave_out_module(given):
        """If an ability cannot be built, a module stays in the payloads of a new one, but not in those of a built one."""
        return [one and (one[0], {name: text for name, text in one[1].items() if name not in MODULES}) for one in given]

    def check(self, language, change, orders, folder, use_new_one, **values):
        there, back = find_changes(language)[change]
        for order in orders:
            path = folder / uuid4().hex
            make_folder(path)
            os.chdir(path)
            server = Server(make_ability(('psh', 'cmd'), language=language, **values))
            assert all(server.use()[0])
            server.save()
            self.follow(server, order, there, back)
            assert self.leave_out_module(server.use()[0]) == self.leave_out_module(use_new_one(server)), order
            assert server.use()[1] == 0, 'nothing was changed since'

    @pytest.mark.parametrize('shells', [('sh',), ('psh', 'cmd')])
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_order_without_a_change(self, language, shells, folder):
        for number, order in enumerate(find_orders(('use', 'start', 'save'), 3)):
            path = folder / str(number)
            make_folder(path)
            os.chdir(path)
            server = Server(make_ability(shells, language=language))
            first, builds = server.use()
            assert builds == len(shells)
            server.save()
            self.follow(server, order, None, None)
            assert server.use() == (first, 0), order
            assert len(server.docker.builds) == builds, order

    @pytest.mark.parametrize('hash_seed', ['1', '2', '3'])
    def test_start_of_another_process(self, hash_seed, folder):
        """Every start of the server is a new process, and Python orders the texts in a set differently in each."""
        server = Server(*(make_ability(language=language, build_target=language + '.bin') for language in ENVIRONMENTS))
        assert server.use()[1] == len(ENVIRONMENTS)
        server.save()
        server.stop()
        saved = [vars(executor) for executor in server.list_executors(server.saved)]
        start = 'import json, sys, {0}; print({0}.start_with(json.load(sys.stdin)).use()[1])'.format(Path(__file__).stem)
        result = subprocess.run([sys.executable, '-c', start], input=json.dumps(saved), capture_output=True, text=True,
                                env={**os.environ, 'PYTHONPATH': str(Path(__file__).parent), 'PYTHONHASHSEED': hash_seed})
        assert (result.stdout, result.returncode) == ('0\n', 0), result.stderr


class TestChangedAbility:

    @pytest.mark.parametrize('command', [None, OWN_COMMAND])
    def test_other_code_starts_a_build(self, command, start):
        server = start(command=command)
        server.use()
        server.save(lambda executor: setattr(executor, 'code', 'other code'))
        (given, files), = server.use()[0]
        assert given == (command or './' + PROGRAM)
        assert 'other code' in files[PROGRAM] and len(server.docker.builds) == 2

    def test_program_of_an_earlier_build_target_is_not_given(self, start):
        server = start()
        server.use()
        server.save(lambda executor: setattr(executor, 'build_target', 'second.bin'))
        (command, files), = server.use()[0]
        assert command == './second.bin' and PROGRAM not in files and 'second.bin' in files[command[2:]]

    def test_module_is_there_for_a_later_build(self, start):
        server = start(payloads=MODULES)
        (_, files), = server.use()[0]
        assert list(files) == [PROGRAM], 'the agent does not need the modules'
        server.save()
        (PROGRAMS / PROGRAM).unlink()
        server.start()
        assert server.use() == ([('./' + PROGRAM, files)], 1)
        for name in MODULES:
            assert 'tar -xf ' + name in server.docker.builds[-1]['command'] and name in server.docker.builds[-1]['files']

    def test_modules_can_be_taken_out_through_their_note(self, start):
        server = start()
        server.use()
        server.save(lambda executor: executor.additional_info.pop('go_modules', None))
        assert [server.use()[1] for _ in range(2)] == [1, 0]
        assert 'tar' not in server.docker.builds[-1]['command'] and not {*MODULES} & {*server.docker.builds[-1]['files']}

    def test_module_without_a_file_is_not_needed_for_a_finished_program(self, start):
        server = start(payloads=[MODULE])
        first, _ = server.use()
        server.save()
        (FILES / MODULE).unlink()
        assert server.use() == (first, 0)
        server.start()
        assert server.use() == (first, 0)

    @pytest.mark.parametrize('name', ['a b.tar', '; id .tar', 'missing.tar', '../module.tar', ''])
    def test_saved_name_of_a_module_is_checked_like_a_payload(self, name, start, caplog):
        server = start(payloads=[MODULE])
        server.use()
        server.save(lambda executor: setattr(executor, 'code', 'other code'))
        executor, = server.executors
        key, = [key for key, value in executor.additional_info.items() if value == MODULE]
        executor.additional_info[key] = MODULE + ',' + name
        if name and 'missing' not in name:
            (FILES / name).write_text('content')
        assert server.use() == ([None], 0) and repr(name) in caplog.text

    @pytest.mark.parametrize('exit_code', [0, 1])
    def test_build_that_failed_is_tried_again_after_a_change(self, exit_code, start):
        server = start()
        server.docker.exit_code = 1
        assert [server.use()[1] for _ in range(3)] == [1, 0, 0]
        server.docker.exit_code = exit_code
        server.save(lambda executor: setattr(executor, 'code', 'other code'))
        assert [server.use()[1] for _ in range(3)] == [1, 0, 0]
        assert (PROGRAMS / PROGRAM).exists() == (exit_code == 0)

    @pytest.mark.parametrize('field, value', [('code', 'other code'), ('build_target', 'second.bin')])
    def test_build_that_failed_is_tried_again_after_a_change_there_and_back(self, field, value, start):
        server = start()
        first = getattr(server.executors[0], field)
        for current, exit_code in ((first, 0), (value, 1), (first, 0), (value, 0)):
            server.docker.exit_code = exit_code
            set_field(field, current)(server)
            given, = server.use()[0]
            assert bool(get_program(given)) == bool(given) == (exit_code == 0)

    def test_program_is_not_given_while_a_build_after_a_change_ends_early(self, start):
        server = start()
        server.use()
        server.save(lambda executor: setattr(executor, 'code', 'other code'))
        server.docker.exit_code = 137
        with pytest.raises(RuntimeError):
            server.use()
        assert [executor.command for executor in server.executors] == [None]
        server.docker.exit_code = 0
        (_, files), = server.use()[0]
        assert 'other code' in files[PROGRAM]

    def test_module_that_changes_during_a_build(self, start):
        server = start(payloads=[MODULE])
        create = server.docker.containers.create

        def change_file(*args, **options):
            server.docker.containers.create = create
            (FILES / MODULE).write_text('other content')
            return create(*args, **options)
        server.docker.containers.create = change_file
        assert [server.use()[1] for _ in range(3)] == [1, 1, 0]


class OneOfThem:
    """A server where a change reaches only one of its executors."""

    def __init__(self, server, number):
        self.start, self.save = server.start, functools.partial(server.save, numbers=[number])


class TestAbilitiesWithOneProgram:
    """One rule for every number of abilities, every two environments, every two names that lead to one file, everything
    that can be different between two, and every order of uses, saves, changes and starts: only a change leads to a build,
    however often each is asked. Everyone gets the program of one of them as it is now, the one that was changed gets its
    own, and the log names both if it is not its own."""

    # A name can lead to the file of another one by its end, and on some disks with other capitals or accents
    NAMES = [(PROGRAM, PROGRAM), ('program.donut', 'program.donut.exe'), (PROGRAM, PROGRAM.upper()),
             ('pr\u00f6gram.bin', 'pro\u0308gram.bin')]
    # Two names that lead to two files on every disk
    OWN_NAMES = (PROGRAM, OTHER + PROGRAM)
    CHANGES = {'code': 'other code', 'no program': BROKEN_CODE, 'name': 'own-{}.bin', 'module': 'other content'}

    @staticmethod
    def make_abilities(is_one, languages=(LANGUAGE, 'go_windows'), names=NAMES[0], users=(0,)):
        """One ability for each name, or one for two systems. Only those with the numbers of `users` have payloads."""
        executors = [Executor(language=language, build_target=name, platform=system, code='code number {}'.format(number),
                              payloads=[payload for payload in PAYLOADS * (number in users)
                                        if payload not in MODULES or is_go(language)])
                     for number, (language, name, system) in enumerate(zip(languages, names, itertools.cycle(SYSTEMS)))]
        return [Ability(executors)] if is_one else [
            Ability([executor], '{}-{}'.format(ABILITY_ID, number)) for number, executor in enumerate(executors)]

    def change(self, server, kind, number):
        """Change one of them and save it."""
        if kind == 'module':
            (FILES / (OTHER + MODULE if number else MODULE)).write_text(self.CHANGES[kind])  # only the first one has modules
            server.save()
        else:
            field = 'build_target' if kind == 'name' else 'code'
            server.save(lambda executor: setattr(executor, field, self.CHANGES[kind].format(number)), [number])

    @staticmethod
    def take_back(server, abilities, number):
        first = Server.list_executors(abilities)[number]
        server.save(lambda executor: vars(executor).update(code=first.code, build_target=first.build_target), [number])

    def check(self, abilities, orders, folder, use_new_one, caplog):
        """Follow each order of steps. A step is a method of the server, or a change and the number of its executor."""
        for order in orders:
            path = folder / uuid4().hex
            make_folder(path)
            os.chdir(path)
            server = Server(*Server.save_all(abilities))
            assert server.use()[1] == len([one for one in use_new_one(server) if one])
            server.save()
            used, is_known, is_noted = self.get_values(server), True, True
            for step in order:
                if isinstance(step, str):
                    getattr(server, step)()
                elif step[0] == 'back':
                    self.take_back(server, abilities, step[1])
                else:
                    self.change(server, *step)
                if step == 'use':
                    is_noted = is_noted and used == self.get_values(server)
                    used, is_known = self.get_values(server), True
                elif step == 'start':
                    is_known = is_noted
                else:
                    is_noted = is_known
            is_changed = [now != before for now, before in zip(self.get_values(server), used)]
            has_own = [self.read_program(executor) == get_program(own)
                       for executor, own in zip(server.executors, use_new_one(server))]
            caplog.clear()
            given, builds = server.use()
            if any(is_changed):
                assert builds > 0 or all(own for own, now in zip(has_own, is_changed) if now), order
            elif is_known and not self.is_broken(server):
                assert builds == 0, order
            self.check_given(server, given, is_changed, use_new_one, caplog, order)
            if self.is_broken(server):
                assert server.use()[1] <= 1, order
            self.check_that_builds_end(server, use_new_one, caplog, order)

    def check_that_builds_end(self, server, use_new_one, caplog, order):
        for _ in range(3):
            caplog.clear()
            given, builds = server.use()
            assert builds == 0, order
            self.check_given(server, given, [False] * len(given), use_new_one, caplog, order)

    @staticmethod
    def read_program(executor):
        """The content of the program that is there under the name of an executor."""
        return Server.read_first_line(asyncio.run(find_file_path(executor.build_target, 'payloads'))[1])

    @staticmethod
    def get_values(server):
        module = (FILES / MODULE).read_text()
        return [(executor.code, executor.build_target, number == 0 and is_go(executor.language) and module)
                for number, executor in enumerate(server.executors)]

    @staticmethod
    def is_broken(server):
        """A build that gives no program is tried again after a start, and takes the program of the other one away."""
        return any(executor.code == BROKEN_CODE for executor in server.executors)

    @staticmethod
    def check_given(server, given, is_changed, use_new_one, caplog, order):
        own = use_new_one(server)
        programs = [get_program(one) for one in own]
        owners = ['Ability {} ({}/{}, {!r})'.format(owner, executor.platform, executor.name, executor.build_target)
                  for owner, executor in zip(server.owners, server.executors)]
        for number, owner in enumerate(owners):
            program = get_program(given[number])
            if own[number] or not program:  # what gives no program can still get that of the other one
                assert (given[number] and given[number][0]) == (own[number] and own[number][0]), order
            assert program in programs, order
            assert program or not programs[number], order
            assert program == programs[number] or not is_changed[number], order
            warnings = [record.getMessage() for record in caplog.records if record.levelname == 'WARNING'
                        and record.getMessage().startswith(owner)]
            assert len(warnings) == (program != programs[number]), order
            for message in warnings:
                assert any(other in message for other, its in zip(owners, programs) if its == program), message

    def test_subjects_are_found(self):
        assert {'.dll', '.tar', '.donut'} <= set(find_ends())

    @pytest.mark.parametrize('names', [*NAMES, OWN_NAMES])
    @pytest.mark.parametrize('is_one', [False, True])
    def test_every_order(self, is_one, names, folder, use_new_one, caplog):
        changes = [*itertools.product((*self.CHANGES, 'back'), range(2))]
        orders = find_orders(['use', 'save', 'start', *changes], 2 if names == self.NAMES[0] else 1)
        long_orders = [(change, *steps, ('back', number)) for change in changes for number in range(2)
                       for steps in (['use'], ['use', 'save', 'start'])]
        self.check(self.make_abilities(is_one, names=names), [*orders, *long_orders], folder, use_new_one, caplog)

    @pytest.mark.parametrize('first', ENVIRONMENTS)
    def test_every_two_environments(self, first, folder, use_new_one, caplog):
        for second, is_one in itertools.product(ENVIRONMENTS, (False, True)):
            orders = [(), ('start',), (('code', 0),), (('code', 1), 'start')]
            self.check(self.make_abilities(is_one, (first, second)), orders, folder, use_new_one, caplog)

    @pytest.mark.parametrize('end', find_ends())
    def test_every_end_of_the_name(self, end, folder, use_new_one, caplog):
        for language, is_one in itertools.product(ENVIRONMENTS, (False, True)):
            abilities = self.make_abilities(is_one, [language] * 2, ['program' + end] * 2, users=(0, 1))
            self.check(abilities, [(), ('start',), (('code', 0),), (('code', 1), 'start')], folder, use_new_one, caplog)

    @pytest.mark.parametrize('number', [3, 4])
    def test_every_number_of_abilities(self, number, folder, use_new_one, caplog):
        """Everyone in turn is the one that is changed, and the one that has a program of its own or is not built."""
        orders = find_orders(['use', 'save', 'start', *itertools.product(self.CHANGES, range(number))], 1)
        for single, name in itertools.product(range(number + 1), (OTHER + PROGRAM, 'no plain name')):
            names = [name if one == single else PROGRAM for one in range(number)]
            self.check(self.make_abilities(False, [LANGUAGE] * number, names), orders, folder, use_new_one, caplog)

    @pytest.mark.parametrize('language, change', [
        (language, change) for language in ENVIRONMENTS for change in find_changes(language)])
    def test_everything_that_can_be_different(self, language, change, folder, use_new_one, caplog):
        """The first one, the second one or both are changed."""
        for numbers in ([0], [1], [0, 1]):
            path = folder / uuid4().hex
            make_folder(path)
            os.chdir(path)
            server = Server(*self.make_abilities(False, [language] * 2, users=(0, 1)))
            server.use()
            server.save()
            for number in numbers:
                find_changes(language)[change][0](OneOfThem(server, number))
            server.use()
            self.check_that_builds_end(server, use_new_one, caplog, numbers)

    @pytest.mark.parametrize('is_one', [False, True])
    def test_name_of_its_own_gives_the_own_program(self, is_one, folder):
        """The warning asks for that, and only one of the two needs another name."""
        server = Server(*self.make_abilities(is_one))
        assert [server.use()[1] for _ in range(3)] == [2, 0, 0]
        self.change(server, 'name', 1)
        given, builds = server.use()
        assert builds == 2
        assert ['code number {}'.format(number) in get_program(one) for number, one in enumerate(given)] == [True, True]
        assert server.use() == (given, 0)

    def test_deleted_ability_does_not_keep_the_program(self, folder):
        server = Server(*self.make_abilities(False))
        server.use()
        del server.abilities[1]
        (given,), builds = server.use()
        assert builds == 1 and 'code number 0' in get_program(given)

    def test_programs_of_an_earlier_version_stay(self, folder):
        """Nobody knows which of the two gave the program, or whether a module is missing."""
        abilities = self.make_abilities(False)
        for executor in Server.list_executors(abilities):
            executor.payloads, executor.additional_info = [PROGRAM], dict(NOTE_OF_AN_EARLIER_VERSION)
        (PROGRAMS / PROGRAM).write_text('program of an earlier version')
        server = Server(*abilities)
        assert [server.use()[1] for _ in range(3)] == [0, 0, 0]
        self.change(server, 'code', 0)
        assert [server.use()[1] for _ in range(3)] == [1, 0, 0]


class TestLanguageWithoutEnvironment:

    @pytest.mark.parametrize('command', [None, OWN_COMMAND])
    def test_ability_is_named_and_has_no_command_for_a_program(self, command, start, caplog):
        server = start(language=NO_ENVIRONMENT, command=command)
        given, builds = server.use()
        assert builds == 0 and [one and one[0] for one in given] == [command]
        assert all(PROGRAM not in files for _, files in filter(None, given))
        message, = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
        assert ABILITY_ID in message and repr(NO_ENVIRONMENT) in message

    def test_ability_works_after_a_correction(self, start):
        server = start(language=NO_ENVIRONMENT)
        server.use()
        server.save(lambda executor: setattr(executor, 'language', LANGUAGE))
        (command, files), = server.use()[0]
        assert command == './' + PROGRAM and LANGUAGE.split('_')[1] in files[PROGRAM]

    def test_every_environment_is_registered_at_the_start(self, start):
        start(language=NO_ENVIRONMENT)
        assert set(Executor.HOOKS) == {*ENVIRONMENTS, NO_ENVIRONMENT}


class TestAbilityOfAnEarlierVersion:
    """Caldera 5.3.0 took the modules out of an ability for good, wrote one form of the command for every system and noted
    only that something was built."""

    @staticmethod
    def make_saved_one(language, platform='linux', code=CODE, program=PROGRAM):
        (PROGRAMS / program).write_text('program of an earlier version')
        payloads = [name for name in PAYLOADS if name not in MODULES]
        return make_ability(payloads=[*payloads, program], language=language, platform=platform, code=code,
                            build_target=program, command='.\\' + program, **NOTE_OF_AN_EARLIER_VERSION)

    @pytest.mark.parametrize('program', [PROGRAM, 'program.dll', 'program.tar'])
    @pytest.mark.parametrize('platform', SYSTEMS)
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_unchanged(self, language, platform, program, folder):
        """Its program can be out of date, so it is built once more. For Go that could lack a module."""
        server = Server(self.make_saved_one(language, platform, program=program))
        for builds in ((0, 0) if is_go(language) else (1, 0)):
            ((command, files),), number = server.use()
            assert number == builds and command == ('.\\' if platform == 'windows' else './') + program
            assert ('earlier version' in files[program]) == is_go(language)

    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_without_its_program(self, language, folder):
        ability = self.make_saved_one(language)
        (PROGRAMS / PROGRAM).unlink()
        server = Server(ability)
        (_, files), = server.use()[0]
        assert json.dumps(CODE) in files[PROGRAM] and server.use()[1] == 0

    @pytest.mark.parametrize('order', find_orders(('use', 'save', 'start'), 2))
    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_every_order_of_a_change(self, language, order, folder):
        for change in (set_field('code', 'other code'), set_field('build_target', 'second.bin'),
                       add_payload(OTHER + 'notes.txt')):
            for place in range(len(order) + 1):
                server = Server(self.make_saved_one(language))
                TestAgentGetsWhatTheAbilitySays.follow(server, [*order[:place], 'change', *order[place:]], change, None)
                (command, files), = server.use()[0]
                program = server.executors[0].build_target
                assert command == './' + program and 'earlier version' not in files[program]
                assert json.dumps(server.executors[0].code) in files[program]
                assert files.keys() - {program, *PAYLOADS, OTHER + 'notes.txt'} == set()

    @pytest.mark.parametrize('language', ENVIRONMENTS)
    def test_file_that_is_changed_while_the_server_runs(self, language, folder):
        """Caldera reads the file of an ability again after a change, with the note that an earlier version left there."""
        server = Server(self.make_saved_one(language))
        for number in range(3):
            code = 'code number {}'.format(number)
            server.abilities = server.save_all(server.saved)
            server.executors[0].code = code
            (_, files), = server.use()[0]
            assert code in files[PROGRAM]

    def test_module_can_be_named_again(self, folder):
        server = Server(self.make_saved_one(LANGUAGE))
        add_payload(MODULE)(server)
        (_, files), = server.use()[0]
        assert 'tar -xf ' + MODULE in files[PROGRAM] and MODULE not in files

    def test_language_without_environment(self, folder):
        """There was a command for a program that nobody had built."""
        ability = make_ability(payloads=[PROGRAM], language=NO_ENVIRONMENT, command='.\\' + PROGRAM, build_error='True')
        assert Server(ability).use() == ([None], 0)
