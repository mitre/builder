import logging

from aiohttp import web

from app.service.auth_svc import for_all_public_methods, check_authorization
from app.utility.base_world import BaseWorld


@for_all_public_methods(check_authorization)
class BuilderGUI(BaseWorld):
    """The route of the Builder page. The decorator checks the login for each public method."""

    def __init__(self, services, envs):
        """Keep what the route answers with.

        :param services: services of Caldera by name; auth_svc and data_svc are used
        :param envs: the enabled build environments, with their settings by language
        """
        self.auth_svc = services.get('auth_svc')
        self.data_svc = services.get('data_svc')
        self.envs = envs

        self.log = logging.getLogger('builder_gui')

    async def get_environments(self, request):
        # Return a json response of environments
        return web.json_response(self.envs)
