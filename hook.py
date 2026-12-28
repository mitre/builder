from plugins.builder.app.build_svc import BuildService
from app.objects.secondclass.c_executor import Executor
from app.utility.base_world import BaseWorld
from plugins.builder.app.builder_gui import BuilderGUI

name = 'builder'
description = 'Dynamically compile ability code via docker containers'
address = None
access = BaseWorld.Access.RED


async def enable(services):
    """Read the build environments, clear away earlier builds, download the Docker images and add the route of the page.

    :param services: services of Caldera by name
    """
    environments = BaseWorld.strip_yml('plugins/builder/conf/environments.yml')[0]
    BaseWorld.apply_config('build', environments)
    build_svc = BuildService(services)
    await build_svc.stage_enabled_dockers()

    builder_gui = BuilderGUI(services, environments['enabled'])
    app = services.get('app_svc').application
    app.router.add_route('GET', '/api/v2/plugins/builder/environment', builder_gui.get_environments)


async def expansion(services):
    """Let Caldera build the code of an ability whenever it plans a step, and read what earlier runs have built. Called when all plugins are enabled.

    :param services: services of Caldera by name; build_svc is used
    """
    build_svc = services.get('build_svc')
    # An ability can get another language while the server runs
    for language in BaseWorld.get_config(prop='enabled', name='build'):
        Executor.HOOKS[language] = build_svc.generate_ability_execution_method
    await build_svc.initialize_code_hook_functions()
