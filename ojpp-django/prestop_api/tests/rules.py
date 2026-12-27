"""What every test_rules_*.py shares. A rule is one plain sentence (the comment above the test) about what the server
promises, checked over every input there is, or over many generated ones (hypothesis, requirements-dev.txt).

The normal run has a fixed seed, so it is the same every time. `yarn test:rules-long-server` sets PRESTOP_RULES_SEED
to a random one and multiplies the number of cases by PRESTOP_RULES_SCALE; a failure prints the smallest case it
found, and running again with that seed shows it again.
"""
import math
import os

from hypothesis import HealthCheck, seed, settings

SEED = int(os.environ.get('PRESTOP_RULES_SEED') or 20261227)
SCALE = float(os.environ.get('PRESTOP_RULES_SCALE') or 1)


def cases(count: int = 60):
    """Decorates a @given test: `count` cases in the normal run, more in the long one."""
    config = settings(max_examples=math.ceil(count * SCALE), deadline=None, database=None, print_blob=True,
                      suppress_health_check=[HealthCheck.too_slow])
    return lambda test: seed(SEED)(config(test))


def breaking(inputs, holds, keep: int = 5) -> list:
    """For loops over every input: the first few that break, so that one assertion covers millions of values."""
    bad = []
    for value in inputs:
        if not holds(value):
            bad.append(value)
            if len(bad) >= keep:
                break
    return bad
