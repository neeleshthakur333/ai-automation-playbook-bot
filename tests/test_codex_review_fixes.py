import contextlib
import importlib.util
import io
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import claim_check  # noqa: E402
import discover_topics  # noqa: E402

WITH_SERVER = ROOT / "skills" / "webapp-testing" / "scripts" / "with_server.py"
spec = importlib.util.spec_from_file_location("with_server", WITH_SERVER)
with_server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(with_server)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def is_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


PUBLIC_REPO = {
    "full_name": "owner/tool",
    "html_url": "https://github.com/owner/tool",
    "stargazers_count": 1200,
    "license": {"spdx_id": "MIT"},
    "archived": False,
    "private": False,
    "visibility": "public",
}


class PrivateRepoTests(unittest.TestCase):
    draft = "This is an open-source public repo. https://github.com/owner/tool"

    def test_private_repo_blocks_even_when_token_can_read_it(self):
        private = dict(PUBLIC_REPO, private=True, visibility="private")
        for flags in (private, dict(private, visibility=None), dict(PUBLIC_REPO, visibility="internal")):
            rep = claim_check.check(self.draft, fetch=lambda p, timeout=20: (flags, None))
            self.assertEqual(rep["verdict"], "block")
            self.assertEqual(rep["claims"][0]["status"], "unverified")
            self.assertEqual(rep["claims"][0]["action"], "block")
            self.assertEqual(rep["claims"][0]["detail"], "repository is not public")

    def test_known_private_repo_also_blocks(self):
        private = dict(PUBLIC_REPO, private=True)
        rep = claim_check.check(self.draft, known_repos={"owner/tool": private})
        self.assertEqual(rep["verdict"], "block")

    def test_public_repo_passes(self):
        rep = claim_check.check(self.draft, fetch=lambda p, timeout=20: (PUBLIC_REPO, None))
        self.assertEqual(rep["verdict"], "pass")

    def test_private_repo_cli_exits_blocked(self):
        private = dict(PUBLIC_REPO, private=True)
        with tempfile.TemporaryDirectory() as d:
            draft = Path(d) / "draft.txt"
            draft.write_text(self.draft)
            original = claim_check.check
            with mock.patch.object(
                claim_check, "check",
                side_effect=lambda *a, **kw: original(*a, fetch=lambda p, timeout=20: (private, None), **kw),
            ), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(claim_check.main(["--draft", str(draft)]), 2)


class DiscoveryPathTests(unittest.TestCase):
    def test_relative_x_posts_reaches_subprocess_in_temp_directory(self):
        previous = os.getcwd()
        real_run = subprocess.run
        with tempfile.TemporaryDirectory() as d:
            envelope = {"schema": "last30days-x-posts/1", "topic": "AI automation", "calls": []}
            path = Path(d) / "x.json"
            path.write_text(json.dumps(envelope))
            engine = Path(d) / "engine.py"
            engine.write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                "results = []\n"
                "if '--x-posts' in sys.argv:\n"
                "    p = Path(sys.argv[sys.argv.index('--x-posts') + 1])\n"
                "    json.loads(p.read_text())\n"
                "    results.append({'source': 'x', 'title': 'loaded', 'url': 'https://example.com/x'})\n"
                "seen = {'path': str(p) if results else None}\n"
                "print(json.dumps({'results': results, 'source_status': seen}))\n"
            )
            seen = []

            def record(cmd, **kwargs):
                proc = real_run(cmd, **kwargs)
                if "--x-posts" in cmd:
                    seen.append((cmd[cmd.index("--x-posts") + 1], proc.returncode, kwargs["cwd"]))
                return proc

            try:
                os.chdir(d)
                with mock.patch.object(discover_topics, "ENGINE", engine), \
                     mock.patch.object(discover_topics.subprocess, "run", side_effect=record), \
                     mock.patch.object(discover_topics, "reddit_rss", return_value=([], "ok", None)), \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    results, status, err = discover_topics.run_engine("AI automation", x_posts="x.json")
                    self.assertIsNone(err)
                    self.assertEqual(len(results), 1)
                    self.assertEqual(discover_topics.main(["--x-posts", "x.json", "--dry-run"]), 0)
                    results, _, err = discover_topics.run_engine("AI automation", x_posts=path)
                    self.assertIsNone(err)
                    self.assertEqual(len(results), 1)
            finally:
                os.chdir(previous)
            self.assertEqual(len(seen), 3)
            for forwarded, code, cwd in seen:
                self.assertEqual(forwarded, os.path.abspath(path))
                self.assertEqual(code, 0)
                self.assertNotEqual(Path(cwd), Path(d))


@unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
class ServerCleanupTests(unittest.TestCase):
    def setUp(self):
        self.port = free_port()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def server_command(self, port=None):
        port = port or self.port
        # The trailing command prevents the shell from exec'ing the server directly.
        return f"{shlex.quote(sys.executable)} -m http.server {port} --bind 127.0.0.1; true"

    def check_command(self, code=0):
        script = (
            "import socket, sys\n"
            f"socket.create_connection(('127.0.0.1', {self.port}), timeout=1).close()\n"
            f"sys.exit({code})\n"
        )
        return [sys.executable, "-c", script]

    def helper(self, code=0, server=None):
        return [sys.executable, str(WITH_SERVER), "--server", server or self.server_command(),
                "--port", str(self.port), "--timeout", "10", "--", *self.check_command(code)]

    def test_http_server_port_closed_after_success_and_failure(self):
        for code in (0, 3):
            with self.subTest(code=code):
                start = time.monotonic()
                proc = subprocess.run(self.helper(code), cwd=self.tmp.name, capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
                self.assertIn("Running:", proc.stdout)
                self.assertFalse(is_open(self.port))
                self.assertLess(time.monotonic() - start, 5)

    def test_sigterm_to_helper_and_smoke_stops_server(self):
        ready = Path(self.tmp.name) / "ready"
        sleeper = [
            sys.executable, "-c",
            f"from pathlib import Path; import time; Path({str(ready)!r}).write_text('ready'); time.sleep(60)",
        ]
        helper = [sys.executable, str(WITH_SERVER), "--server", self.server_command(),
                  "--port", str(self.port), "--", *sleeper]
        smoke_wrapper = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
            "import smoke_webapp as s\n"
            f"cmd = {helper!r}\n"
            "sys.exit(s.run_with_server(cmd))\n"
        )
        for command in (helper, [sys.executable, "-c", smoke_wrapper]):
            with self.subTest(command=command[1]):
                ready.unlink(missing_ok=True)
                proc = subprocess.Popen(command, cwd=self.tmp.name, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    deadline = time.monotonic() + 10
                    while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(ready.exists())
                    self.assertTrue(is_open(self.port))
                    proc.send_signal(signal.SIGTERM)
                    out, err = proc.communicate(timeout=15)
                    self.assertEqual(proc.returncode, 128 + signal.SIGTERM, out + err)
                    self.assertFalse(is_open(self.port))
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()

    def test_escalates_to_sigkill_when_child_ignores_sigterm(self):
        stubborn = (
            "import signal, http.server\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"http.server.ThreadingHTTPServer(('127.0.0.1', {self.port}), http.server.BaseHTTPRequestHandler).serve_forever()\n"
        )
        for background in (False, True):
            with self.subTest(background=background):
                command = f"{shlex.quote(sys.executable)} -c {shlex.quote(stubborn)}"
                command += " &" if background else "; true"
                proc = subprocess.Popen(command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        start_new_session=True)
                try:
                    self.assertTrue(with_server.is_server_ready(self.port, timeout=10))
                    with_server.stop_server(proc, timeout=0.3)
                    self.assertFalse(is_open(self.port))
                    self.assertFalse(with_server.group_alive(proc.pid))
                finally:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()

    def test_multiple_servers_cleaned_up_if_later_server_fails(self):
        missing = free_port()
        command = [sys.executable, str(WITH_SERVER),
                   "--server", self.server_command(), "--port", str(self.port),
                   "--server", "true", "--port", str(missing),
                   "--timeout", "1", "--", sys.executable, "-c", "pass"]
        proc = subprocess.run(command, cwd=self.tmp.name, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(f"Server ready on port {self.port}", proc.stdout)
        self.assertIn(f"Server failed to start on port {missing}", proc.stderr)
        self.assertFalse(is_open(self.port))


if __name__ == "__main__":
    unittest.main()
