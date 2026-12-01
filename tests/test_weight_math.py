"""
Unit tests for the weight calculation and the configuration validation
"""

import configparser
import unittest
from pathlib import Path

import agent
from agent import (
    AgentPolicy,
    CheckError,
    PolicyError,
    degrade_weight,
    parse_free_ram_percentage,
    parse_load_averages,
)

REPOSITORY = Path(agent.__file__).resolve().parent


def policy_from(text: str) -> AgentPolicy:
    config = configparser.ConfigParser(interpolation=None)
    config.read_string(text)
    return AgentPolicy(config)


DEGRADES = """
[check.general]
max_weight = 100
min_weight = 0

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


class TestDegradeWeight(unittest.TestCase):
    def test_starts_at_the_degraded_weight(self):
        self.assertEqual(degrade_weight(50, 50, 100, 50), 50)

    def test_descends_linearly(self):
        self.assertEqual(degrade_weight(75, 50, 100, 50), 25)

    def test_hits_zero_at_the_zero_threshold(self):
        self.assertEqual(degrade_weight(100, 50, 100, 50), 0)

    def test_second_load_stage(self):
        self.assertEqual(degrade_weight(80, 80, 120, 20), 20)
        self.assertEqual(degrade_weight(100, 80, 120, 20), 10)
        self.assertEqual(degrade_weight(120, 80, 120, 20), 0)

    def test_it_never_divides_by_zero(self):
        with self.assertRaises(CheckError):
            degrade_weight(100, 100, 100, 50)


class TestRamMessageParsing(unittest.TestCase):
    def test_ok_message(self):
        self.assertEqual(parse_free_ram_percentage(["RAM OK: 42% ram free", 0]), 42)

    def test_warning_message_with_perfdata(self):
        message = "RAM WARNING: 15% ram free (13000/16000 MB used)|memused=13000;16000;"
        self.assertEqual(parse_free_ram_percentage([message, 1]), 15)

    def test_critical_message(self):
        message = "RAM CRITICAL: 0% ram free (16000/16000 MB used)|memused=16000;16000;"
        self.assertEqual(parse_free_ram_percentage([message, 2]), 0)

    def test_a_critical_state_is_a_measurement_and_not_an_error(self):
        self.assertEqual(parse_free_ram_percentage(["RAM CRITICAL: 3% ram free", 2]), 3)

    def test_float_percentages_are_truncated_like_the_plugin_does(self):
        self.assertEqual(parse_free_ram_percentage(["RAM WARNING: 12.7% ram free", 1]), 12)

    def test_unknown_state_can_not_be_used(self):
        with self.assertRaises(CheckError):
            parse_free_ram_percentage(["UNKNOWN: failed to get mem stats", 3])

    def test_a_bare_state_is_the_error_path_of_the_plugin(self):
        with self.assertRaises(CheckError):
            parse_free_ram_percentage(2)

    def test_a_message_without_percentage(self):
        with self.assertRaises(CheckError):
            parse_free_ram_percentage(["RAM OK: 1024MB ram free", 0])

    def test_an_unusable_result_shape(self):
        for result in (None, "RAM OK", [1, 2, 3], {}):
            with self.assertRaises(CheckError):
                parse_free_ram_percentage(result)


class TestLoadParsing(unittest.TestCase):
    def test_the_loads_are_percentages(self):
        self.assertEqual(parse_load_averages((0.75, 0.7, 0.6)), (75, 70, 60))

    def test_the_critical_load_of_the_integration_tests(self):
        self.assertEqual(parse_load_averages((1.2, 1.2, 1.2)), (120, 120, 120))

    def test_a_wrong_number_of_values(self):
        with self.assertRaises(CheckError):
            parse_load_averages((0.1, 0.2))

    def test_a_non_numeric_value(self):
        with self.assertRaises(CheckError):
            parse_load_averages(("low", 0.2, 0.3))


class TestAgentPolicy(unittest.TestCase):
    def test_the_shipped_configuration_is_usable(self):
        config = configparser.ConfigParser(interpolation=None)
        config.read(str(REPOSITORY / "haproxy-agent.ini"))
        policy = AgentPolicy(config)
        self.assertEqual(policy.load_fully_degraded_threshold, 120)
        self.assertEqual(policy.ram_degrading_threshold, 30)
        self.assertEqual(policy.check_module_names, ["check_ram", "check_load"])

    def test_the_documented_defaults_are_used_for_missing_sections(self):
        policy = policy_from("[server]\nhost = 127.0.0.1\n")
        self.assertEqual(policy.load_min_weight, 1)
        self.assertEqual(policy.ram_fully_degraded_threshold, 5)
        self.assertEqual(policy.general_max_weight, 100)
        self.assertEqual(policy.host, "127.0.0.1")

    def test_the_fallback_weight_defaults_to_the_general_min_weight(self):
        policy = policy_from("[check.general]\nmin_weight = 3\n")
        self.assertEqual(policy.fallback_weight, 3)

    def test_the_fallback_weight_is_configurable(self):
        policy = policy_from(
            "[check.general]\nmin_weight = 0\nfallback_weight = 7\n"
        )
        self.assertEqual(policy.fallback_weight, 7)

    def test_a_degrading_that_can_not_divide_is_refused(self):
        with self.assertRaises(PolicyError) as raised:
            policy_from(
                DEGRADES.replace("degrading_threshold = 50", "degrading_threshold = 100")
            )
        self.assertIn("divide by zero", str(raised.exception))

    def test_a_high_load_stage_that_can_not_divide_is_refused(self):
        with self.assertRaises(PolicyError) as raised:
            policy_from(
                DEGRADES.replace(
                    "high_load_degraded_threshold = 80",
                    "high_load_degraded_threshold = 120",
                )
            )
        self.assertIn("divide by zero", str(raised.exception))

    def test_the_ram_stages_must_descend(self):
        with self.assertRaises(PolicyError) as raised:
            policy_from(DEGRADES.replace("degrading_threshold = 30", "degrading_threshold = 5"))
        self.assertIn("check.ram", str(raised.exception))

    def test_min_weight_must_not_be_above_max_weight(self):
        with self.assertRaises(PolicyError) as raised:
            policy_from("[check.general]\nmin_weight = 90\nmax_weight = 10\n")
        self.assertIn("min_weight", str(raised.exception))

    def test_a_broken_number_names_the_option(self):
        with self.assertRaises(PolicyError) as raised:
            policy_from("[check.load]\nweight = lots\n")
        self.assertIn("check.load] weight", str(raised.exception))

    def test_the_log_level_comes_from_the_config(self):
        policy = policy_from(DEGRADES + "[logging]\nlevel = INFO\nfile =\n")
        self.assertEqual(policy.log_level, "INFO")
        self.assertEqual(policy.log_file, "")

    def test_an_unknown_log_level_is_refused(self):
        with self.assertRaises(PolicyError):
            policy_from("[logging]\nlevel = LOUD\n")


if __name__ == "__main__":
    unittest.main()
