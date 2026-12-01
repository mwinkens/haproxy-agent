# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `check.general/fallback_weight`: the weight that is sent to haproxy when a
  check can not be performed. It defaults to `check.general/min_weight`, so a
  failing agent drains its own instance instead of leaving haproxy without an
  answer.
- `check.general/check_timeout`: seconds a single check may take before it is
  abandoned and its `fallback_weight` is used. Defaults to 2 seconds.
- `[logging]` configuration section with `level` and `file`, plus the
  `--log-level` and `--log-file` command line options and the `LOG_LEVEL` and
  `LOG_FILE` environment variables. The log file is rotated now.
- Unit and resilience tests (`python -m unittest discover -s tests`), they cover
  the weight calculation, the configuration validation and the failure paths of
  the check modules.
- `tests/agent_client.py` as a replacement for `tests/test_client.py`. It waits
  for the agent, validates the answer and exits non zero on a broken agent.

### Changed

- **The agent answers every agent-check.** A check module that raises, returns
  an unexpected result or hangs no longer closes the connection without an
  answer. An empty answer makes haproxy mark the server as completely down,
  which is the opposite of what this agent is built for.
- The agent answers `check_ram` results that violate the `[message, state]`
  contract (the buildin plugin does this when it can not read `/proc/meminfo`)
  with the `fallback_weight` instead of crashing the handler.
- The configuration is parsed and validated once at startup. Missing sections
  fall back to the documented defaults and a configuration that can not be
  calculated with (a `degrading_threshold` on `max_weight` would divide by zero)
  exits with a readable message instead of breaking every check.
- The server is threaded now, so one slow check can not stall the agent-checks
  of the other haproxy instances.
- `port = 0` in `[server]` is accepted again as the "not configured" value, the
  port of the command line is used then. Out of range ports still stop the
  agent, with a message that names both ways to fix it.
- Every log message uses the logging string interpolation. Before, messages with
  keyword arguments (`logger.warning("{path} ...", path=...)`) raised a
  `TypeError`, which killed the agent on start for some code paths.
- `check.load/min_weight` defaults to `1` in the code too, as documented in the
  README and shipped in `haproxy-agent.ini`.
- The buildin checks are looked up next to `agent.py` instead of next to the
  working directory of the caller, so a service unit without `WorkingDirectory`
  does not lose them.
- The continuous integration runs on Python 3.12 and 3.13, Python 3.9 is no
  longer supported (its builds are gone from the GitHub runners).

## [1.0.0]

- Initial implementation with the buildin `check_ram` and `check_load` modules,
  the weighted degradation stages for the load and the free ram and their
  combination. Not tagged yet.
