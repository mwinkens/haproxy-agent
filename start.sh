#!/bin/bash
# Starts the agent with its buildin checks
#
# PYTHON_BIN selects the interpreter, it is needed when the service runs with
# another python than the one on the PATH of the calling shell

set -euo pipefail

cd "$(dirname "$0")"
exec "${PYTHON_BIN:-python3}" agent.py -c haproxy-agent.ini buildins
