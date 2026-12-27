"""Proofs about the server's arithmetic with the Z3 solver (z3-solver, requirements-dev.txt).

A function is run as it is, with a `Number` in place of a float: its sums build Z3 terms, and every `if`, `min`, `max`
or chained comparison forks into both ways the solver finds possible. So a claim proved here holds for every number
through the shipped code, not for a formula typed a second time beside it. It works for arithmetic and comparisons
only: a function that turns its number into an int, a string or a dict key fails loudly."""
import math

import z3

_path: list = []  # the run under way, one at a time: [assumed, decisions to replay, decisions taken, conditions, ways left]


def _term(value):
    if isinstance(value, Number):
        return value.term
    if isinstance(value, Truth):
        return z3.If(value.term, 1, 0)
    return z3.IntVal(value) if isinstance(value, int) else z3.RealVal(repr(float(value)))


class Truth:
    def __init__(self, term):
        self.term = term

    def __bool__(self):
        assumed, replay, taken, conditions, left = _path
        if len(taken) < len(replay):
            value = replay[len(taken)]
        else:
            can = [_possible(*assumed, *conditions, self.term), _possible(*assumed, *conditions, z3.Not(self.term))]
            value = can[0]
            if all(can):
                left.append([*taken, False])
        taken.append(value)
        conditions.append(self.term if value else z3.Not(self.term))
        return value

    def __add__(self, other):  # sum() over comparisons counts the true ones
        return Number(_term(self)) + other

    __radd__ = __add__


class Number:
    def __init__(self, term):
        self.term = term

    def __add__(self, other):
        return Number(self.term + _term(other))

    def __sub__(self, other):
        return Number(self.term - _term(other))

    def __rsub__(self, other):
        return Number(_term(other) - self.term)

    def __mul__(self, other):
        return Number(self.term * _term(other))

    def __truediv__(self, other):
        real = z3.ToReal(self.term) if self.term.is_int() else self.term
        return Number(real / _term(other))

    __radd__, __rmul__ = __add__, __mul__

    def __neg__(self):
        return Number(-self.term)

    def __abs__(self):
        return Number(z3.If(self.term >= 0, self.term, -self.term))

    def __floor__(self):
        return Number(z3.ToInt(self.term))  # Z3's ToInt rounds down

    def __ceil__(self):
        return Number(-z3.ToInt(-self.term))

    def _compare(self, other, op):
        if isinstance(other, float) and math.isinf(other):
            return Truth(z3.BoolVal(op(0, other)))
        return Truth(op(self.term, _term(other)))

    def __lt__(self, other):
        return self._compare(other, lambda a, b: a < b)

    def __le__(self, other):
        return self._compare(other, lambda a, b: a <= b)

    def __gt__(self, other):
        return self._compare(other, lambda a, b: a > b)

    def __ge__(self, other):
        return self._compare(other, lambda a, b: a >= b)

    def __eq__(self, other):
        return self._compare(other, lambda a, b: a == b)

    def __ne__(self, other):
        return self._compare(other, lambda a, b: a != b)

    def __bool__(self):
        return bool(self != 0)


def real(name: str) -> Number:
    return Number(z3.Real(name))


def whole(name: str) -> Number:
    return Number(z3.Int(name))


def term(value):
    """The Z3 term of what a claim is made of: a Number, a comparison or a plain value."""
    if isinstance(value, (Number, Truth)):
        return value.term
    return z3.BoolVal(value) if isinstance(value, bool) else _term(value)


def _possible(*conditions) -> bool:
    solver = z3.Solver()
    solver.add(*conditions)
    answer = solver.check()
    if answer == z3.unknown:
        raise AssertionError(f'Z3 cannot tell: {solver.reason_unknown()}')
    return answer == z3.sat


def disproved(assumed: list, run, claim) -> str | None:
    """None when `claim(run())` holds for every value the `assumed` comparisons allow, on every way through `run`;
    otherwise the values that break it. `run` may run the same function twice, to compare two answers."""
    assumed = [term(a) for a in assumed]
    if not _possible(*assumed):
        raise AssertionError('nothing to prove: the assumptions contradict each other')
    left: list = [[]]
    while left:
        replay = left.pop()
        _path[:] = [assumed, replay, [], [], left]
        result = run()
        conditions = list(_path[3])
        holds = claim(result)  # its own comparisons are terms, not forks
        solver = z3.Solver()
        solver.add(*assumed, *conditions, z3.Not(term(holds)))
        if solver.check() != z3.unsat:
            return f'{solver.model()} gives {result}'
    return None


# Claims are written with these, as `and`, `or` and `not` would fork.
def both(*claims) -> Truth:
    return Truth(z3.And(*map(term, claims)))


def either(*claims) -> Truth:
    return Truth(z3.Or(*map(term, claims)))


def never(claim) -> Truth:
    return Truth(z3.Not(term(claim)))


def same(a, b) -> Truth:
    return Truth(term(a) == term(b))
