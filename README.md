# Haproxy Agent
[![Tests](https://github.com/mwinkens/haproxy-agent/actions/workflows/test.yaml/badge.svg?branch=main)](https://github.com/mwinkens/haproxy-agent/actions/workflows/test.yaml)
[![contributions welcome](https://img.shields.io/badge/contributions-welcome-brightgreen.svg?style=flat)](https://github.com/mwinkens/haproxy-agent/issues)

Simple agent for haproxy to gradually degrade a service if it's ram or load is reaching its limits

## Getting started

You can start this agent simply by calling

```commandline
python agent.py -host <your host/localhost> -p <port> /path/to/modules
```

This agent comes with buildin modules under `buildins`, which you need to initialize with

```commandline
git submodule update --init
```

## Weighting

The weights of the agent are configurable. In the following you can see the default values, but you may need to adjust this for your needs in the `haproxy-agent.ini` configuration file. 

### Load profile:

![haproxy-agent-load](https://github.com/mwinkens/haproxy-agent/assets/104770531/8720df1c-667f-46f7-812d-906f937dc8b9)

Notes:
- Why is the minimum weight 1 and not 0? A high load shouldn't cause the instances to go into the drain state. The drain state is caused by a weight of 0 and an instance isn't allowing any new connections. If all your nodes experience a high load this might cause users to not find any available instances.
- Why allow for more than 100% load? Because sometimes a service is just busy, calculating, installing updates and this shouldn't kick out the instance completly

The number of new connections an instance will get is not only determined by its weight but also by the weight of all other instances.

### Ram profile:

![haproxy-agent-ram](https://github.com/mwinkens/haproxy-agent/assets/104770531/ad01ce98-94a6-4f10-81e9-b8d2395fc686)

Notes:
- Why do you have a threshold, where you set the weight to 0 and start draining the instance? Because 5% of the ram is reserved for a system administrator to intervene, check logs and be able to run commands. As soon as all of the ram is taken this will get significantly harder.

### Combination:
In order to combine all checks the minimum is taken. For example, if you instance is not high loaded, but has no ram left, it shouldn't allow new connections.

## Daemon installation

This agent can be run as a daemon.

For Ubuntu (or other linux):

### Packages

```commandline
apt install gcc build-base linux-headers
git submodule update --init
pip install -r buildins/requirements.txt
```

Note: The python dependencies are only comming from the buildins.

### Installer

Just run `sudo ./install-service.sh` in the **root directory** of this repository.

The service starts `start.sh`, which runs the agent with the `python3` on the
`PATH`. Set `PYTHON_BIN` there (or in `haproxy-agent.conf`) if the buildin
requirements were installed into another interpreter.

### Install Manually

- Edit the `haproxy-agent.service` file for your needs
  - Adjust `WorkingDirectory` and `ExecStart`
- link the service file with

```commandline
ln -s /path/to/haproxy-agent.service /etc/systemd/system/haproxy-agent.service
```

- reload the daemons with `systemctl daemon-reload`
- start the agent with `systemctl start haproxy-agent`

Additional Notes for manual installation:

If you want to install this repository at another place, you have to change the symlink and
the `haproxy-agent.service` file!

This agent starts with the default buildins as defined in `start.sh`.

## Configure HAproxy

According to this [guide](https://www.haproxy.com/blog/how-to-enable-health-checks-in-haproxy#agent-health-checks)
you can simply add the agent-check configurations for haproxy:

```
backend webservers
  balance roundrobin
  server server1 192.168.123.123:443 check  weight 100  agent-check agent-inter 5s  agent-addr 192.168.123.123  agent-port 3000
```

Note, that the agent-addr is the same as the servers address, as it runs on the server, but the agent port differs!

Find more for the server configuration [in the official documentation](https://www.haproxy.com/documentation/aloha/latest/load-balancing/health-checks/agent-checks/#configure-the-servers)

## Configure HAproxy-Agent

The haproxy-agent comes with a variety of configuration options. These are all defined in `haproxy-agent.ini`.

### Start options

The program itself has just a few start options, where every argument except of the module path are optional.
The agent comes with its own buildin modules, do you can use `buildins` for this.

```
python3 agent.py -host 0.0.0.0 -p 3000 -c haproxy-agent.ini buildins
```

Every option except of the module path may also be given in the configuration
file. Options given on the command line overwrite the configuration file, the
`LOG_LEVEL` and `LOG_FILE` environment variables (see `haproxy-agent.conf`) sit
in between:

```
python3 agent.py --log-level DEBUG --log-file /var/log/haproxy-agent/agent.log buildins
```

Note: The arguments directly given to the agent overwrite the haproxy-agent.ini file configuration!

### Variables

Description of the variables in the haproxy-agent.ini file:

| section       | variable                     | default | description                                                                                                                                                                   |
|---------------|------------------------------|---------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| server        | host                         | 0.0.0.0 | Binding host of the agent                                                                                                                                                     |
|               | port                         | 3000    | Binding port of the agent                                                                                                                                                     |
| check.general | max_weight                   | 100     | Maximum weight the agent sends to the haproxy. This setting clips every other maximum weight!                                                                                 |
|               | min_weight                   | 0       | Minimum weight the agent sends to the haproxy. This setting clips every other minimum weight! Set to 1 if you don't want to go into the drain state of haproxy ever!          |
|               | fallback_weight              | min_weight | Weight the agent sends when a check can not be performed, e.g. because the check module raises, returns an unusable result or runs into `check_timeout`. Defaults to `min_weight`, so a broken agent drains its own instance. |
|               | check_timeout                | 2       | Seconds a single check may take before the agent abandons it and uses `fallback_weight` for it. Set it to 0 to wait forever. Keep it below the `agent-inter` of your haproxy backend! |
|               | strict_check_modules         | 1       | The agent exits when a configured check can not be loaded. Set it to 0 to keep it running, the unusable check then always degrades to `fallback_weight` instead of silently disappearing from the weight calculation. |
|               | allowed_check_directories    | unset   | Comma separated directories that may hold the real file of a check, e.g. the directory of a module that is symlinked into the check directory. Outside these directories a symlink is refused. |
| check.load    | weight                       | 100     | Start weight of the load check for calculations                                                                                                                               |
|               | min_weight                   | 1       | Minimum weight the load check can return. The default is set to 1, so high loads don't cause every server to drain                                                            |
|               | max_weight                   | 100     | Maximum weight the load check can return                                                                                                                                      |
|               | degrading_threshold          | 50      | Load percentage, at which stage 1 weight loss starts                                                                                                                          |
|               | degraded_weight              | 50      | Start weight of stage 1 weight loss                                                                                                                                           |
|               | high_load_degraded_threshold | 80      | Load percentage, at which stage 2 weight loss starts                                                                                                                          |
|               | high_load_degraded_weight    | 20      | Start weight of stage2 weight loss                                                                                                                                            |
|               | fully_degraded_threshold     | 120     | Load percentage at which the weight is 0. Please note, that check.general/min_weight and check.load/min_weight can clip the weight, so weight 0 might not be returned!        |
| check.ram     | weight                       | 100     | Start weight of the ram check for calculations                                                                                                                                |
|               | min_weight                   | 0       | Minimum weight the ram check can return. The default is set to 0, so high ram usage can cause servers to drain                                                                |
|               | degrading_threshold          | 30      | Start degrading at 30% **free ram** left                                                                                                                                      |
|               | degraded_weight              | 50      | Start weight of ram weight loss                                                                                                                                               |
|               | fully_degraded_threshold     | 5       | **Free ram** percentage at which the weight is 0. Please note, that check.general/min_weight and check.ram/min_weight can clip the weight, so weight 0 might not be returned! |
| logging       | level                        | WARNING | One of `CRITICAL`, `ERROR`, `WARNING`, `INFO`, `DEBUG`. Overwritten by `--log-level` and the `LOG_LEVEL` environment variable                                                 |
|               | file                         | haproxy-agent.log | Log file, a relative path is taken from the working directory of the agent. An empty value logs to stdout only. Overwritten by `--log-file` and the `LOG_FILE` environment variable. The file is rotated after 1 MB and keeps 3 backups |

### Failure behaviour

Haproxy treats an agent that does not answer as a dead server, so the agent
answers **every** connection with a weight:

- A check module that raises, returns an unusable result (the ram plugin does
  so when it can not read `/proc/meminfo`) or does not answer within
  `check_timeout` contributes the `fallback_weight`.
- A custom module that does not provide a `check()` returning an `int` is
  skipped at startup, the remaining checks still run.
- A configuration the weights can not be calculated from (for example a
  `degrading_threshold` on `max_weight`, which would divide by zero) stops the
  agent at startup with a message naming the option, instead of failing every
  single check.

Since all weights are combined by their minimum, one failing check degrades the
instance to the `fallback_weight` while the healthy checks can still raise it
again. Set `fallback_weight` to `1` if a broken check should never drain the
instance completely.

## Writing a check module

A check module is a single python file in the directory you give the agent on the
command line, for example `checks/check_disk.py` for the module name `check_disk`
in `check.general/check_modules`.

```python
"""
A check module that weighs the free space of the /var partition
"""

import shutil


def check():
    """
    The weight for this check, the agent takes the minimum of all checks
    """
    free = shutil.disk_usage("/var").free / shutil.disk_usage("/var").total
    return int(free * 100)
```

The rules the agent enforces:

- The module name is a valid python identifier, it may not contain a path and it
  may not be the name of a python module (`logging`, `os`, ...) because the check
  would shadow it. The agent refuses to start on such a name.
- The file stays inside the check directory. A third party check module that
  lives in its own directory can be symlinked into the check directory, but the
  real file then has to be listed in `check.general/allowed_check_directories`;
  a symlink into a directory nobody declared as trusted is not followed.
- The module has to provide a `check()` the agent can call without arguments.
- `check()` returns an `int` weight, `bool` does not count as one. Anything else
  is treated as a failed check.
- `check()` is called once per agent-check and has to return within
  `check.general/check_timeout`. A check that raises, hangs or returns garbage
  contributes `check.general/fallback_weight`. A check that talks to another
  service has to keep its own timeout below `check_timeout`, otherwise the agent
  abandons it before it can report what it learned.
- If one of the configured checks can not be loaded the agent refuses to start,
  because an agent that weighs with a part of its checks looks healthy while it
  ignores the missing one. `check.general/strict_check_modules = 0` turns that
  into the tolerant behaviour: the unusable check reports `fallback_weight` on
  every agent-check and the other checks keep working.
- The weight is clipped to `check.general/min_weight` and `max_weight`, the
  minimum over all checks is what haproxy gets.

`check_ram` and `check_load` are the two buildin checks and are named after their
functions, not after their file names: they do not provide `check()`, they are
weighted by the stages in `[check.ram]` and `[check.load]` instead.

Please note that a check module runs with the privileges of the agent and inside
its process, there is no sandbox. Keep the check directory owned by root (or by
the user of the service) and never let anybody else write into it.

## Testing an installation

Ask the agent the same way haproxy does it:

```commandline
python3 tests/agent_client.py -host 127.0.0.1 -p 3000
```

It waits for the agent, prints the answer and exits non zero when the agent is
unreachable or answers something else than a weight. `HOST` and `PORT`
environment variables are honoured too.

The test suite of the agent itself needs no dependencies:

```commandline
python3 -m unittest discover -s tests -p "test_*.py"
```

## License

See license file

## Author

Marvin Winkens <m.winkens@fz-juelich.de>
