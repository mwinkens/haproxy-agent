"""
A healthy machine: 100 % of the ram are free
"""


def check_ram(warning_threshold, critical_threshold, percent, verbosity, nocache):
    return ["RAM OK: 100% ram free|memused=0;16000;", 0]
