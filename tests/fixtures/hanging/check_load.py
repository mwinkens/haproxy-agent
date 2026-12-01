"""
A check module that never answers in time: the agent must not wait for it
"""

import time


def check_load():
    time.sleep(30)
    return 0.0, 0.0, 0.0
