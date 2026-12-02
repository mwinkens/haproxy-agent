"""
Tests for the dynamic loading of check modules. The configured names decide
which file is executed with the privileges of this agent, so a name has to stay
inside the check directory and a module has to stay inside its own namespace.
"""

import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import agent
from harness import FIXTURES, free_port, write_config, Agent

# a file that reports back whether it was executed
EVIL = """
import pathlib

pathlib.Path({marker!r}).write_text("executed", encoding="utf-8")
raise AssertionError("a check the agent was never meant to run")
"""

BROKEN_IMPORT = "import a_module_nobody_has_installed\n"


class ModuleNameRuleTest(unittest.TestCase):
    """
    The names are validated before the file system is touched
    """

    def test_a_path_in_a_module_name_is_rejected(self):
        for name in ("../evil", "nested/evil", "with space", "1nvalid", ".hidden", ""):
            with self.subTest(name=name):
                self.assertTrue(agent.module_name_error(name))

    def test_a_plain_module_name_is_accepted(self):
        for name in ("check_ram", "check_load", "my_check_1", "_private_check"):
            with self.subTest(name=name):
                self.assertEqual(agent.module_name_error(name), "")

    def test_a_python_module_name_is_rejected(self):
        for name in ("logging", "os", "sys", "json", "agent"):
            with self.subTest(name=name):
                self.assertIn("shadow", agent.module_name_error(name))

    def test_a_python_keyword_is_rejected(self):
        self.assertIn("keyword", agent.module_name_error("class"))


class ModuleNamespaceTest(unittest.TestCase):
    """
    A check module may not become the python module of the same name
    """

    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp(prefix="haproxy-agent-namespace-"))
        self.addCleanup(shutil.rmtree, self.workdir, ignore_errors=True)
        self.namespace = f"{agent.MODULE_NAMESPACE}."

    def tearDown(self):
        for name in list(sys.modules):
            if name.startswith(self.namespace):
                del sys.modules[name]

    def test_a_check_can_not_replace_a_python_module(self):
        # a file called logging.py used to be registered as the logging module of
        # the whole process, every import of logging after it was broken
        path = self.workdir / "logging.py"
        path.write_text(
            "import logging\n\nVALUE = logging.getLogger('from-the-check')\n",
            encoding="utf-8",
        )
        module = agent.import_module(path, "logging")

        self.assertIs(sys.modules["logging"], logging)
        self.assertTrue(callable(sys.modules["logging"].getLogger))
        self.assertEqual(module.__name__, f"{agent.MODULE_NAMESPACE}.logging")
        self.assertIn(f"{agent.MODULE_NAMESPACE}.logging", sys.modules)

    def test_a_module_that_fails_to_run_is_not_left_registered(self):
        path = self.workdir / "check_raiser.py"
        path.write_text("raise RuntimeError('the check does not want to run')\n",
                        encoding="utf-8")

        with self.assertRaises(RuntimeError):
            agent.import_module(path, "check_raiser")

        self.assertNotIn(f"{agent.MODULE_NAMESPACE}.check_raiser", sys.modules)

    def test_a_broken_contract_is_reported_without_running_the_check(self):
        path = self.workdir / "check_needs_an_argument.py"
        path.write_text("RAN = []\n\n\ndef check(weight):\n    RAN.append(1)\n"
                        "    return 100\n", encoding="utf-8")
        module = agent.import_module(path, "check_needs_an_argument")

        self.assertIn("requires the argument", agent.check_contract_error(module, "x"))
        self.assertEqual(module.RAN, [], "the agent executed the check at startup")

    def test_a_module_without_a_check_is_reported(self):
        path = self.workdir / "check_nothing.py"
        path.write_text("VALUE = 1\n", encoding="utf-8")
        module = agent.import_module(path, "check_nothing")

        self.assertIn("does not provide", agent.check_contract_error(module, "x"))


class ModuleContainmentTest(unittest.TestCase):
    """
    The agent has to keep running with the checks that work, and it may not
    execute a file outside of the directories it loads checks from
    """

    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp(prefix="haproxy-agent-containment-"))
        self.addCleanup(shutil.rmtree, self.workdir, ignore_errors=True)

    def healthy_checks(self) -> Path:
        """
        A check directory with the two healthy buildin style checks in it
        """
        directory = self.workdir / "checks"
        directory.mkdir()
        for name in ("check_ram.py", "check_load.py"):
            shutil.copy(FIXTURES / "healthy" / name, directory / name)
        return directory

    def run_agent(
        self, directory: Path, modules: str, general: str = ""
    ) -> Agent:
        port = free_port()
        config = write_config(
            self.workdir,
            general=f"{general}check_modules = {modules}\n",
            port=port,
        )
        instance = Agent(directory, config, workdir=str(self.workdir), port=port)
        self.addCleanup(instance.terminate)
        return instance

    def test_a_symlink_out_of_the_check_directory_is_not_followed(self):
        outside = self.workdir / "outside"
        outside.mkdir()
        marker = outside / "was-executed"
        (outside / "check_evil.py").write_text(
            EVIL.format(marker=str(marker)), encoding="utf-8"
        )
        directory = self.healthy_checks()
        os.symlink(outside / "check_evil.py", directory / "check_evil.py")

        instance = self.run_agent(
            directory,
            "check_ram, check_load, check_evil",
            general="strict_check_modules = 0\nfallback_weight = 7\n",
        )
        self.assertTrue(instance.start())
        # the check the agent could not use degrades the instance instead of
        # silently leaving the healthy checks alone in charge
        self.assertEqual(instance.ask(), "7%")
        self.assertIn("is not inside the check directory", instance.stop_and_read())
        self.assertFalse(marker.exists(), "a file outside the directory was executed")

    def test_a_symlink_from_a_trusted_directory_is_used(self):
        # linking a third party module into the check directory is the documented
        # installation, an explicitly trusted directory has to make it work
        outside = self.workdir / "extra-checks"
        outside.mkdir()
        (outside / "check_nextcloud.py").write_text(
            "def check() -> int:\n    return 20\n", encoding="utf-8"
        )
        directory = self.healthy_checks()
        os.symlink(outside / "check_nextcloud.py", directory / "check_nextcloud.py")

        instance = self.run_agent(
            directory,
            "check_ram, check_load, check_nextcloud",
            general=f"allowed_check_directories = {outside}\n",
        )
        self.assertTrue(instance.start(), "the trusted symlink was refused")
        self.assertEqual(instance.ask(), "20%")

    def test_a_broken_module_does_not_stop_the_healthy_ones(self):
        directory = self.healthy_checks()
        (directory / "check_broken.py").write_text(BROKEN_IMPORT, encoding="utf-8")

        instance = self.run_agent(
            directory,
            "check_ram, check_load, check_broken",
            general="strict_check_modules = 0\n",
        )
        self.assertTrue(instance.start())
        self.assertEqual(instance.ask(), "0%")
        output = instance.stop_and_read()
        self.assertIn("the import of", output)
        self.assertIn("a_module_nobody_has_installed", output)

    def test_a_broken_module_stops_the_agent_by_default(self):
        # the default is the other way round: an agent that can not weigh what it
        # was told to weigh should not pretend a healthy server
        directory = self.healthy_checks()
        (directory / "check_broken.py").write_text(BROKEN_IMPORT, encoding="utf-8")

        instance = self.run_agent(directory, "check_ram, check_load, check_broken")
        self.assertFalse(instance.start(), "the agent started with a broken check")
        self.assertIn(
            "Not every configured check could be loaded", instance.stop_and_read()
        )

    def test_a_module_with_a_syntax_error_is_skipped(self):
        directory = self.healthy_checks()
        (directory / "check_broken.py").write_text("def broken(:\n", encoding="utf-8")

        instance = self.run_agent(
            directory,
            "check_ram, check_load, check_broken",
            general="strict_check_modules = 0\nfallback_weight = 7\n",
        )
        self.assertTrue(instance.start())
        self.assertEqual(instance.ask(), "7%")
        self.assertIn("check_broken", instance.stop_and_read())

    def test_the_agent_gives_up_when_no_check_can_be_loaded(self):
        directory = self.workdir / "checks"
        directory.mkdir()
        (directory / "check_ram.py").write_text("def broken(:\n", encoding="utf-8")
        (directory / "check_load.py").write_text(BROKEN_IMPORT, encoding="utf-8")

        instance = self.run_agent(directory, "check_ram, check_load")
        self.assertFalse(instance.start(), "the agent started without any check")
        output = instance.stop_and_read()
        self.assertIn("Not every configured check could be loaded", output)

    def test_the_agent_refuses_a_module_name_with_a_path(self):
        directory = self.healthy_checks()

        instance = self.run_agent(directory, "../../evil, check_ram")
        self.assertFalse(instance.start(), "the agent started with a traversal name")
        output = instance.stop_and_read()
        self.assertIn("is not a valid name", output)
        self.assertIn("../../evil", output)

    def test_the_agent_refuses_a_module_that_shadows_python(self):
        directory = self.healthy_checks()

        instance = self.run_agent(directory, "logging, check_ram")
        self.assertFalse(instance.start(), "the agent started with a shadowing name")
        self.assertIn("would shadow", instance.stop_and_read())

    def test_a_file_inside_the_buildin_directory_is_allowed(self):
        # the buildins are the second place the agent loads checks from, they are
        # found no matter which directory was configured on the command line
        builtin = Path(agent.CHECK_RAM_COPY_PATH)
        self.assertEqual(
            agent.outside_check_directories_error(builtin, Path("/nowhere/checks")), ""
        )


def logging_module():
    """
    The real logging module of this process
    """
    return sys.modules["logging"]
