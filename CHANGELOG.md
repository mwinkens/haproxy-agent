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
- `tests/test_module_loading.py` covers the rules for check modules: which names
  are allowed, which files may be executed and what a module may not touch.
- `check.general/strict_check_modules`: the agent exits when a configured check
  can not be loaded (default `1`). With `0` the agent keeps running and the
  unusable check contributes `fallback_weight` on every agent-check.
- `check.general/allowed_check_directories`: directories that may hold the real
  file of a check, so a third party check module can stay in its own directory
  and be symlinked into the check directory, as the READMEs of those checks
  suggest. Outside of these directories a symlink is still refused.
- `tests/test_nextcloud_check.py` installs a real third party check module the
  way its own README documents it, with a symlink, and covers all three cases:
  trusted symlink, untrusted symlink and `strict_check_modules = 0`.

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
- A custom check module is not executed at startup any more. Its `check()` is
  validated by signature instead, so a check that measures something on the
  machine does not run twice, and a check that blocks can not hold up the start
  of the agent. The return value is validated on every agent-check, where a
  wrong type degrades the weight to `fallback_weight`.
- Whether a check that can not be loaded stops the agent is a decision now, see
  the new `check.general/strict_check_modules`. The default stops the agent, the
  old behaviour of giving up on a single missing requirement of an optional check
  is available with `strict_check_modules = 0`.

### Security

- The names in `check.general/check_modules` are validated before the file system
  is touched. A configured name is a python identifier now, so a name like
  `../../etc/some-check` can no longer make the agent execute an arbitrary file
  with the privileges of the agent (root in the shipped service unit).
- A check file has to stay inside the check directory (or inside the buildin
  directory or a directory listed in the new `check.general/allowed_check_directories`),
  so a symlink in the check directory can not point the agent at a file somewhere
  else on the machine without being declared as trusted.
- **A configured check that can not be loaded does not silently disappear any
  more.** The weight of the remaining checks used to be sent as if nothing was
  missing, which fails open: a check that is there to drain an instance from the
  pool stops draining it. The agent now stops with a message naming the check and
  its reason, or, with `strict_check_modules = 0`, keeps the check and lets it
  fail into its `fallback_weight` on every agent-check.
- Check modules are imported as `haproxy_agent_checks.<name>` and never under
  their bare name. A file called `logging.py` in the check directory used to
  become the `logging` module of the whole process, which broke every later
  import and could be used to run code inside the agent.
- Names that would shadow a python standard library module (or `agent` itself)
  are rejected with a message that asks to rename the check file.

## [1.0.0]

- Initial implementation with the buildin `check_ram` and `check_load` modules,
  the weighted degradation stages for the load and the free ram and their
  combination. Not tagged yet.
