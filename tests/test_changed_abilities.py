"""Tests for what an agent gets from an ability that was used, saved or changed before, also after a new start.

Docker and Caldera are replaced by small stand-ins, so the tests need neither a Docker daemon nor a Caldera checkout.
"""
import asyncio
import copy
import functools
import itertools
import json
import logging
import os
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
OWN_COMMAND = './{} --option'.format(PROGRAM)
LANGUAGE = 'go_linux'
NO_ENVIRONMENT = 'pascal'
SYSTEMS = ('linux', 'windows')
ABILITY_ID = '123'
# What Caldera 5.3.0 has in the file of an ability that was built
NOTE_OF_AN_EARLIER_VERSION = {'built': 'True', 'build_error': 'False'}

with open(PLUGIN_DIR / 'conf' / 'environments.yml', encoding='utf-8') as fh:
    ENVIRONMENTS = yaml.safe_load(fh)['enabled']


class Executor:
    """An executor of Caldera. All of them share the hooks."""

    HOOKS = {}

    def __init__(self, language=LANGUAGE, payloads=PAYLOADS, command=None, code=CODE, build_target=PROGRAM, name='sh',
                 platform='linux', **additional_info):
        self.name, self.platform, self.language, self.code = name, platform, language, code
        self.command, self.build_target, self.payloads = command, build_target, payloads
        self.additional_info = additional_info


class Ability:
    ability_id = ABILITY_ID

    def __init__(self, executors):
        self.kept = list(executors)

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
            return dict(StatusCode=self.exit_code)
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
    return None, next((str(path) for path in (PROGRAMS / name, FILES / name) if path.exists()), None)


class Server:
    """Caldera with the plugin and its abilities, in the current folder."""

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

    def save(self, change=lambda executor: None):
        """Do what the page of an ability does: get the ability, change it and send all of it back."""
        self.abilities = self.save_all(self.abilities)
        for executor in (*self.executors, *self.list_executors(self.written)):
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
    changes = {}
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
        server = start(payloads=[MODULE])
        (_, files), = server.use()[0]
        assert list(files) == [PROGRAM], 'the agent does not need the module'
        server.save()
        (PROGRAMS / PROGRAM).unlink()
        server.start()
        assert server.use() == ([('./' + PROGRAM, files)], 1)
        assert 'tar -xf ' + MODULE in server.docker.builds[-1]['command'] and MODULE in server.docker.builds[-1]['files']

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
            (_, files), = server.use()[0]
            assert bool(files[server.executors[0].build_target]) == (exit_code == 0)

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

    def test_ability_with_the_program_name_of_another_one(self, start):
        server = start()
        for ability in (*server.abilities, make_ability(code='other code')) * 2:
            server.abilities = [ability]
            (_, files), = server.use()[0]
            assert json.loads(files[PROGRAM])['files']['code.go'] == server.executors[0].code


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
