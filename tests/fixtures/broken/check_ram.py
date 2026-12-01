"""
Breaks the plugin contract: the real check_ram returns a bare state integer when
it can not read /proc/meminfo
"""


def check_ram(warning_threshold, critical_threshold, percent, verbosity, nocache):
    return 2
