"""
Asks the agent one agent-check and prints the weight it answered

This is what haproxy does every agent-inter seconds, so it is handy to test an
installation by hand:

    python3 tests/agent_client.py -host 127.0.0.1 -p 3000

The host and the port may also be given with the HOST and PORT environment
variables, the command line wins. It exits non zero when the agent can not be
reached or answers something that is not a weight.
"""

import argparse
import os
import socket
import sys
import time

WEIGHT_ANSWER = "%\n"


def read_agent_answer(host: str, port: int, timeout: float = 5.0) -> str:
    """
    One agent-check, returning the raw answer of the agent
    """
    with socket.create_connection((host, port), timeout=timeout) as connection:
        connection.sendall(b"check\n")
        return connection.recv(102).decode("utf-8")


def wait_for_agent(host: str, port: int, wait_seconds: float = 15.0) -> str:
    """
    Retries until the agent answers, instead of hoping that it booted in time
    """
    deadline = time.time() + wait_seconds
    last_error = None
    while time.time() < deadline:
        try:
            return read_agent_answer(host, port, timeout=2)
        except (OSError, UnicodeDecodeError) as error:
            last_error = error
            time.sleep(0.2)
    raise TimeoutError(
        f"the agent on {host}:{port} did not answer within {wait_seconds}s: "
        f"{last_error}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(prog="haproxy-agent-client")
    parser.add_argument(
        "-host", "--hostname", default=os.environ.get("HOST", "127.0.0.1")
    )
    parser.add_argument(
        "-p",
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "3000")),
    )
    parser.add_argument(
        "-w",
        "--wait",
        type=float,
        default=15.0,
        help="seconds to wait for the agent to come up",
    )
    parser.add_argument(
        "--no-validate",
        action="store_true",
        help="do not check that the answer is a weight",
    )
    args = parser.parse_args()

    try:
        answer = wait_for_agent(args.hostname, args.port, wait_seconds=args.wait)
    except (OSError, TimeoutError, UnicodeDecodeError) as error:
        print(f"the agent did not answer: {error}", file=sys.stderr)
        return 1

    sys.stdout.write(answer)

    if args.no_validate:
        return 0

    if not answer.endswith(WEIGHT_ANSWER):
        print(
            f"the agent did not answer a weight, it answered {answer!r}",
            file=sys.stderr,
        )
        return 1

    weight = answer.strip()[:-1]
    if not weight.isdigit() or not 0 <= int(weight) <= 100:
        print(
            f"the agent answered an invalid weight {answer!r}",
            file=sys.stderr,
        )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
