"""
A check module that raises, e.g. because /proc is not mounted
"""


def check_load():
    raise RuntimeError("/proc/loadavg disappeared")
