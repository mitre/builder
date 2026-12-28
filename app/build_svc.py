import contextlib
import errno
import fcntl
import hashlib
import itertools
import os
import re
import shlex
import shutil
import json
import logging
import unicodedata

import docker

from app.utility.base_service import BaseService


class BuildService(BaseService):
    """Compiles the code of abilities into programs, in Docker containers, and gives each executor its program as a payload and the command that starts it."""

    # Every container carries this label. Its value is the build folder, so each installation finds only its own.
    CONTAINER_LABEL = 'caldera.builder.build_directory'
    # A name goes into the build command and into the command of the agent. Every shell reads such a name as one word,
    # and no program takes it for an option.
    PLAIN_NAME = re.compile(r'\.?\w[\w.+@-]*')
    # Caldera saves the `additional_info` of an executor with the ability, as texts. The note about a build has the name of
    # its program and the checksums of its sources and program. Earlier versions noted only that there was a build.
    BUILD_NOTE = 'built'
    EARLIER_BUILD_NOTE = 'True'
    MODULES_NOTE = 'go_modules'

    def __init__(self, services):
        """Set the folders, names and limits of a build, and connect to Docker with the settings of the environment.

        :param services: services of Caldera by name; file_svc and data_svc are used
        """
        self.log = self.add_service('build_svc', self)
        self.file_svc = services.get('file_svc')
        self.data_svc = services.get('data_svc')
        self.payloads_directory = os.path.join('plugins', 'builder', 'payloads')
        self.build_directory = os.path.join('plugins', 'builder', 'build')
        self.build_envs = dict()
        self.build_file = 'code'
        self.error_file = 'error.log'
        self.build_prefix = 'build-'
        self.build_time_limit = 600  # seconds
        self.build_lock = None
        self.known_builds = set()  # sources and program of each build, as in the notes

        logging.getLogger('docker').setLevel(logging.WARNING)
        self.urllib3_log_level = logging.WARNING
        self.urllib3_log_level_orig = logging.getLogger('urllib3').level
        self.docker_client = self._create_docker_client()

    async def initialize_code_hook_functions(self):
        """Start dynamic code compilation for abilities

        A language of another kind than a text is left out, and the log says so. The abilities after it are built.
        """
        for ability in await self.data_svc.locate('abilities'):
            for executor in ability.executors:
                if executor.language is None:
                    continue
                problem = self._find_text_problem('language', executor.language)
                if problem:
                    self._log_refusal(ability, problem)
                elif executor.code and executor.language:
                    executor.HOOKS[executor.language] = self.generate_ability_execution_method
                    if not self._find_value_problem(executor):
                        await self._read_build_note(executor, is_start=True)

    async def generate_ability_execution_method(self, ability, executor):
        """Set command and payloads for an Ability, and build it if it is new or has changed since its last build

        If the plugin does not build it, the log says why, and the ability loses only what the plugin added to it for an
        earlier build. This raises nothing then, because an operation does not go on after an error of a plugin. Caldera
        skips an ability without a command.

        :param ability: Ability to set command and payloads for
        :type ability: Ability
        :param executor: Executor to set command and payloads for
        :type executor: Executor
        """
        self._take_out_program(executor)
        if isinstance(executor.language, str) and not self._get_environment(executor):
            self.log.warning('Not building ability %s. There is no build environment for its language %.100r.',
                             ability.ability_id, executor.language)
            return
        problem = self._find_value_problem(executor)
        if not problem:
            await self._read_build_note(executor)
            sources = await self._describe_sources(executor)
            is_built = self._is_built(executor, sources)
            other = await self._find_other_owner(executor, sources) if not is_built else None
            if not is_built and not other:
                problem = self._find_folder_problem() or await self._find_reference_problem(executor)
        if problem:
            self._log_refusal(ability, problem)
            return
        if other:
            self.log.warning('%s gets the program of %s. Their build_target is the same file, so give each one of its own.',
                             self._describe_owner(ability, executor), self._describe_owner(*other))
        elif not is_built:
            self._lock_build_directory()
            await self._build_executor(ability, executor)
            self.known_builds.add(sources | {self._describe_program(executor)})

        # The agent does not need the modules. An entry for two shells gives its executors the same list, and each of them
        # is built, so this executor gets a list of its own.
        modules = self._get_go_modules(executor)
        executor.payloads = [*self._get_own_payloads(executor), executor.build_target]
        if modules:
            executor.additional_info[self.MODULES_NOTE] = ','.join(modules)
        if not other:
            self._write_build_note(executor, sources)
        if not executor.command or self._is_command_for(executor.build_target, executor):
            # Without a program there is nothing to start. An agent would only say that it does not find it.
            executor.command = self._build_command_block_syntax(payload=executor.build_target, platform=executor.platform) \
                if self._describe_program(executor) else None

    async def stage_enabled_dockers(self):
        """Clear away what an earlier run left behind and start downloading docker images"""
        self._set_urllib3_logging()
        try:
            for folder in (self.build_directory, self.payloads_directory):
                with contextlib.suppress(OSError):
                    os.makedirs(folder, exist_ok=True)
            is_only_server = self._lock_build_directory()
            if is_only_server:
                self._remove_old_containers()
            else:
                self.log.warning('Not clearing away earlier builds: another server uses %s, or it cannot be locked',
                                 self.build_directory)
            self._remove_payload_links()
            problem = self._find_folder_problem()
            if problem:
                self.log.error('Abilities are not built. %s', problem)
            elif is_only_server:
                self._remove_old_build_directories()
            await self._download_docker_images()
        finally:
            self._unset_urllib3_logging()

    """ PRIVATE """

    def _set_urllib3_logging(self):
        """Silence urllib3 requests"""
        logging.getLogger('urllib3').setLevel(self.urllib3_log_level)

    def _unset_urllib3_logging(self):
        """Unsilence urllib3 requests"""
        logging.getLogger('urllib3').setLevel(self.urllib3_log_level_orig)

    def _create_docker_client(self):
        """Create docker client from environment"""
        self._set_urllib3_logging()
        try:
            return docker.from_env()
        finally:
            self._unset_urllib3_logging()

    def _lock_build_directory(self):
        """Lock the build folder until this server ends, however it ends. A second server in the same folder does not
        get the lock, so it leaves alone what the first one is building.

        :return: Whether this server has the lock
        :rtype: bool
        """
        if self.build_lock is None:
            with contextlib.suppress(OSError):
                folder = os.open(self.build_directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.build_lock = folder
                finally:
                    if self.build_lock is None:
                        os.close(folder)
        return self.build_lock is not None

    def _is_built(self, executor, sources):
        """Tell if there is nothing to build: these sources gave the program that is there now

        If a build gave no program, this executor is not built again until something changes or the server starts again.

        :param executor: Executor to look at
        :type executor: Executor
        :param sources: What `_describe_sources` tells about it
        :type sources: frozenset
        :return: Whether the executor is built
        :rtype: bool
        """
        note, program = executor.additional_info.get(self.BUILD_NOTE), self._describe_program(executor)
        return bool(note if program else note == executor.build_target) and self._is_known(sources, program)

    async def _find_other_owner(self, executor, sources):
        """Find out if the program that is there now is of another executor, while neither of the two has changed since its
        last build. A new build would only take the program away from the other one, which would then be built again, and so
        on, because an operation asks for all its abilities again and again.

        :param executor: Executor whose sources did not give the program
        :type executor: Executor
        :param sources: What `_describe_sources` tells about it
        :type sources: frozenset
        :return: Ability and executor that the program is of, or None if this executor has to be built
        :rtype: tuple(Ability, Executor)
        """
        target, *noted = str(executor.additional_info.get(self.BUILD_NOTE)).split(' ')
        is_unchanged = sources <= set(noted) if noted else self._is_known(sources, None)
        if target != executor.build_target or not is_unchanged:
            return None
        for ability in await self.data_svc.locate('abilities'):
            for other in ability.executors:
                if not self._find_value_problem(other) and self._is_same_program(executor, other) and \
                        self._is_known(await self._describe_sources(other), self._describe_program(other)):
                    return ability, other

    def _is_same_program(self, executor, other):
        """Tell if the programs of two executors are one file. Two names can lead to it, for example `a.donut` and
        `a.donut.exe`, or `a.bin` and `A.bin` on some disks."""
        with contextlib.suppress(OSError):
            return os.path.samefile(*(self._get_payload_path(one.build_target) for one in (executor, other)))

    @staticmethod
    def _describe_owner(ability, executor):
        """Name an executor for the log"""
        return 'Ability {} ({}/{}, {!r})'.format(ability.ability_id, executor.platform, executor.name, executor.build_target)

    def _is_known(self, sources, program):
        """Tell if a build of these sources gave this program, or none if that is None"""
        return any(sources | {program} <= build for build in self.known_builds)

    async def _describe_sources(self, executor):
        """Describe everything that a build depends on. The language counts by the settings of its environment, and the
        build target by the name of the program. The order counts only for the references, because a build uses them in it.
        A reference without a file is left out: a finished program does not need it.

        :param executor: Executor with values that a build accepts
        :type executor: Executor
        :return: Checksum of all values, and name and checksum of each reference
        :rtype: frozenset
        """
        references = self._get_build_payloads(executor)
        values = [self._get_environment(executor), executor.code, sorted({*self._get_own_payloads(executor)}), references]
        sources = {hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()}
        for payload in references:
            sources.add(self._describe_file(payload, await self._find_reference(payload)))
        return frozenset(sources - {None})

    def _describe_program(self, executor):
        """Get name and checksum of the program of an executor, or None if there is none"""
        return self._describe_file(executor.build_target, self._get_payload_path(executor.build_target))

    def _describe_file(self, name, path):
        """Get a name with the checksum of its file, or None if there is no regular file that the server can read"""
        if path and self._is_regular_file(path):
            with contextlib.suppress(OSError), open(path, 'rb') as f:
                return '{}:{}'.format(name, hashlib.file_digest(f, 'sha256').hexdigest())

    async def _read_build_note(self, executor, is_start=False):
        """Learn from the note of an executor what an earlier run of the server has built

        Earlier versions did not note what they had built, so that is built once more. Only a Go program stays until
        something changes: those versions lost the names of its modules, so a new build could fail.

        :param executor: Executor with values that a build accepts
        :type executor: Executor
        :param is_start: Whether the server starts. Later a note of an earlier version can come back with a changed file.
        :type is_start: bool
        """
        note = str(executor.additional_info.get(self.BUILD_NOTE) or '')
        if note != self.EARLIER_BUILD_NOTE:
            self.known_builds.add(frozenset(note.split()[1:]))
            return
        sources, program = await self._describe_sources(executor), self._describe_program(executor)
        if executor.language.startswith('go_') and program and \
                (is_start or not any(program in build for build in self.known_builds)):
            self.known_builds.add(sources | {program})
        self._write_build_note(executor, sources)

    def _write_build_note(self, executor, sources):
        """Note in an executor what was built. Without a program there is only its name, so that the next run tries again."""
        program = self._describe_program(executor)
        build = [*sorted(sources), program] if program and self._is_known(sources, program) else []
        executor.additional_info[self.BUILD_NOTE] = ' '.join([executor.build_target, *build])

    def _get_noted_program(self, executor):
        """Get the name of the program that the plugin added to the payloads before, or None"""
        note = str(executor.additional_info.get(self.BUILD_NOTE) or '')
        if note and note != self.EARLIER_BUILD_NOTE:
            return note.split(' ')[0]
        # Earlier versions added it also if there was no build environment, and noted that
        is_added = note or str(executor.additional_info.get('build_error')) == self.EARLIER_BUILD_NOTE
        return executor.build_target if is_added else None

    def _take_out_program(self, executor):
        """Take out what the plugin added for an earlier build, so that no agent runs the program from before a change"""
        program = self._get_noted_program(executor)
        if program and self._is_command_for(program, executor):
            executor.command = None
        if program and isinstance(executor.payloads, list):
            executor.payloads = [payload for payload in executor.payloads if payload != program]

    def _is_command_for(self, program, executor):
        """Tell if the command of an executor only starts a program, as the plugin writes it for one system or another"""
        return executor.command in [self._build_command_block_syntax(payload=program, platform=platform)
                                    for platform in ('windows', None)]

    def _get_own_payloads(self, executor):
        """Get the payloads that the author of an ability listed, without modules and without the program"""
        others = [*self._get_go_modules(executor), executor.build_target]
        return [payload for payload in executor.payloads if payload not in others]

    def _get_environment(self, executor):
        """Get the settings of the build environment for the language of an executor, or None if there is none"""
        return self.get_config(prop='enabled', name='build').get(executor.language)

    async def _build_executor(self, ability, executor):
        """Dynamically compile a payload for an ability/executor

        :param ability: Ability to dynamically compile code for
        :type ability: Ability
        :param executor: Executor to dynamically compile code for
        :type executor: Executor
        :return: Command to run, payload name
        :rtype: string, string
        """
        self.log.debug('Building %s/%s (%s) for ability %s', executor.platform, executor.name, executor.language,
                       ability.ability_id)
        self._set_urllib3_logging()
        try:
            await self._build_executor_with_docker(self._get_environment(executor), ability, executor)
        finally:
            self._unset_urllib3_logging()

    async def _build_executor_with_docker(self, env, ability, executor):
        """Dynamically compile executor in Docker, in a folder that no other build ever uses

        :param env: Build environment settings
        :type env: dict
        :param ability: Ability to dynamically compile code for
        :type ability: Ability
        :param executor: Executor to dynamically compile code for
        :type executor: Executor
        :return: Command to run, payload name
        :rtype: string, string
        """
        build_dir = os.path.join(self.build_directory, self.build_prefix + self.generate_name())
        os.mkdir(build_dir)
        try:
            await self._stage_docker_directory(env, executor, build_dir)
            exit_code = self._run_target_docker(env, ability, executor, self._replace_build_vars(env, executor),
                                                build_dir)
            self._check_errors(executor.language, build_dir)
            if exit_code:
                self.log.error('The build for ability %s ended with exit code %s, not staging its output',
                               ability.ability_id, exit_code)
            self._stage_payload(build_dir, executor.build_target, is_complete=not exit_code)
        finally:
            self._remove_build_directory(build_dir)

    @staticmethod
    def _build_command_block_syntax(payload, platform):
        """Creates the command to run for a given payload

        :param payload: Payload name
        :type payload: string
        :param platform: System of the agent that runs the command
        :type platform: string
        :return: Agent command to run
        :rtype: string
        """
        return ('.\\{}' if platform == 'windows' else './{}').format(payload)

    async def _download_docker_images(self):
        """Download required docker images"""
        for language, language_data in self.get_config(prop='enabled', name='build').items():
            data = self.docker_client.images.list(name=language_data['docker'])
            if not data:
                self.log.info('Downloading docker image for builder plugin: %s', language_data['docker'])
                data = self.docker_client.images.pull(language_data['docker'])
            self.build_envs[language] = data[0] if isinstance(data, list) else data

    def _log_refusal(self, ability, problem):
        """Tell why an ability is not built

        :param ability: Ability that is not built
        :type ability: Ability
        :param problem: What is wrong with it
        :type problem: string
        """
        self.log.error('Not building ability %s. %s', ability.ability_id, problem)

    @staticmethod
    def _find_text_problem(field, value):
        """Check that a value is a text

        :param field: Name of the field that has the value
        :type field: string
        :param value: Value to look at. In the file of an ability it can be of any kind.
        :return: What is wrong, or None if it is a text
        :rtype: string
        """
        if not isinstance(value, str):
            return 'Its {} has to be a text, not {:.100}.'.format(field, repr(value))

    def _find_value_problem(self, executor):
        """Check the kind of every value that a build needs, and every name that goes into the build command

        :param executor: Executor to be built. In the file of an ability a value can be missing or of another kind.
        :type executor: Executor
        :return: What is wrong, or None if all values are fine
        :rtype: string
        """
        for field, value in (('language', executor.language), ('code', executor.code)):
            problem = self._find_text_problem(field, value)
            if problem:
                return problem
        if not isinstance(executor.payloads, list) or not all(isinstance(name, str) for name in executor.payloads):
            return 'Its payloads have to be a list of texts, not {:.100}.'.format(repr(executor.payloads))
        names = [('build_target', executor.build_target)]
        names += [('payload', payload) for payload in self._get_build_payloads(executor)]
        for field, name in names:
            if not self._is_plain_name(name):
                return 'Its {} {:.100} is not a plain file name. Such a name has only letters, digits and . _ - + @, ' \
                       'and it begins with a letter, a digit, _ or one dot.'.format(field, repr(name))
            if name.lower() == self.error_file:
                return 'Its {} {!r} is the name of the log of the build.'.format(field, name)

    def _is_plain_name(self, name):
        """Tell if a value is a plain file name

        :param name: Value to look at. In the file of an ability it can be missing, or a number.
        :return: Whether it is one
        :rtype: bool
        """
        if not isinstance(name, str):
            return False
        others = itertools.filterfalse(self._is_part_of_letter, name[1:])
        return bool(self.PLAIN_NAME.fullmatch(name[:1] + ''.join(others)))

    @staticmethod
    def _is_part_of_letter(sign):
        """Tell if a sign belongs to the letter before it. A regular expression does not count it as a letter.

        :param sign: Sign to look at
        :type sign: string
        :return: Whether it is an accent, a vowel sign or a joiner, as many scripts have them
        :rtype: bool
        """
        return unicodedata.category(sign).startswith('M') or sign in '\u200c\u200d'

    async def _find_reference_problem(self, executor):
        """Check that every reference of an ability has a file

        :param executor: Executor to be built
        :type executor: Executor
        :return: What is wrong, or None if there is a file for each
        :rtype: string
        """
        for payload in self._get_build_payloads(executor):
            if not await self._find_reference(payload):
                return 'Its payload {!r} is not a regular file in a payloads folder.'.format(payload)

    def _find_folder_problem(self):
        """Check that the server can work in the build and payloads folders

        :return: What is wrong and what to do about it, or None if both folders are fine
        :rtype: string
        """
        folders = [folder for folder in (self.build_directory, self.payloads_directory)
                   if not os.path.isdir(folder) or not os.access(folder, os.R_OK | os.W_OK | os.X_OK)]
        if folders:
            return 'The builder plugin needs folders that the user who runs Caldera can change. ' + \
                   self._describe_repair(folders)

    @staticmethod
    def _describe_repair(folders):
        """Tell how to make folders usable, whatever is wrong with them

        :param folders: Paths of the folders
        :type folders: List[str]
        :return: Sentence with the command
        :rtype: string
        """
        moves = []
        for folder in folders:
            if os.path.lexists(folder) and not os.path.isdir(folder):
                free_name = next(name for name in map((folder + '.old{}').format, itertools.count(1))
                                 if not os.path.lexists(name))
                moves.append('sudo mv ' + shlex.join([folder, free_name]))
        names = shlex.join(folders)
        repairs = ['sudo mkdir -p ' + names, 'sudo chown -R {} {}'.format(os.getuid(), names), 'chmod -R u+rwX ' + names]
        return 'To repair them: ' + ' && '.join(moves + repairs)

    def _remove_old_build_directories(self):
        """Remove the build folders that an earlier run left behind"""
        for name in os.listdir(self.build_directory):
            # Older versions had one folder for each environment
            if name.startswith(self.build_prefix) or name in self.get_config(prop='enabled', name='build'):
                self._remove_build_directory(os.path.join(self.build_directory, name))

    def _remove_payload_links(self):
        """Remove links from the payloads folder, because payloads have to be regular files

        If a link cannot be removed, or a folder cannot be searched for links, the error keeps the plugin disabled, and
        Caldera does not use its payloads.
        """
        def refuse(error):
            """Stop the search for links because of an error, unless it only says that a path leads nowhere or is too long.

            :param error: OSError with the path in its filename
            :raises OSError: With the path, the reason and the commands that repair the folder
            """
            # Caldera cannot use a path that leads nowhere or is too long either
            if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG):
                raise OSError('cannot look for links in {} ({}). {}'.format(
                              error.filename, error.strerror, self._describe_repair([self.payloads_directory])))

        for root, folders, files in os.walk(self.payloads_directory, onerror=refuse):
            if not os.access(root, os.X_OK):
                refuse(PermissionError(errno.EACCES, 'Permission denied', root))
            for path in [os.path.join(root, name) for name in folders + files]:
                if os.path.islink(path):
                    target = os.readlink(path)
                    try:
                        self._unlock_folder(root)
                        os.remove(path)
                    except OSError as e:
                        raise OSError('payloads have to be regular files, please remove the link {} to {} ({})'.format(
                                      path, target, e.strerror))
                    self.log.warning('Removed the link %s to %s. Payloads have to be regular files: to use that file, '
                                     'copy it into the folder.', path, target)

    def _get_payload_path(self, payload):
        """Get the path of a built payload. Donut files get .exe appended.

        :param payload: Payload name
        :type payload: string
        :return: Path in the payloads folder
        :rtype: string
        """
        path = os.path.join(self.payloads_directory, payload)
        return '{}.exe'.format(path) if path.endswith('.donut') else path

    def _stage_payload(self, build_dir, payload, is_complete=True):
        """Move Docker-built payload to Caldera payload directory

        Adds special rules:
        - Appends .exe to .donut files.
        - Only stages a regular file that is directly in the folder of the build.
        - Without such a file, or if the build is not complete, an older payload of that name is removed.

        :param build_dir: Folder of the build
        :type build_dir: string
        :param payload: Payload name
        :param payload: string
        :param is_complete: Whether the build ended without an error
        :type is_complete: bool
        """
        if not self._is_plain_name(payload):
            self.log.warning('Build target %r is not a plain file name, not staging it', payload)
            return
        src = os.path.join(build_dir, payload)
        dst = self._get_payload_path(payload)
        if os.path.isdir(dst) and not os.path.islink(dst):
            self.log.warning('Build target %r is the name of a folder in %s, not staging it', payload,
                             self.payloads_directory)
            return
        if os.path.lexists(dst):
            os.remove(dst)
        if not is_complete:
            return
        if self._is_regular_file(src):
            try:
                shutil.move(src=src, dst=dst)
            except BaseException:
                # On another disk this can leave a part of the file
                with contextlib.suppress(OSError):
                    os.remove(dst)
                raise
        elif os.path.lexists(src):
            self.log.warning('Build output %r is not a regular file, not staging it', payload)

    async def _stage_docker_directory(self, env, executor, build_dir):
        """Create code file and references in the folder of the build

        A reference has to be a payload, and a regular file.

        :param env: Build environment settings
        :type env: dict
        :param executor: Executor to be built
        :type executor: Executor
        :param build_dir: Folder of the build
        :type build_dir: string
        """
        build_file = '{}.{}'.format(self.build_file, env['extension']) if env.get('extension') else self.build_file
        with open(os.path.join(build_dir, build_file), 'w') as f:
            f.write(executor.code)

        for payload in self._get_build_payloads(executor):
            src = await self._find_reference(payload)
            if not src:
                raise FileNotFoundError('No regular file found for reference {!r}'.format(payload))
            shutil.copy(src=src, dst=build_dir)

    async def _find_reference(self, payload):
        """Find the file of a reference

        :param payload: Payload name
        :type payload: string
        :return: Path of the file, or None if there is no regular file with that name
        :rtype: string
        """
        payload_name = payload
        if self.is_uuid4(payload):
            payload_name, _ = self.file_svc.get_payload_name_from_uuid(payload)
        _, src = await self.file_svc.find_file_path(payload_name, location='payloads')
        return src if src and self._is_regular_file(src) else None

    def _remove_build_directory(self, build_dir):
        """Remove the folder of a build. If that fails no other build is affected, and the next start tries again.

        :param build_dir: Folder of the build
        :type build_dir: string
        """
        try:
            if os.path.isdir(build_dir) and not os.path.islink(build_dir):
                self._empty_folder(build_dir)
                os.rmdir(build_dir)
            else:
                os.remove(build_dir)
        except (OSError, ValueError, NotImplementedError) as e:
            self.log.warning('Could not remove %s, please remove it: %s', build_dir, e)

    def _empty_folder(self, folder):
        """Remove everything in a folder, read-only folders included. Links are removed, not followed.

        A container can still be changing the folder, so this works with opened folders and not with their paths.
        Folders inside other folders are moved up first, because they can be nested too deep.

        :param folder: Path of the folder to empty
        :type folder: string
        """
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        self._unlock_folder(folder)
        top = os.open(folder, flags)
        try:
            subfolders = ['.']
            while subfolders:
                subfolder = subfolders.pop()
                opened = os.open(subfolder, flags, dir_fd=top)
                try:
                    with os.scandir(opened) as entries:
                        found = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries]
                    for name, is_folder in found:
                        if is_folder:
                            if not os.access(name, os.R_OK | os.W_OK | os.X_OK, dir_fd=opened):
                                os.chmod(name, 0o700, dir_fd=opened, follow_symlinks=False)
                            moved = self.generate_name()
                            os.rename(name, moved, src_dir_fd=opened, dst_dir_fd=top)
                            subfolders.append(moved)
                        else:
                            os.remove(name, dir_fd=opened)
                finally:
                    os.close(opened)
                if subfolder != '.':
                    os.rmdir(subfolder, dir_fd=top)
        finally:
            os.close(top)

    @staticmethod
    def _unlock_folder(folder):
        """Give the owner of a folder full access to it, if the server cannot list or change it

        :param folder: Path of the folder
        :type folder: string
        """
        if not os.access(folder, os.R_OK | os.W_OK | os.X_OK):
            os.chmod(folder, os.stat(folder).st_mode | 0o700)

    @staticmethod
    def _is_regular_file(path):
        """Tell if there is a regular file at a path. A link is not one, even if it leads to a file.

        :param path: Path to look at
        :type path: string
        :return: Whether it is a regular file
        :rtype: bool
        """
        return os.path.isfile(path) and not os.path.islink(path)

    def _run_target_docker(self, env, ability, executor, build_command, build_dir):
        """Run docker container to build ability files

        :param env: Build environment settings
        :type env: dict
        :param ability: Ability to build code for
        :type ability: Ability
        :param executor: Executor to build code for
        :type executor: Executor
        :param build_command: Command to run on docker container
        :type build_command: string
        :param build_dir: Folder of the build
        :type build_dir: string
        :return: Exit code of the build
        :rtype: int
        """
        container = self.docker_client.containers.create(image=self.build_envs[executor.language].short_id,
                                                         command=build_command,
                                                         working_dir=env['workdir'],
                                                         user=os.getuid(),
                                                         volumes={os.path.abspath(build_dir):
                                                                  dict(bind=env['workdir'], mode='rw')},
                                                         labels=self._get_container_label(), detach=True)
        try:
            container.start()
            exit_information = container.wait(timeout=self.build_time_limit)
            if exit_information['StatusCode'] > 128:
                raise RuntimeError('exit code {}, as after a kill'.format(exit_information['StatusCode']))
        except Exception as e:
            self.log.error('The build for ability %s failed or took longer than %s seconds: %s', ability.ability_id,
                           self.build_time_limit, e)
            raise
        finally:
            self._remove_container(container)
        self.log.debug('Container for %s (%s/%s) ran for ability ID %s: %s', executor.language, executor.platform,
                       executor.name, ability.ability_id, exit_information)
        return exit_information['StatusCode']

    def _get_container_label(self):
        """Get the label that all containers of this installation carry

        :return: Name and value of the label
        :rtype: dict
        """
        return {self.CONTAINER_LABEL: os.path.realpath(self.build_directory)}

    def _remove_old_containers(self):
        """Stop and remove containers of this installation that an earlier run left behind"""
        try:
            containers = [container for container in self.docker_client.containers.list(all=True, sparse=True)
                          if self._is_own_container(container)]
        except Exception as e:
            self.log.warning('Could not look for containers of an earlier run: %s', e)
            return
        for container in containers:
            self.log.info('Removing container %s of an earlier run', container.short_id)
            self._remove_container(container)

    def _is_own_container(self, container):
        """Tell if a container belongs to this installation. Those of older versions have no label, but they use the
        folder that the build folder had for each environment.

        :param container: Container to look at
        :type container: Container
        :return: Whether it is one of this installation
        :rtype: bool
        """
        if self._get_container_label().items() <= (container.attrs.get('Labels') or {}).items():
            return True
        old_folders = {(os.path.join(os.path.realpath(self.build_directory), language), env['workdir'])
                       for language, env in self.get_config(prop='enabled', name='build').items()}
        # Docker Desktop puts /host_mnt in front of the folders of the host
        return any((os.path.realpath((mount.get('Source') or '').removeprefix('/host_mnt')), mount.get('Destination'))
                   in old_folders for mount in container.attrs.get('Mounts') or [])

    def _remove_container(self, container):
        """Stop and remove a container and its unnamed volumes

        If that fails no other build is affected, and the next start tries again.

        :param container: Container to remove
        :type container: Container
        """
        try:
            container.remove(force=True, v=True)
        except Exception as e:
            self.log.warning('Could not remove container %s, please remove it: %s', container.short_id, e)

    def _check_errors(self, language, build_dir):
        """Check for errors which occurred during the build

        :param language: Language to check errors for
        :type language: string
        :param build_dir: Folder of the build
        :type build_dir: string
        """
        error_log = os.path.join(build_dir, self.error_file)
        if self._is_regular_file(error_log):
            if language == 'csharp':
                with open(error_log) as f:
                    log_data = json.load(f)

                errors = log_data['runs'][0]['results']
                for error in errors:
                    location_data = ''
                    locations = error.get('locations', [])
                    if locations:
                        region = locations[0]['resultFile']['region']
                        location_data = '{}({},{},{},{}): '.format(locations[0]['resultFile']['uri'],
                                                                   region.get('startLine'), region.get('startColumn'),
                                                                   region.get('endLine'), region.get('endColumn'))
                    self.log.debug('%s%s %s: %s', location_data, error.get('level').capitalize(), error.get('ruleId'),
                                   error.get('message'))
            elif language.startswith('c_'):
                with open(error_log) as f:
                    for line in f:
                        self.log.debug(line.rstrip())
            elif language.startswith('cpp_'):
                with open(error_log) as f:
                    for line in f:
                        self.log.debug(line.rstrip())
            elif language.startswith('go_'):
                with open(error_log) as f:
                    for line in f:
                        self.log.debug(line.rstrip())

    def _replace_build_vars(self, env, executor):
        """Replace template arguments in build command

        :param env: Build environment settings
        :type env: dict
        :param executor: Executor to create command for
        :type executor: Executor
        :return: Created command string
        :rtype: string
        """
        build_file = '{}.{}'.format(self.build_file, env['extension']) if env.get('extension') else self.build_file
        build_command = env['build_command'].replace('#{code}', build_file)
        build_command = build_command.replace('#{build_target}', executor.build_target)
        build_command = self._replace_build_payload_vars(executor, build_command)
        return build_command

    def _replace_build_payload_vars(self, executor, build_command):
        """Replace reference arguments in build command

        :param executor: Executor to replace references for
        :type executor: Executor
        :param build_command: Build command
        :type build_command: str
        :return: Command string with replaced references
        :rtype: string
        """
        if executor.language == 'csharp':
            references = self._get_csharp_references(executor)
            reference_cmd = ' -r:{}'.format(','.join(references)) if references else ''
            build_command = build_command.replace(' #{references}', reference_cmd)
        elif executor.language.startswith('go_'):
            modules = self._get_go_modules(executor)
            module_cmds = ['tar -xf {} && go mod init */*/*'.format(m) for m in modules]
            module_cmd = '{}; '.format('; '.join(module_cmds)) if module_cmds else ''
            build_command = build_command.replace('#{modules} ', module_cmd)

        return build_command

    def _get_build_payloads(self, executor):
        """Get additional payloads required for building

        :param executor: Executor to get build payloads for
        :type executor: Executor
        :return: Required references and modules
        :rtype: List[str]
        """
        return self._get_csharp_references(executor) + self._get_go_modules(executor)

    @staticmethod
    def _get_csharp_references(executor):
        """Get C# DLL references. After a build the program is in the payloads too, and it can also be a DLL.

        :param executor: Executor to get references for
        :type executor: Executor
        :return: C# DLLs
        :rtype: List[str]
        """
        if executor.language != 'csharp':
            return []
        return [p for p in executor.payloads if p.endswith('.dll') and p != executor.build_target]

    def _get_go_modules(self, executor):
        """Get Golang modules. After a build they are no longer in the payloads, but in a note. Modules in the payloads take
        their place.

        :param executor: Executor to get modules for
        :type executor: Executor
        :return: Golang modules
        :rtype: List[str]
        """
        if not executor.language.startswith('go_'):
            return []
        noted = str(executor.additional_info.get(self.MODULES_NOTE) or '')
        return [p for p in executor.payloads if '.tar' in p and p != executor.build_target] or \
            (noted.split(',') if noted else [])
