"""
Tests for a third party check module, installed the way such a module advertises
itself: cloned into its own directory and symlinked into the check directory of
the agent. The agent has to be able to use it and it has to refuse a link that
points into a directory nobody trusted.
"""

import http.server
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from harness import FIXTURES, Agent, free_port, write_config

# what the fake nextcloud answers, a 503 is its maintenance state
STATE = {"status": "503"}

# the module itself is written with this content, it has to work with the plain
# standard library so that the test does not need any requirement installed
THIRD_PARTY_MODULE = '''
"""
A check that weighs a nextcloud instance, the agent takes the int as its weight
"""

import os
import urllib.error
import urllib.request


def check() -> int:
    """
    0 for an instance in maintenance, 100 for one that serves
    """
    token = os.environ.get("NC_TOKEN")
    url = os.environ.get("NC_URL")
    if not token or not url:
        raise ValueError("NC_TOKEN and NC_URL are required")

    request = urllib.request.Request(url, headers={"NC-token": token})
    try:
        with urllib.request.urlopen(request, timeout=5) as answer:
            return 100 if 200 <= answer.status < 300 else 0
    except urllib.error.HTTPError as error:
        # a 5xx is the instance telling us that it does not serve anybody
        return 0 if error.code >= 500 else 100
    except OSError:
        # we do not know what is up, haproxy should notice that by itself
        return 1
'''


class FakeNextcloud(http.server.BaseHTTPRequestHandler):
    """
    The api of a nextcloud instance, answering with the state of the test
    """

    def do_GET(self):  # noqa: N802 - the name comes from the base class
        self.send_response(int(STATE["status"]))
        self.end_headers()

    def log_message(self, format, *args):  # noqa: A002, W0221 - base class signature
        pass


class ThirdPartyCheckModuleTest(unittest.TestCase):
    """
    A check module outside the check directory, linked into it
    """

    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp(prefix="haproxy-agent-third-party-"))
        self.addCleanup(shutil.rmtree, self.workdir, ignore_errors=True)

        # the directory the module was cloned into
        self.install_directory = self.workdir / "haproxy-nextcloud-check"
        self.install_directory.mkdir()
        (self.install_directory / "nextcloud_check.py").write_text(
            THIRD_PARTY_MODULE, encoding="utf-8"
        )

        # the directory that is given to the agent on the command line
        self.checks = self.workdir / "checks"
        self.checks.mkdir()
        for name in ("check_ram.py", "check_load.py"):
            shutil.copy(FIXTURES / "healthy" / name, self.checks / name)

        # this is the installation the module READMEs describe
        os.symlink(
            self.install_directory / "nextcloud_check.py",
            self.checks / "nextcloud_check.py",
        )

        self.server = self.start_server()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        STATE["status"] = "503"

        # the agent copies the environment of the test, this is how the module
        # finds its instance (an EnvironmentFile in a real installation)
        environment = {
            "NC_TOKEN": "a-token",
            "NC_URL": f"http://127.0.0.1:{self.server.server_address[1]}",
        }
        for key, value in environment.items():
            previous = os.environ.get(key)
            os.environ[key] = value
            self.addCleanup(restore, key, previous)

    def start_server(self) -> http.server.HTTPServer:
        """
        The nextcloud the check module talks to, on a port of its own
        """
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeNextcloud)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server

    def run_agent(self, general: str = "") -> Agent:
        """
        The agent with all three checks configured
        """
        port = free_port()
        config = write_config(
            self.workdir,
            general=(
                f"check_modules = check_ram, check_load, nextcloud_check\n{general}"
            ),
            port=port,
        )
        instance = Agent(self.checks, config, workdir=str(self.workdir), port=port)
        self.addCleanup(instance.terminate)
        return instance

    def test_a_link_into_a_trusted_directory_drains_the_instance(self):
        # the maintenance state of the instance has to reach haproxy as a weight
        # of 0, that is the whole reason such a module is installed
        STATE["status"] = "503"
        instance = self.run_agent(
            general=f"allowed_check_directories = {self.install_directory}\n",
        )
        self.assertTrue(instance.start(), "the agent did not come up")
        self.assertEqual(instance.ask(), "0%")

    def test_a_link_into_a_trusted_directory_keeps_a_serving_instance(self):
        STATE["status"] = "200"
        instance = self.run_agent(
            general=f"allowed_check_directories = {self.install_directory}\n",
        )
        self.assertTrue(instance.start(), "the agent did not come up")
        self.assertEqual(instance.ask(), "100%")

    def test_a_link_into_an_untrusted_directory_stops_the_agent(self):
        # the containment rule stays: an undeclared symlink is no check, and the
        # agent does not weigh as if the operator had never asked for one
        instance = self.run_agent()
        self.assertFalse(instance.start(), "the agent started with an unusable check")
        output = instance.stop_and_read()
        self.assertIn("is not inside the check directory", output)
        self.assertIn("nextcloud_check", output)

    def test_a_link_into_an_untrusted_directory_degrades_when_relaxed(self):
        # the tolerant mode keeps the agent running, but the unusable check is
        # never worth 100, it degrades to the fallback weight of its own config
        instance = self.run_agent(
            general="strict_check_modules = 0\nfallback_weight = 3\n",
        )
        self.assertTrue(instance.start(), "the agent did not come up")
        self.assertEqual(instance.ask(), "3%")


def restore(key: str, value) -> None:
    """
    Put an environment variable back the way it was
    """
    if value is None:
        os.environ.pop(key, None)
    else:
        os.environ[key] = value


if __name__ == "__main__":
    unittest.main()
