"""
A custom module whose check can not be called without arguments, it has to be
skipped at startup without running anything of it
"""

CONSTANT = "the agent never gets a weight out of this"


def check(weight):
    return weight


class NotACheck:
    pass
