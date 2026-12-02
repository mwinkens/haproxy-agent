"""
Resilience tests: whatever a check module, the configuration or the machine
does, haproxy has to get exactly one valid weight answer. A missing answer
makes haproxy mark the server completely down instead of degrading it.
"""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from harness import (
    BUILTINS,
    FIXTURES,
    ROOT,
    Agent,
    builtins_are_installed,
    free_port,
    write_config,
)


class AgentResilienceTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp(prefix="haproxy-agent-test-"))
        self.addCleanup(shutil.rmtree, self.workdir, ignore_errors=True)

    def run_agent(self, fixtures="healthy", general="", extra_args=None, module_path=None):
        port = free_port()
        config = write_config(self.workdir, general=general, port=port)
        agent = Agent(
            module_path if module_path else FIXTURES / fixtures,
            config,
            workdir=str(self.workdir),
            port=port,
            extra_args=extra_args,
        )
        self.addCleanup(agent.terminate)
        agent.start()
        return agent

    def test_a_healthy_machine_is_not_degraded(self):
        agent = self.run_agent()
        self.assertEqual(agent.ask(), "100%")

    def test_a_broken_check_answers_with_the_configured_fallback_weight(self):
        agent = self.run_agent("broken", general="fallback_weight = 7")
        self.assertEqual(agent.ask(), "7%")

    def test_a_broken_check_drains_the_instance_by_default(self):
        # the ram plugin returns a bare state instead of [message, state] and the
        # load plugin raises: both are unusable, but the answer has to be a weight
        agent = self.run_agent("broken")
        self.assertRegex(agent.ask(), r"^\d+%$")
        self.assertEqual(agent.ask(), "0%")

    def test_a_missing_config_section_uses_the_defaults(self):
        port = free_port()
        config = self.workdir / "minimal.ini"
        config.write_text(
            f"[server]\nhost = 127.0.0.1\nport = {port}\n\n"
            "[check.general]\ncheck_modules = check_ram, check_load\n",
            encoding="utf-8",
        )
        agent = Agent(FIXTURES / "healthy", config, workdir=str(self.workdir), port=port)
        self.addCleanup(agent.terminate)
        self.assertTrue(agent.start())
        self.assertEqual(agent.ask(), "100%")

    def test_a_hanging_check_is_stopped_by_the_check_timeout(self):
        started = time.time()
        agent = self.run_agent(
            "hanging", general="fallback_weight = 5\ncheck_timeout = 1"
        )
        self.assertEqual(agent.ask(), "5%")
        self.assertLess(time.time() - started, 10, "the agent waited for the hang")

    def test_a_hanging_check_does_not_block_the_other_checks(self):
        agent = self.run_agent("hanging", general="check_timeout = 1")
        answers = []
        started = time.time()

        def ask():
            with socket.create_connection(("127.0.0.1", agent.port), timeout=20) as s:
                answers.append(s.recv(102).decode("utf-8").strip())

        threads = [threading.Thread(target=ask) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)

        self.assertEqual(len(answers), 5, "the concurrent checks were serialized")
        self.assertEqual(set(answers), {"0%"}, "every check had to use the fallback")
        self.assertLess(
            time.time() - started, 10, "the 30s hanging check was waited for"
        )

    def test_a_module_without_a_usable_check_is_skipped(self):
        # the check of this module needs an argument, so the agent can not call
        # it. It is skipped at startup and must not influence the weight, the
        # the check with the broken contract degrades the instance on its own, the
        # healthy ram and load checks of the fixture can not lift it back up
        agent = self.run_agent(
            "bad_contract",
            general="strict_check_modules = 0\n"
            "fallback_weight = 7\n"
            "check_modules = check_ram, check_load, check_broken",
        )
        self.assertEqual(agent.ask(), "7%")
        self.assertIn("requires the argument", agent.output())

    def test_a_check_that_returns_garbage_uses_the_fallback_weight(self):
        # the contract can only be proven by calling it, so a module that returns
        # something else than an int is a failing check and degrades the instance
        agent = self.run_agent(
            "bad_custom",
            general="check_modules = check_ram, check_load, check_broken",
        )
        self.assertEqual(agent.ask(), "0%")

    def test_debug_logging_does_not_crash_a_check(self):
        # regression: the log messages used brace placeholders together with
        # keyword arguments, which raised a TypeError as soon as debug was on
        agent = self.run_agent(extra_args=["--log-level", "DEBUG"])
        self.assertEqual(agent.ask(), "100%")

    def test_the_command_line_port_wins_over_an_unconfigured_one(self):
        # an ini without a port is the normal case, the agent has to take the
        # port of the command line instead of refusing to start
        config = write_config(self.workdir, port=0)
        agent = Agent(FIXTURES / "healthy", config, workdir=str(self.workdir))
        self.addCleanup(agent.terminate)
        self.assertTrue(agent.start(), "the agent did not accept the -p port")
        self.assertEqual(agent.ask(), "100%")

    def test_the_buildin_checks_are_found_in_any_working_directory(self):
        # the buildin checks live next to the agent and not next to whatever
        # directory a systemd unit happens to start the agent from
        environment = dict(os.environ, PYTHONPATH=str(ROOT))
        result = subprocess.run(
            [sys.executable, "-c", "import agent; print(agent.CHECK_RAM_COPY_PATH)"],
            cwd=str(self.workdir),
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            Path(result.stdout.strip()), BUILTINS / "check_ram.py"
        )

    def test_a_missing_module_directory_does_not_crash_with_a_type_error(self):
        agent = self.run_agent(module_path=self.workdir / "does" / "not" / "exist")
        answer = None
        if agent.process.poll() is None:
            try:
                answer = agent.ask(timeout=5)
            except OSError:
                answer = None

        output = agent.stop_and_read()
        self.assertNotIn("TypeError", output)
        self.assertNotIn("Traceback (most recent call last)", output)

        if answer is not None:
            # the buildin submodule is checked out, so the agent found its checks
            # next to itself and answers a weight
            self.assertTrue(builtins_are_installed(), "an unexpected module problem")
            self.assertRegex(answer, r"^\d+%$")
        else:
            # without any check module the agent has to name the paths it searched
            # instead of failing with an exception
            self.assertNotEqual(agent.process.returncode, 0)
            self.assertIn(str(BUILTINS), output)
            self.assertIn("git submodule update --init", output)

    def test_an_unusable_config_exits_before_the_first_check(self):
        # a degrading_threshold on max_weight would divide by zero
        config = self.workdir / "broken.ini"
        config.write_text(
            "[server]\nhost = 127.0.0.1\n\n"
            "[check.general]\ncheck_modules = check_load\n\n"
            "[check.load]\nmax_weight = 100\ndegrading_threshold = 100\n"
            "weight = 100\nmin_weight = 1\ndegraded_weight = 50\n"
            "high_load_degraded_threshold = 80\nhigh_load_degraded_weight = 20\n"
            "fully_degraded_threshold = 120\n",
            encoding="utf-8",
        )
        agent = Agent(FIXTURES / "healthy", config, workdir=str(self.workdir))
        self.addCleanup(agent.terminate)
        self.assertFalse(
            agent.start(), "the agent served checks with an unusable config"
        )
        self.assertIn("divide by zero", agent.process.stdout.read())


if __name__ == "__main__":
    unittest.main()
