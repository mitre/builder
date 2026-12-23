import contextlib
import os
import shutil
import json
import logging

import docker

from app.utility.base_service import BaseService


class BuildService(BaseService):

    # Every container carries this label. Its value is the build folder, so each installation finds only its own.
    CONTAINER_LABEL = 'caldera.builder.build_directory'

    def __init__(self, services):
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

        logging.getLogger('docker').setLevel(logging.WARNING)
        self.urllib3_log_level = logging.WARNING
        self.urllib3_log_level_orig = logging.getLogger('urllib3').getEffectiveLevel()
        self.docker_client = self._create_docker_client()

    async def initialize_code_hook_functions(self):
        """Start dynamic code compilation for abilities"""
        for ability in await self.data_svc.locate('abilities'):
            for executor in ability.executors:
                if executor.code and executor.language:
                    executor.HOOKS[executor.language] = self.generate_ability_execution_method

    async def generate_ability_execution_method(self, ability, executor):
        """Set command and payloads for an Ability

        :param ability: Ability to set command and payloads for
        :type ability: Ability
        :param executor: Executor to set command and payloads for
        :type executor: Executor
        """
        if not executor.additional_info.get('built'):
            problem = self._find_folder_problem()
            if problem:
                self.log.error('Not building ability %s. %s', ability.ability_id, problem)
                return
            await self._build_executor(ability, executor)

            for module in self._get_go_modules(executor):
                executor.payloads.remove(module)

            if not executor.command:
                executor.command = self._build_command_block_syntax(payload=executor.build_target)
            if executor.build_target not in executor.payloads:
                executor.payloads.append(executor.build_target)

    async def stage_enabled_dockers(self):
        """Clear away what an earlier run left behind and start downloading docker images"""
        self._set_urllib3_logging()
        self._remove_old_containers()
        self._prepare_folders()
        await self._download_docker_images()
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
        client = docker.from_env()
        self._unset_urllib3_logging()
        return client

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
        env = self.get_config(prop='enabled', name='build').get(executor.language)
        if not env:
            if not executor.additional_info.get('build_error'):
                executor.additional_info['build_error'] = True
                self.log.debug('Error building ability %s: environment "%s" not configured', ability.ability_id,
                               executor.language)
            return

        self._set_urllib3_logging()
        await self._build_executor_with_docker(env, ability, executor)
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
            self._run_target_docker(env, ability, executor, self._replace_build_vars(env, executor), build_dir)
            self._check_errors(executor.language, build_dir)
            self._stage_payload(build_dir, executor.build_target)
        finally:
            self._remove_build_directory(build_dir)
        executor.additional_info['built'] = True
        executor.additional_info['build_error'] = False

    @staticmethod
    def _build_command_block_syntax(payload):
        """Creates the command to run for a given payload

        :param payload: Payload name
        :type payload: string
        :return: Agent command to run
        :rtype: string
        """
        return '.\\{}'.format(payload)

    async def _download_docker_images(self):
        """Download required docker images"""
        for language, language_data in self.get_config(prop='enabled', name='build').items():
            data = self.docker_client.images.list(name=language_data['docker'])
            if not data:
                self.log.info('Downloading docker image for builder plugin: %s', language_data['docker'])
                data = self.docker_client.images.pull(language_data['docker'])
            self.build_envs[language] = data[0] if isinstance(data, list) else data

    def _find_folder_problem(self):
        """Check that the server can work in the build and payloads folders

        :return: What is wrong and what to do about it, or None if both folders are fine
        :rtype: string
        """
        folders = [folder for folder in (self.build_directory, self.payloads_directory)
                   if not os.path.isdir(folder) or not os.access(folder, os.R_OK | os.W_OK | os.X_OK)]
        if folders:
            return 'The builder plugin needs folders that the user who runs Caldera can change. ' \
                   'To repair them: sudo chown -R {0} {1} && chmod u+rwx {1}'.format(os.getuid(), ' '.join(folders))

    def _prepare_folders(self):
        """Create the build and payloads folders if needed, and remove what an earlier run left in them"""
        for folder in (self.build_directory, self.payloads_directory):
            with contextlib.suppress(OSError):
                os.makedirs(folder, exist_ok=True)
        self._remove_payload_links()
        problem = self._find_folder_problem()
        if problem:
            self.log.error('Abilities are not built. %s', problem)
        else:
            for name in os.listdir(self.build_directory):
                # Older versions had one folder for each environment
                if name.startswith(self.build_prefix) or name in self.get_config(prop='enabled', name='build'):
                    self._remove_build_directory(os.path.join(self.build_directory, name))

    def _remove_payload_links(self):
        """Remove links from the payloads folder, because payloads have to be regular files

        If a link cannot be removed, the error keeps the plugin disabled, and Caldera does not use its payloads.
        """
        for root, folders, files in os.walk(self.payloads_directory):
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

    def _stage_payload(self, build_dir, payload):
        """Move Docker-built payload to Caldera payload directory

        Adds special rules:
        - Appends .exe to .donut files.
        - Only stages a regular file that is directly in the folder of the build.

        :param build_dir: Folder of the build
        :type build_dir: string
        :param payload: Payload name
        :param payload: string
        """
        if os.path.basename(payload) != payload or payload in ('', '.', '..'):
            self.log.warning('Build target %r is not a plain file name, not staging it', payload)
            return
        src = os.path.join(build_dir, payload)
        dst = os.path.join(self.payloads_directory, payload)
        if dst.endswith('.donut'):
            dst = '{}.exe'.format(dst)
        if os.path.lexists(dst):
            self._remove(dst)
        if self._is_regular_file(src):
            shutil.move(src=src, dst=dst)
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
            payload_name = payload
            if self.is_uuid4(payload):
                payload_name, _ = self.file_svc.get_payload_name_from_uuid(payload)
            _, src = await self.file_svc.find_file_path(payload_name, location='payloads')
            if not src or not self._is_regular_file(src):
                raise FileNotFoundError('No regular file found for reference {!r}'.format(payload))
            shutil.copy(src=src, dst=build_dir)

    def _remove_build_directory(self, build_dir):
        """Remove the folder of a build. If that fails no other build is affected, and the next start tries again.

        :param build_dir: Folder of the build
        :type build_dir: string
        """
        try:
            self._remove(build_dir)
        except OSError as e:
            self.log.warning('Could not remove %s, please remove it: %s', build_dir, e)

    def _remove(self, path):
        """Remove a file, a link or a folder with everything in it

        :param path: Path to remove
        :type path: string
        """
        if os.path.isdir(path) and not os.path.islink(path):
            self._empty_folder(path)
            os.rmdir(path)
        else:
            os.remove(path)

    def _empty_folder(self, folder):
        """Remove everything in a folder, read-only folders included. Links are removed, not followed.

        Folders inside other folders are moved up first, because their path can be too long to use.

        :param folder: Path of the folder to empty
        :type folder: string
        """
        self._unlock_folder(folder)
        subfolders = [folder]
        while subfolders:
            subfolder = subfolders.pop()
            for entry in list(os.scandir(subfolder)):
                if entry.is_dir(follow_symlinks=False):
                    self._unlock_folder(entry.path)
                    moved = os.path.join(folder, self.generate_name())
                    os.rename(entry.path, moved)
                    subfolders.append(moved)
                else:
                    os.remove(entry.path)
            if subfolder != folder:
                os.rmdir(subfolder)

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
        except Exception as e:
            self.log.error('The build for ability %s failed or took longer than %s seconds: %s', ability.ability_id,
                           self.build_time_limit, e)
            raise
        finally:
            self._remove_container(container)
        self.log.debug('Container for %s (%s/%s) ran for ability ID %s: %s', executor.language, executor.platform,
                       executor.name, ability.ability_id, exit_information)

    def _get_container_label(self):
        """Get the label that all containers of this installation carry

        :return: Name and value of the label
        :rtype: dict
        """
        return {self.CONTAINER_LABEL: os.path.realpath(self.build_directory)}

    def _remove_old_containers(self):
        """Stop and remove containers of this installation that an earlier run left behind"""
        label = ['{}={}'.format(name, value) for name, value in self._get_container_label().items()]
        try:
            containers = self.docker_client.containers.list(all=True, ignore_removed=True, filters=dict(label=label))
        except Exception as e:
            self.log.warning('Could not look for containers of an earlier run: %s', e)
            return
        for container in containers:
            self.log.info('Removing container %s of an earlier run', container.short_id)
            self._remove_container(container)

    def _remove_container(self, container):
        """Stop and remove a container. If that fails no other build is affected, and the next start tries again.

        :param container: Container to remove
        :type container: Container
        """
        try:
            container.remove(force=True)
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
        """Get C# DLL references

        :param executor: Executor to get references for
        :type executor: Executor
        :return: C# DLLs
        :rtype: List[str]
        """
        return [p for p in executor.payloads if p.endswith('.dll')] if executor.language == 'csharp' else []

    @staticmethod
    def _get_go_modules(executor):
        """Get Golang modules

        :param executor: Executor to get modules for
        :type executor: Executor
        :return: Golang modules
        :rtype: List[str]
        """
        return [p for p in executor.payloads if '.tar' in p] if executor.language.startswith('go_') else []
