"""
Helpers to start the agent as a subprocess and talk to it like haproxy does.

The agent is always started with a temporary working directory, so that the
tests never write into the repository and the agent can not depend on a
writable working directory.
"""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
BUILTINS = ROOT / "buildins"


def builtins_are_installed() -> bool:
    """
    The buildin checks come from a submodule, so they can be missing
    """
    return (BUILTINS / "check_ram.py").is_file() and (BUILTINS / "check_load.py").is_file()

CONFIG_TEMPLATE = """
[server]
host = 127.0.0.1
port = {port}

[check.general]
max_weight = 100
min_weight = 0
{general}

[check.load]
weight = 100
min_weight = 1
max_weight = 100
degrading_threshold = 50
degraded_weight = 50
high_load_degraded_threshold = 80
high_load_degraded_weight = 20
fully_degraded_threshold = 120

[check.ram]
weight = 100
min_weight = 0
degrading_threshold = 30
degraded_weight = 50
fully_degraded_threshold = 5
"""


def free_port() -> int:
    """
    An unused port on the loopback interface
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def write_config(directory: Path, general: str = "", port: int = 0) -> Path:
    """
    Writes a config file and returns its path. A port of 0 means "not
    configured", the agent then has to take the port of the command line.
    """
    body = CONFIG_TEMPLATE.format(port=port, general=general)
    path = directory / "agent.ini"
    path.write_text(body, encoding="utf-8")
    return path


class Agent:
    """
    A running agent, used as a context manager
    """

    def __init__(self, module_path, config_path, workdir, port=None, extra_args=None):
        self.port = port if port else free_port()
        self.module_path = str(module_path)
        self.config_path = str(config_path)
        self.workdir = str(workdir)
        self.extra_args = extra_args or []
        self.process = None

    def start(self, wait_seconds=10.0):
        env = dict(os.environ)
        env.setdefault("LOG_LEVEL", "DEBUG")
        self.process = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "agent.py"),
                "-p",
                str(self.port),
                "-c",
                self.config_path,
                *self.extra_args,
                self.module_path,
            ],
            cwd=self.workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            text=True,
        )
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if self.process.poll() is not None:
                return False
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                    return True
            except OSError:
                time.sleep(0.1)
        return False

    def ask(self, timeout=10.0):
        """
        One agent-check, exactly like haproxy does it
        """
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as s:
            return s.recv(102).decode("utf-8").strip()

    def output(self):
        self.process.kill()
        self.process.wait(timeout=5)
        output = self.process.stdout.read()
        self.process.stdout.close()
        return output

    def stop_and_read(self, timeout=5.0):
        """
        Stops the agent, if it still runs, and returns everything it wrote
        """
        if self.process.poll() is None:
            self.process.kill()
        try:
            self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:  # pragma: no cover - a stuck child
            pass
        output = self.process.stdout.read()
        self.process.stdout.close()
        return output

    def wait_for_exit(self, timeout=10.0):
        """
        True when the agent exited on its own, False when it still serves. Never
        waits for a healthy server, that one runs until it is stopped.
        """
        try:
            self.process.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False

    def terminate(self):
        """
        Kills the agent and closes its output
        """
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=5)
        if self.process and self.process.stdout:
            self.process.stdout.close()

    def __enter__(self):
        if not self.start():
            output = self.output()
            raise RuntimeError(f"the agent did not start:\n{output}")
        return self

    def __exit__(self, *_):
        self.terminate()
        return False
