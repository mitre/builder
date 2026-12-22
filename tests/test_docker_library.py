"""Test that the installed Docker library can talk to a Docker daemon.

The library needs other libraries that are not pinned, and a new version of one of them can break it. A small
server on a socket stands in for the daemon, so no Docker is needed.
"""
import json
import os
import socketserver
import tempfile
import threading
from http.server import BaseHTTPRequestHandler

import docker


class FakeDaemon(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({'Version': '28.0.1', 'ApiVersion': '1.44', 'MinAPIVersion': '1.24'}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def address_string(self):
        return 'socket'

    def log_message(self, *args):
        pass


def test_docker_library_reaches_a_daemon(monkeypatch):
    # The path of a socket has to be short, so this does not use tmp_path
    with tempfile.TemporaryDirectory(dir='/tmp') as folder:
        path = os.path.join(folder, 'docker.sock')
        with socketserver.ThreadingUnixStreamServer(path, FakeDaemon) as server:
            server.daemon_threads = True
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                monkeypatch.setenv('DOCKER_HOST', 'unix://' + path)
                client = docker.from_env()
                assert client.version()['Version'] == '28.0.1'
                client.close()
            finally:
                server.shutdown()
