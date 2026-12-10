"""CLI tests against a fake Microsoft Graph server on localhost.

Run with: python -m unittest discover -s tests
"""

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from odman.cli import main as cli
from odman.core.auth import OneDriveAuth

CREDENTIALS = {
    "ONEDRIVE_CLIENT_ID": "client",
    "ONEDRIVE_TENANT_ID": "tenant",
    "ONEDRIVE_CLIENT_SECRET": "secret",
}


class FakeGraph(ThreadingHTTPServer):
    """Records each request and accepts it, or rejects file uploads with a 404."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), FakeGraphHandler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.requests = []
        self.reject_uploads = False


class FakeGraphHandler(BaseHTTPRequestHandler):
    def _handle(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.requests.append((self.command, self.path))

        if self.path.endswith("/children"):
            status = 200 if self.command == "GET" else 201
            body = {"value": []}
        elif self.server.reject_uploads:
            status, body = 404, {"error": {"code": "itemNotFound"}}
        elif self.path.endswith("/createUploadSession"):
            status, body = 200, {"uploadUrl": f"{self.server.url}/session"}
        else:
            status, body = 201, {}

        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_PUT = _handle

    def log_message(self, *args):
        pass


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph()
        threading.Thread(target=self.graph.serve_forever, daemon=True).start()
        self.addCleanup(self.graph.server_close)
        self.addCleanup(self.graph.shutdown)

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        for patcher in (
            mock.patch("odman.core.client.GRAPH_API_ENDPOINT", self.graph.url),
            mock.patch.object(OneDriveAuth, "get_access_token", return_value="token"),
            # The pre-flight check opens a connection to the real Graph host.
            mock.patch("odman.cli.main.socket.create_connection"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def local_file(self, size=5):
        path = os.path.join(self.tmp.name, "build.tar.gz")
        with open(path, "wb") as f:
            f.write(b"x" * size)
        return path

    def run_odman(self, *argv, **env):
        """Run the CLI with only the given ONEDRIVE_* target; return its exit code."""
        clean = {k: v for k, v in os.environ.items() if not k.startswith("ONEDRIVE_")}
        with (
            mock.patch.dict(os.environ, {**clean, **CREDENTIALS, **env}, clear=True),
            mock.patch("sys.argv", ["odman", *argv]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            try:
                cli.main()
            except SystemExit as e:
                return e.code or 0
        return 0


class TargetDriveTests(CliTestCase):
    def test_upload_targets_the_drive_when_only_drive_id_is_set(self):
        code = self.run_odman(
            "upload", self.local_file(), "-r", "Builds/HR", ONEDRIVE_DRIVE_ID="b!abc"
        )

        self.assertEqual(code, 0)
        self.assertEqual(
            self.graph.requests,
            [
                ("POST", "/drives/b!abc/root/children"),
                ("POST", "/drives/b!abc/root:/Builds:/children"),
                ("PUT", "/drives/b!abc/root:/Builds/HR/build.tar.gz:/content"),
            ],
        )

    def test_large_upload_targets_the_drive(self):
        code = self.run_odman(
            "upload", self.local_file(5 * 1024 * 1024), ONEDRIVE_DRIVE_ID="b!abc"
        )

        self.assertEqual(code, 0)
        self.assertEqual(
            self.graph.requests,
            [
                ("POST", "/drives/b!abc/root:/build.tar.gz:/createUploadSession"),
                ("PUT", "/session"),
            ],
        )

    def test_list_targets_the_drive(self):
        code = self.run_odman("list", "Builds", ONEDRIVE_DRIVE_ID="b!abc")

        self.assertEqual(code, 0)
        self.assertEqual(
            self.graph.requests, [("GET", "/drives/b!abc/root:/Builds:/children")]
        )

    def test_drive_id_wins_over_user_id(self):
        self.run_odman(
            "list", ONEDRIVE_DRIVE_ID="b!abc", ONEDRIVE_USER_ID="me@example.com"
        )

        self.assertEqual(self.graph.requests, [("GET", "/drives/b!abc/root/children")])

    def test_empty_drive_id_falls_back_to_the_user_drive(self):
        # An unset GitHub Actions secret or variable arrives as an empty string.
        self.run_odman("list", ONEDRIVE_DRIVE_ID="", ONEDRIVE_USER_ID="me@example.com")

        self.assertEqual(
            self.graph.requests, [("GET", "/users/me@example.com/drive/root/children")]
        )

    def test_fails_before_any_request_when_no_target_is_set(self):
        code = self.run_odman("list")

        self.assertEqual(code, 1)
        self.assertEqual(self.graph.requests, [])


class UploadExitCodeTests(CliTestCase):
    def test_rejected_upload_exits_non_zero(self):
        self.graph.reject_uploads = True

        code = self.run_odman(
            "upload", self.local_file(), ONEDRIVE_USER_ID="me@example.com"
        )

        self.assertEqual(code, 1)

    def test_rejected_large_upload_exits_non_zero(self):
        self.graph.reject_uploads = True

        code = self.run_odman(
            "upload",
            self.local_file(5 * 1024 * 1024),
            ONEDRIVE_USER_ID="me@example.com",
        )

        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
