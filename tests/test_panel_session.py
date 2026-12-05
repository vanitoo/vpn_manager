import asyncio
import unittest
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer

from app.remnawave import RemnawaveClient, panel_http_session


class PanelSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_pool_lifetime_and_per_request_credentials(self):
        requests = []

        async def handler(request):
            requests.append((request.transport, request.headers['Authorization'], request.headers.get('Cookie')))
            response = web.json_response({'response': []})
            response.set_cookie('server_cookie', 'value')
            return response

        app = web.Application()
        app.router.add_get('/api/nodes', handler)
        async with TestServer(app) as server:
            async def fetch(token):
                settings = SimpleNamespace(remnawave_base_url=str(server.make_url('')).rstrip('/'),
                                           remnawave_api_token=token, remnawave_nginx_auth_enabled=False)
                await RemnawaveClient(settings)._request('GET', '/api/nodes')

            async with panel_http_session() as pool:
                await fetch('first')
                await asyncio.create_task(fetch('second'))
                self.assertIs(requests[0][0], requests[1][0])
                self.assertEqual([r[1:] for r in requests], [('Bearer first', None), ('Bearer second', None)])
                self.assertFalse(pool.closed)
            self.assertTrue(pool.closed)
            await fetch('standalone')
            self.assertIsNot(requests[-1][0], requests[0][0])
