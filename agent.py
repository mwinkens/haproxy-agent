"""
Agent/TCP Server for haproxy checks

The agent answers every haproxy agent-check with a weight, even if a check
module, the configuration or the machine itself misbehaves: a missing answer
would make haproxy mark the server as completely down, which is exactly what
this agent tries to avoid.
"""

import argparse
import configparser
import functools
import importlib
import importlib.util
import inspect
import keyword
import logging
import logging.handlers
import os
import re
import signal
import socketserver
import sys
import threading

from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

# the buildin checks live next to the agent, so they are found no matter what
# the working directory of the service or the caller is
AGENT_DIRECTORY = Path(__file__).resolve().parent
BUILTIN_DIRECTORY = AGENT_DIRECTORY / "buildins"

CHECK_RAM_MODULE_NAME = "check_ram"
CHECK_LOAD_MODULE_NAME = "check_load"
CHECK_RAM_COPY_PATH = str(BUILTIN_DIRECTORY / "check_ram.py")
CHECK_LOAD_COPY_PATH = str(BUILTIN_DIRECTORY / "check_load.py")

BUILTIN_MODULES = {
    CHECK_RAM_MODULE_NAME: CHECK_RAM_COPY_PATH,
    CHECK_LOAD_MODULE_NAME: CHECK_LOAD_COPY_PATH,
}

# a check module is imported under this package name, so it can never take the
# place of a python module the agent itself needs
MODULE_NAMESPACE = "haproxy_agent_checks"

# the module name of the agent itself, a check may not steal it either
AGENT_MODULE_NAME = Path(__file__).resolve().stem

# names a check file may not shadow, they are imported by the agent and by the
# checks themselves while the checks run
RESERVED_MODULE_NAMES = frozenset(sys.builtin_module_names) | frozenset(
    getattr(sys, "stdlib_module_names", ())
)

# The ram and load plugins are nagios style checks and use the nagios states
STATE_OK = 0
STATE_WARNING = 1
STATE_CRITICAL = 2
STATE_UNKNOWN = 3

# check_ram only reports the free ram inside a human readable message, the
# agent does not act on these plugin thresholds, they only pick a message state
CHECK_RAM_WARNING_THRESHOLD = 20
CHECK_RAM_CRITICAL_THRESHOLD = 10

# the first "<number>%" of a nagios style plugin message is the measured value
PERCENTAGE_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*%")

DEFAULT_LOG_LEVEL = "WARNING"
DEFAULT_LOG_FILE = "haproxy-agent.log"
DEFAULT_LOG_MAX_BYTES = 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 3

# how long we try to hand the weight over to the client before giving up
SEND_TIMEOUT_SECONDS = 2

LOG_LEVELS = {
    "CRITICAL": logging.CRITICAL,
    "ERROR": logging.ERROR,
    "WARNING": logging.WARNING,
    "INFO": logging.INFO,
    "DEBUG": logging.DEBUG,
}

logger = logging.getLogger("haproxy-agent")
# the agent configures its handlers itself, until then the log stays quiet
logger.addHandler(logging.NullHandler())


class CheckError(Exception):
    """
    Raised when a check module does not deliver a usable result
    """


class PolicyError(Exception):
    """
    Raised when the configuration can not be used to calculate weights
    """


def configure_logging(
    level: str = DEFAULT_LOG_LEVEL,
    log_file: Optional[str] = DEFAULT_LOG_FILE,
) -> None:
    """
    Configures logging for the agent. Only called by the entry point, so that
    importing this module stays free of side effects (and does not create files)

    :param level: one of the LOG_LEVELS names
    :param log_file: path of the log file, empty to log to stdout only
    """
    numeric_level = LOG_LEVELS.get(level.strip().upper(), logging.WARNING)
    if level.strip().upper() not in LOG_LEVELS:
        logger.warning(
            "Unknown log level %s, using %s", level, DEFAULT_LOG_LEVEL
        )

    logger.setLevel(numeric_level)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter("%(asctime)s %(name)s %(levelname)s: %(message)s")

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(min(numeric_level, logging.WARNING))
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    if not log_file:
        return

    try:
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=DEFAULT_LOG_MAX_BYTES,
            backupCount=DEFAULT_LOG_BACKUP_COUNT,
            encoding="utf-8",
            delay=True,
        )
    except OSError as os_error:
        logger.warning(
            "Could not open the log file %s (%s), logging to stdout only",
            log_file,
            os_error,
        )
        return

    file_handler.setLevel(numeric_level)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)


def module_name_error(module_name: str) -> str:
    """
    Why a check module name can not be used, an empty string when it can

    The name comes out of the configuration and becomes a file name as well as a
    python module name, so it has to be a plain identifier without any path
    elements. Otherwise the configured value decides which file is executed with
    the privileges of this agent.

    :param module_name: the name as configured in check.general/check_modules
    :return: the reason the name is unusable, empty when it is usable
    """
    if not module_name.isidentifier():
        return (
            f"the check module name {module_name!r} is not a valid name, it must be "
            "the name of a '<module name>.py' file in the check directory without "
            "any path"
        )
    if keyword.iskeyword(module_name):
        return (
            f"the check module name {module_name!r} is a python keyword, name the "
            f"check file 'check_{module_name}.py' instead"
        )
    if module_name == AGENT_MODULE_NAME or module_name in RESERVED_MODULE_NAMES:
        return (
            f"the check module name {module_name!r} would shadow the python module "
            f"{module_name!r}, rename the check file"
        )
    return ""


def import_module(file_path: Path, module_name: str):
    """
    Imports the module at filepath under the check namespace

    The module is registered in sys.modules, plugins need that to find their own
    classes back, but it is registered as "haproxy_agent_checks.<module name>"
    and never as its bare name: a check file called "logging.py" would otherwise
    become the logging module of everything imported later.

    :param file_path: path of the resource to import
    :param module_name: name of the check, the file name without the suffix
    :return: module
    """
    namespace = f"{MODULE_NAMESPACE}.{module_name}"
    sfl = SourceFileLoader(namespace, str(file_path.resolve()))
    spec = importlib.util.spec_from_loader(namespace, sfl)
    if spec is None:
        raise ValueError("Could not load module from path")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        # a module that did not run is not allowed to stay half imported
        sys.modules.pop(spec.name, None)
        raise
    return module


def call_with_timeout(function, description: str, timeout: float):
    """
    Calls function and limits the time we wait for it

    A check module that blocks would otherwise hold up this agent-check forever,
    so the call is moved into a daemon thread: if it does not return in time the
    thread is left behind and the caller degrades the weight. Daemon threads do
    not stop the agent from shutting down.

    :param function: callable without arguments
    :param description: name of the check, used for the log and error messages
    :param timeout: seconds to wait, smaller or equal to zero waits forever
    :return: whatever the function returned
    """
    if timeout <= 0:
        return function()

    result: Dict[str, Any] = {}

    def runner() -> None:  # pragma: no cover - thread body
        try:
            result["value"] = function()
        except BaseException as error:  # noqa: B036 - reported to the caller
            result["error"] = error

    thread = threading.Thread(target=runner, name=f"check-{description}", daemon=True)
    thread.start()
    thread.join(timeout)

    if thread.is_alive():
        raise CheckError(f"{description} did not return within {timeout}s")
    if "error" in result:
        raise CheckError(f"{description} failed: {result['error']!r}") from result[
            "error"
        ]
    return result.get("value")


def parse_free_ram_percentage(check_result: Any) -> int:
    """
    Extracts the free ram percentage out of a check_ram result

    :param check_result: the [message, state] result of check_ram.check_ram()
    :return: free ram percentage
    :raises CheckError: the result can not be used to derive a percentage
    """
    if isinstance(check_result, (tuple, list)):
        if len(check_result) != 2:
            raise CheckError(
                "check_ram must return [message, state], "
                f"it returned {check_result!r}"
            )
        message, state = check_result
        # CRITICAL is a valid measurement of a bad machine, UNKNOWN is the
        # plugin telling us it could not measure anything at all
        if isinstance(state, int) and not isinstance(state, bool):
            if state == STATE_UNKNOWN:
                raise CheckError("check_ram reported UNKNOWN, no ram state available")
        else:
            logger.debug("check_ram returned an unexpected state %r", state)
    elif isinstance(check_result, (int, float)) and not isinstance(
        check_result, bool
    ):
        raise CheckError(
            f"check_ram returned the state {check_result} instead of a "
            "[message, state] result, it probably could not read /proc/meminfo"
        )
    else:
        raise CheckError(
            f"check_ram returned an unusable result {check_result!r}, "
            "expected [message, state]"
        )

    match = PERCENTAGE_PATTERN.search(str(message))
    if match is None:
        raise CheckError(
            f"Could not find a ram percentage in the check_ram message {message!r}"
        )
    return int(float(match.group(1)))


def parse_load_averages(check_result: Any) -> Tuple[int, int, int]:
    """
    Validates a check_load result and converts it to percentages

    :param check_result: the (1, 5, 15) minute load tuple of check_load
    :return: the three load values as integer percentages
    :raises CheckError: the result is not three numbers
    """
    if not isinstance(check_result, (tuple, list)) or len(check_result) != 3:
        raise CheckError(
            "check_load must return the 1, 5 and 15 minute load, "
            f"it returned {check_result!r}"
        )

    percentages = []
    for load in check_result:
        try:
            percentages.append(int(float(load) * 100))
        except (TypeError, ValueError) as error:
            raise CheckError(
                f"check_load returned the unusable load value {load!r}"
            ) from error
    return tuple(percentages)


def degrade_weight(
    value: int, start_threshold: int, zero_threshold: int, start_weight: int
) -> int:
    """
    Linearly descends a weight from start_weight to zero

    The weight is degraded from start_weight at start_threshold down to 0 at
    zero_threshold, e.g. a start_weight of 50 between the thresholds 50 and 100
    gives 25 at a value of 75.

    :param value: the measured value, e.g. the load percentage
    :param start_threshold: the value the degradation starts at
    :param zero_threshold: the value the weight is zero at
    :param start_weight: the weight at start_threshold
    :return: the degraded weight
    """
    span = zero_threshold - start_threshold
    if span <= 0:
        # guarded by the policy validation, but never divide by zero here
        raise CheckError(
            f"degradation thresholds {start_threshold} and {zero_threshold} "
            "do not ascend, the weight can not be calculated"
        )
    return (start_weight * (zero_threshold - value)) // span


class AgentPolicy:
    """
    The checked and complete configuration of the agent

    It is built once at startup, so that a broken configuration fails loudly
    before the first haproxy connection instead of breaking every single check.
    Missing values fall back to the documented defaults.
    """

    DEFAULTS: Dict[str, Dict[str, str]] = {
        "server": {"host": "0.0.0.0", "port": "3000"},
        "check.general": {
            "max_weight": "100",
            "min_weight": "0",
            "fallback_weight": "",
            "check_timeout": "2",
            "check_modules": f"{CHECK_RAM_MODULE_NAME}, {CHECK_LOAD_MODULE_NAME}",
            "allowed_check_directories": "",
            "strict_check_modules": "1",
        },
        "check.load": {
            "weight": "100",
            "min_weight": "1",
            "max_weight": "100",
            "degrading_threshold": "50",
            "degraded_weight": "50",
            "high_load_degraded_threshold": "80",
            "high_load_degraded_weight": "20",
            "fully_degraded_threshold": "120",
        },
        "check.ram": {
            "weight": "100",
            "min_weight": "0",
            "degrading_threshold": "30",
            "degraded_weight": "50",
            "fully_degraded_threshold": "5",
        },
        "logging": {
            "level": DEFAULT_LOG_LEVEL,
            "file": DEFAULT_LOG_FILE,
        },
    }

    def __init__(self, config: configparser.RawConfigParser):
        errors: List[str] = []
        # the policy is built before the logging is configured, so everything it
        # has to say is collected and logged by the caller
        self.warnings: List[str] = []

        general = self._section(config, "check.general", errors)
        load = self._section(config, "check.load", errors)
        ram = self._section(config, "check.ram", errors)
        server = self._section(config, "server", errors)

        self.host = str(server["host"]).strip() or "0.0.0.0"
        # a port of 0 is no port, it is the "not configured" value that gives the
        # command line the lead, main() checks the port that is really used
        self.port = self._number(server, "server", "port", errors, minimum=0)
        self.check_module_names = [
            name.strip()
            for name in str(general["check_modules"]).split(",")
            if name.strip()
        ]
        for module_name in self.check_module_names:
            error = module_name_error(module_name)
            if error:
                errors.append(error)

        # a configured check can either stop the agent or degrade it, but it is
        # never allowed to disappear silently
        self.strict_check_modules = bool(
            self._number(
                general, "check.general", "strict_check_modules", errors, minimum=0
            )
        )
        self.allowed_check_directories = [
            Path(directory.strip())
            for directory in str(general["allowed_check_directories"]).split(",")
            if directory.strip()
        ]
        for directory in self.allowed_check_directories:
            if not directory.is_dir():
                errors.append(
                    f"[check.general] allowed_check_directories entry {directory} is "
                    "not a directory"
                )

        self.general_max_weight = self._number(
            general, "check.general", "max_weight", errors, minimum=0
        )
        self.general_min_weight = self._number(
            general, "check.general", "min_weight", errors, minimum=0
        )
        self.check_timeout = self._number(
            general, "check.general", "check_timeout", errors, minimum=0
        )
        self.fallback_weight = self._fallback_weight(general, errors)

        self.load_weight = self._number(load, "check.load", "weight", errors, minimum=0)
        self.load_min_weight = self._number(
            load, "check.load", "min_weight", errors, minimum=0
        )
        self.load_max_weight = self._number(
            load, "check.load", "max_weight", errors, minimum=0
        )
        self.load_degrading_threshold = self._number(
            load, "check.load", "degrading_threshold", errors, minimum=0
        )
        self.load_degraded_weight = self._number(
            load, "check.load", "degraded_weight", errors, minimum=0
        )
        self.load_high_load_degraded_threshold = self._number(
            load, "check.load", "high_load_degraded_threshold", errors, minimum=0
        )
        self.load_high_load_degraded_weight = self._number(
            load, "check.load", "high_load_degraded_weight", errors, minimum=0
        )
        self.load_fully_degraded_threshold = self._number(
            load, "check.load", "fully_degraded_threshold", errors, minimum=0
        )

        self.ram_weight = self._number(ram, "check.ram", "weight", errors, minimum=0)
        self.ram_min_weight = self._number(
            ram, "check.ram", "min_weight", errors, minimum=0
        )
        self.ram_degrading_threshold = self._number(
            ram, "check.ram", "degrading_threshold", errors, minimum=0
        )
        self.ram_degraded_weight = self._number(
            ram, "check.ram", "degraded_weight", errors, minimum=0
        )
        self.ram_fully_degraded_threshold = self._number(
            ram, "check.ram", "fully_degraded_threshold", errors, minimum=0
        )

        self.log_level, self.log_file = self._logging(config, errors)

        self._validate(errors)

        if errors:
            raise PolicyError("\n".join(f"- {error}" for error in errors))

    @staticmethod
    def _default_number(section: str, key: str):
        """
        The documented default of a numeric option, best effort
        """
        raw = AgentPolicy.DEFAULTS[section][key]
        try:
            return int(str(raw).strip())
        except ValueError:
            try:
                return float(str(raw).strip())
            except ValueError:
                return 0

    def _section(
        self, config: configparser.RawConfigParser, name: str, errors: List[str]
    ) -> Dict[str, str]:
        """
        Reads a section and fills the documented defaults up for it
        """
        values = dict(self.DEFAULTS[name])
        if not config.has_section(name):
            self.warnings.append(
                f"The config section [{name}] is missing, using the defaults: "
                + ", ".join(f"{key} = {value}" for key, value in sorted(values.items()))
            )
            return values

        for key, value in config.items(name):
            values[key.lower()] = value
        return values

    def _number(
        self,
        values: Dict[str, str],
        section: str,
        key: str,
        errors: List[str],
        minimum: Optional[int] = None,
    ):
        """
        Reads a number out of a section, collecting a readable error instead of
        raising on the first hit
        """
        raw = str(values[key]).strip()
        try:
            number = int(raw)
        except ValueError:
            try:
                number = float(raw)
            except ValueError:
                errors.append(f"[{section}] {key} = {raw!r} is not a number")
                return self._default_number(section, key)
        if minimum is not None and number < minimum:
            errors.append(
                f"[{section}] {key} = {number} must not be smaller than {minimum}"
            )
        return number

    def _fallback_weight(self, general: Dict[str, str], errors: List[str]) -> int:
        """
        The weight sent to haproxy when a check can not be performed

        It defaults to the general minimum weight, so a failing agent drains
        this instance instead of pretending a healthy server.
        """
        raw = str(general["fallback_weight"]).strip()
        if not raw:
            return self.general_min_weight

        weight = self._number(general, "check.general", "fallback_weight", errors)
        if weight > self.general_max_weight:
            self.warnings.append(
                f"fallback_weight {weight} is above max_weight "
                f"{self.general_max_weight}, the weight is clipped"
            )
        if weight < self.general_min_weight:
            self.warnings.append(
                f"fallback_weight {weight} is below min_weight "
                f"{self.general_min_weight}, the weight is clipped"
            )
        return weight

    def _logging(
        self, config: configparser.RawConfigParser, errors: List[str]
    ) -> Tuple[str, str]:
        """
        Reads the logging section, an incomplete section must never be fatal
        """
        level = self.DEFAULTS["logging"]["level"]
        log_file = self.DEFAULTS["logging"]["file"]
        if not config.has_section("logging"):
            return level, log_file

        level = str(config.get("logging", "level", fallback=level)).strip()
        log_file = str(config.get("logging", "file", fallback=log_file)).strip()
        if level.upper() not in LOG_LEVELS:
            errors.append(f"[logging] level = {level!r} is not one of {LOG_LEVELS}")
        return level, log_file

    def _validate(self, errors: List[str]) -> None:
        """
        Guards every weight calculation, especially the divisions by zero
        """
        if self.general_min_weight > self.general_max_weight:
            errors.append(
                f"[check.general] min_weight ({self.general_min_weight}) must not be "
                f"larger than max_weight ({self.general_max_weight})"
            )

        # the load degradation descends to zero, so the thresholds must ascend
        self._validate_stage(
            errors,
            "check.load",
            "degrading",
            self.load_degrading_threshold,
            self.load_max_weight,
            hint="degrading_threshold must be smaller than max_weight",
        )
        self._validate_stage(
            errors,
            "check.load",
            "high load degrading",
            self.load_high_load_degraded_threshold,
            self.load_fully_degraded_threshold,
            hint=(
                "high_load_degraded_threshold must be smaller than "
                "fully_degraded_threshold"
            ),
        )
        if self.load_degrading_threshold > self.load_high_load_degraded_threshold:
            self.warnings.append(
                "check.load degrading_threshold "
                f"({self.load_degrading_threshold}) is above "
                "high_load_degraded_threshold "
                f"({self.load_high_load_degraded_threshold}), the weight is not "
                "descending smoothly"
            )
        if self.load_min_weight > self.load_weight:
            self.warnings.append(
                f"check.load min_weight ({self.load_min_weight}) is above the start "
                f"weight ({self.load_weight}), the load check can never degrade"
            )

        self._validate_stage(
            errors,
            "check.ram",
            "degrading",
            self.ram_fully_degraded_threshold,
            self.ram_degrading_threshold,
            hint=(
                "fully_degraded_threshold must be smaller than degrading_threshold, "
                "the ram weight descends with the free ram"
            ),
        )
        if self.ram_min_weight > self.ram_weight:
            self.warnings.append(
                f"check.ram min_weight ({self.ram_min_weight}) is above the start "
                f"weight ({self.ram_weight}), the ram check can never degrade"
            )

    def _validate_stage(
        self,
        errors: List[str],
        section: str,
        stage: str,
        start_threshold: int,
        zero_threshold: int,
        hint: str,
    ) -> None:
        if zero_threshold - start_threshold <= 0:
            errors.append(
                f"[{section}] {stage} would divide by zero: {hint} "
                f"({start_threshold} and {zero_threshold} given)"
            )


class TCPHaproxyHandler(socketserver.BaseRequestHandler):
    """
    The request handler class for our server.

    It is instantiated once per connection to the server, and must
    override the handle() method to implement communication to the
    client.
    """

    def __init__(
        self,
        request,
        client_address,
        server,
        policy: AgentPolicy,
        check_modules: Dict[str, Any],
    ):
        # everything is resolved and validated once at startup
        self.policy = policy
        self.check_modules = check_modules

        super().__init__(request, client_address, server)

    def handle_load(self) -> int:
        """
        Check load and apply custom weights
        """
        check_load = self.check_modules[CHECK_LOAD_MODULE_NAME]
        load_int_1, load_int_5, load_int_15 = parse_load_averages(
            call_with_timeout(
                check_load.check_load, CHECK_LOAD_MODULE_NAME, self.policy.check_timeout
            )
        )

        logger.debug(
            "load_1 %s%%, load_5 %s%%, load_15 %s%%",
            load_int_1,
            load_int_5,
            load_int_15,
        )

        weight = self.policy.load_weight
        # fully degraded, set the weight to 0, other instances should handle
        if load_int_1 > self.policy.load_fully_degraded_threshold:
            weight = 0
        elif load_int_1 > self.policy.load_high_load_degraded_threshold:
            weight = degrade_weight(
                load_int_1,
                self.policy.load_high_load_degraded_threshold,
                self.policy.load_fully_degraded_threshold,
                self.policy.load_high_load_degraded_weight,
            )
        # proportional weight degrading, starting at degraded_weight
        elif load_int_1 > self.policy.load_degrading_threshold:
            weight = degrade_weight(
                load_int_1,
                self.policy.load_degrading_threshold,
                self.policy.load_max_weight,
                self.policy.load_degraded_weight,
            )

        # make sure we don't go below the checks own minimum weight
        return max(weight, self.policy.load_min_weight)

    def handle_ram(self) -> int:
        """
        Check ram and apply custom weights
        """
        check_ram = self.check_modules[CHECK_RAM_MODULE_NAME]
        ram_percentage = parse_free_ram_percentage(
            call_with_timeout(
                lambda: check_ram.check_ram(
                    warning_threshold=CHECK_RAM_WARNING_THRESHOLD,
                    critical_threshold=CHECK_RAM_CRITICAL_THRESHOLD,
                    percent=True,
                    verbosity=0,
                    nocache=False,
                ),
                CHECK_RAM_MODULE_NAME,
                self.policy.check_timeout,
            )
        )
        logger.debug("%s%% ram left", ram_percentage)

        weight = self.policy.ram_weight

        # no ram left, set the weight to 0, other instances should handle
        if ram_percentage < self.policy.ram_fully_degraded_threshold:
            weight = 0
        # proportional weight degrading, starting at degraded_weight
        elif ram_percentage < self.policy.ram_degrading_threshold:
            weight = (self.policy.ram_degraded_weight * ram_percentage) // (
                self.policy.ram_degrading_threshold
            )

        return max(weight, self.policy.ram_min_weight)

    def handle_default_check(self, module_name: str) -> int:
        """
        do a default check of a named module
        """
        check = self.check_modules[module_name]
        function = getattr(check, "check", None)
        if not callable(function):
            raise CheckError(f"custom module {module_name} does not provide a check()")

        value = call_with_timeout(function, module_name, self.policy.check_timeout)
        # bool is an int subclass, but it is never an intended weight
        if isinstance(value, bool) or not isinstance(value, int):
            raise CheckError(
                f"check of custom module {module_name} returned {value!r}, "
                "expected an int"
            )
        return value

    def weight_of(self, module_name: str) -> int:
        """
        The weight of a single check, never raising
        """
        try:
            if module_name == CHECK_RAM_MODULE_NAME:
                return self.handle_ram()
            if module_name == CHECK_LOAD_MODULE_NAME:
                return self.handle_load()
            return self.handle_default_check(module_name)
        except Exception as error:  # noqa: BLE001 - one answer is always sent
            logger.error(
                "The check %s failed (%s), using the fallback weight %s for it",
                module_name,
                error,
                self.policy.fallback_weight,
            )
            logger.debug("Traceback of the failed check:", exc_info=True)
            return self.policy.fallback_weight

    def calculate_weight(self) -> int:
        """
        The combined weight of all checks: the worst one wins
        """
        min_weight = self.policy.general_max_weight
        weight_ram = self.policy.general_max_weight
        weight_load = self.policy.general_max_weight

        for module_name in self.check_modules:
            current_weight = self.weight_of(module_name)
            if module_name == CHECK_RAM_MODULE_NAME:
                weight_ram = current_weight
            elif module_name == CHECK_LOAD_MODULE_NAME:
                weight_load = current_weight
            min_weight = min(min_weight, current_weight)

        logger.debug(
            "weight load: %s\nweight ram: %s\nweight all: %s",
            weight_load,
            weight_ram,
            min_weight,
        )
        return max(
            min(min_weight, self.policy.general_max_weight),
            self.policy.general_min_weight,
        )

    def handle(self) -> None:
        """
        Answer one haproxy agent-check with "<weight>%"
        """
        weight = self.calculate_weight()
        haproxy_answer = f"{weight}%\n"

        logger.info("Set haproxy weight to %s%%", weight)
        try:
            self.request.settimeout(SEND_TIMEOUT_SECONDS)
            self.request.sendall(str.encode(haproxy_answer, encoding="utf-8"))
        except OSError as error:
            logger.warning(
                "Could not send the weight to %s: %s", self.client_address, error
            )


class HaproxyAgentServer(socketserver.ThreadingTCPServer):
    """
    A threaded server, so that one slow check can not stall all haproxy instances

    Every answer is written by its own handler thread and the backlog is enlarged
    to ride out a burst of concurrent agent-checks.
    """

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def handle_error(self, request, client_address) -> None:  # pragma: no cover
        # the default implementation dumps a traceback to stderr, we want it in
        # our log and the server has to keep serving either way
        logger.error("Error while handling the request of %s", client_address, exc_info=True)


def outside_check_directories_error(
    check_path: Path, check_directory_path: Path, allowed: Iterable[Path] = ()
) -> str:
    """
    Why a check file may not be loaded because it is outside every directory the
    agent loads checks from, an empty string when it is inside one of them

    The module names are validated by the configuration already, this is the
    second line of defence: a symlink inside the check directory may not point
    the agent at a file somewhere else, because that file is executed with the
    privileges of this agent. Directories listed in
    check.general/allowed_check_directories are trusted for that and are allowed
    to hold the real file of a check.

    :param check_path: the file that would be imported
    :param check_directory_path: the directory configured on the command line
    :param allowed: additional directories that may hold the real file
    :return: the reason the file can not be loaded, empty when it can
    """
    resolved = check_path.resolve()
    directories = [check_directory_path.resolve(), BUILTIN_DIRECTORY.resolve()]
    directories.extend(directory.resolve() for directory in allowed)
    for directory in directories:
        if resolved.is_relative_to(directory):
            return ""
    return (
        f"{resolved} is not inside the check directory {directories[0]}, the buildin "
        "directory or an entry of allowed_check_directories, it may be a symlink "
        "pointing somewhere else"
    )


def check_contract_error(module: Any, module_name: str) -> str:
    """
    Why a custom check module can not be used, an empty string when it can

    The contract of a check module is a check() the agent can call without
    arguments. It is validated without calling it: a check that measures
    something on the machine should not run twice, only because the agent
    started. The return value is validated on every single check instead, because
    that is the only place the agent can see it.

    :param module: the imported check module
    :param module_name: name of the check, used for the message
    :return: the reason the module can not be used, empty when it can
    """
    function = getattr(module, "check", None)
    if not callable(function):
        return f"custom module {module_name} does not provide a check() function"

    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        # a builtin or C extension we can not inspect, let it run
        return ""

    required = [
        parameter.name
        for parameter in signature.parameters.values()
        if parameter.default is inspect.Parameter.empty
        and parameter.kind
        not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    ]
    if required:
        return (
            f"check of custom module {module_name} requires the argument(s) "
            f"{', '.join(required)}, the agent calls it without any"
        )
    return ""


class UnusableCheckModule:
    """
    A configured check that can not be loaded

    It takes the place of the module the agent could not use, so the check keeps
    failing into the fallback weight of its own configuration instead of vanishing
    from the weight calculation. A check that is simply not there would leave every
    other check alone in charge, which is the opposite of what was configured.
    """

    def __init__(self, module_name: str, reason: str):
        self.module_name = module_name
        self.reason = reason

    def check(self) -> int:
        raise CheckError(
            f"the configured check {self.module_name} can not be used: {self.reason}"
        )


def create_module_dictionary(
    check_directory_path: Path,
    check_modules: List[str],
    allowed_directories: Iterable[Path] = (),
    strict: bool = True,
) -> Dict[str, Any]:
    """
    Create a module dictionary by name

    :param check_directory_path: directory the check files are looked up in
    :param check_modules: the configured check module names
    :param allowed_directories: directories that may hold the real file of a check
    :param strict: give up when a configured check can not be loaded, otherwise
                   keep its name as a check that always fails
    """
    module_dictionary: Dict[str, Any] = {}
    failures: List[Tuple[str, str]] = []

    def unusable(module_name: str, reason: str) -> None:
        """
        Report why a configured check can not be used and remember it
        """
        logger.error("Could not use the check %s: %s", module_name, reason)
        failures.append((module_name, reason))

    for module_name in check_modules:
        if not module_name:
            continue

        # the names are validated with the configuration, keep it safe for callers
        # that build the list themselves
        error = module_name_error(module_name)
        if error:
            unusable(module_name, error)
            continue

        # check that the module name exists
        check_path = check_directory_path.joinpath(f"{module_name}.py")
        if not check_path.is_file():
            builtin_path = (
                Path(BUILTIN_MODULES[module_name])
                if module_name in BUILTIN_MODULES
                else None
            )
            if builtin_path and builtin_path.is_file():
                logger.warning(
                    "%s does not exist or is not a file, using build in check %s",
                    check_path,
                    builtin_path,
                )
                check_path = builtin_path
            elif builtin_path:
                unusable(
                    module_name,
                    f"it is neither in {check_directory_path} nor as buildin check in "
                    f"{BUILTIN_DIRECTORY}, did you forget 'git submodule update --init'?",
                )
                continue
            else:
                unusable(
                    module_name,
                    f"{check_path.absolute()} does not exist or is not a file",
                )
                continue

        # the file has to stay inside the directories we load checks from
        escape = outside_check_directories_error(
            check_path, check_directory_path, allowed_directories
        )
        if escape:
            unusable(module_name, escape)
            continue

        # check that the module can be loaded
        try:
            loaded_module = import_module(check_path, module_name)
            if module_name not in BUILTIN_MODULES:
                contract_error = check_contract_error(loaded_module, module_name)
                if contract_error:
                    raise ValueError(contract_error)
        except (ImportError, OSError) as missing:
            # ModuleNotFoundError and FileNotFoundError are covered by these, the
            # hint is only ever useful for the checks out of the buildins submodule
            unusable(
                module_name,
                f"the import of {check_path} failed ({missing})"
                + (
                    ", did you forget 'git submodule update --init' or the "
                    "requirements of the buildin checks?"
                    if module_name in BUILTIN_MODULES
                    else ""
                ),
            )
        except ValueError as value_error:
            unusable(module_name, str(value_error))
        except Exception as error:  # noqa: BLE001 - a broken module may not kill the agent
            unusable(module_name, f"{error!r}")
            logger.debug(
                "Traceback of the module that could not be loaded:", exc_info=True
            )
        else:
            module_dictionary[module_name] = loaded_module

    if failures:
        if strict:
            logger.critical(
                "Not every configured check could be loaded, the agent refuses to "
                "weigh with a part of the checks: %s",
                "; ".join(f"{name}: {reason}" for name, reason in failures),
            )
            sys.exit(1)
        for module_name, reason in failures:
            module_dictionary[module_name] = UnusableCheckModule(module_name, reason)
    return module_dictionary


def main(host, port, check_directory_path, config_path, log_level=None, log_file=None):
    """
    Checks the configs and parameters and ultimately starts a TCP server
    """
    # check config is there and can be loaded
    if not Path(config_path).is_file():
        print(f"Config {config_path} does not exist or is not a file", file=sys.stderr)
        sys.exit(1)

    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read(config_path)
    except (configparser.Error, OSError) as error:
        print(f"Config {config_path} can not be read: {error}", file=sys.stderr)
        sys.exit(1)

    try:
        policy = AgentPolicy(config)
    except PolicyError as error:
        print(f"The configuration is not usable:\n{error}", file=sys.stderr)
        sys.exit(1)

    # logging: command line over environment over config file over default
    level = (
        log_level
        or os.environ.get("LOG_LEVEL")
        or policy.log_level
        or DEFAULT_LOG_LEVEL
    )
    file_path = (
        log_file
        if log_file is not None
        else os.environ.get("LOG_FILE", policy.log_file)
    )
    configure_logging(level, file_path)
    for warning in policy.warnings:
        logger.warning("%s", warning)

    if host == "":
        host = policy.host
    if port == 0:  # 0 is the "not configured" value of the command line
        port = policy.port
    if not 1 <= port <= 65535:
        logger.critical(
            "The port %s is out of range, configure [server] port or pass -p", port
        )
        sys.exit(1)

    # check checks directory exists
    check_directory_path = Path(check_directory_path)
    if not check_directory_path.is_dir():
        logger.warning(
            "%s does not exist or is not a directory, using build in checks!",
            check_directory_path.absolute(),
        )
        check_directory_path = BUILTIN_DIRECTORY

    module_dictionary = create_module_dictionary(
        check_directory_path,
        policy.check_module_names,
        allowed_directories=policy.allowed_check_directories,
        strict=policy.strict_check_modules,
    )

    if not module_dictionary:
        logger.error(
            "No check module could be loaded, looked for %s in %s and %s. Did you "
            "forget 'git submodule update --init' or the requirements of the "
            "buildin checks?",
            ", ".join(policy.check_module_names),
            check_directory_path,
            BUILTIN_DIRECTORY,
        )
        sys.exit(1)

    # Create the server, binding to the configured host on the configured port
    logger.info("Starting TCP server on %s:%s", host, port)
    handler = functools.partial(
        TCPHaproxyHandler, policy=policy, check_modules=module_dictionary
    )
    try:
        with HaproxyAgentServer((host, port), handler) as server:
            stop = threading.Event()

            def stop_server(_signum, _frame) -> None:
                stop.set()

            for signal_name in ("SIGTERM", "SIGINT"):
                if hasattr(signal, signal_name):
                    signal.signal(getattr(signal, signal_name), stop_server)

            waiter = threading.Thread(
                target=_wait_for_stop, args=(server, stop), daemon=True
            )
            waiter.start()

            # Activate the server; this will keep running until you
            # interrupt the program with Ctrl-C or systemd stops it
            server.serve_forever(poll_interval=0.2)
    except OSError as error:
        logger.critical("Could not start the TCP server on %s:%s: %s", host, port, error)
        sys.exit(1)


def _wait_for_stop(server, stop: threading.Event) -> None:
    """
    Shuts the server down gracefully when a stop signal arrives
    """
    stop.wait()
    logger.info("Stopping the TCP server")
    server.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        prog="health-agent",
        description="health check agent for haproxy using configurable modules",
        epilog="I can't believe somebody is reading this",
    )
    parser.add_argument("-host", "--hostname", required=False, default="")
    parser.add_argument("-p", "--port", type=int, required=False, default=0)
    parser.add_argument("-c", "--config", required=False, default="haproxy-agent.ini")
    parser.add_argument(
        "--log-level",
        required=False,
        default=None,
        help="one of " + ", ".join(sorted(LOG_LEVELS)) + ", overwrites the config",
    )
    parser.add_argument(
        "--log-file",
        required=False,
        default=None,
        help="log file, an empty value logs to stdout only",
    )
    parser.add_argument("module_path")
    args = parser.parse_args()

    main(
        args.hostname,
        args.port,
        args.module_path,
        args.config,
        log_level=args.log_level,
        log_file=args.log_file,
    )
