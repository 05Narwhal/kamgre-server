"""How people type a place's name, and how the stop list writes it.

Stop names are full of short forms ("Sl.Konjice", "Sp.Idrija", "Kranj ŽP"), people type long ones, half ones, ones
without č š ž, with a letter wrong, or in the other language. A query matches a name word by word, best first:

  EXACT   every query word is a word of the name
  PREFIX  ... or begins one (still typing)
  SHORT   ... or is the long form of one written with a dot ("slovenske" for "Sl."), beside a word that does match
  INSIDE  the text stands somewhere inside the name
  TYPO    a word found nowhere is a letter or two off a word of the name
"""
import json
import math
import re
import unicodedata
from bisect import bisect_left
from functools import lru_cache
from pathlib import Path
from typing import Iterable, NamedTuple, Optional

from . import mapping

# Letters and marks that taking the accents off leaves nothing of, as they are typed on any keyboard: without these
# "Weißenbach" was not found as "Weissenbach", nor "dell’Amata" as "dell'Amata".
_TYPED = str.maketrans({'đ': 'd', 'Đ': 'D', 'ß': 'ss', 'ẞ': 'SS', 'ł': 'l', 'Ł': 'L', 'ø': 'o', 'Ø': 'O', 'æ': 'ae', 'Æ': 'AE',
                        'œ': 'oe', 'Œ': 'OE', '’': "'", '‘': "'", '–': '-', '—': '-', '“': '"', '”': '"', '„': '"', '«': '"', '»': '"'})


# The way fold() reads letters: an index of addresses built another way is built again (searchbuild.stale).
FOLD = 2


def fold(text: str) -> str:
    """A name or a query as search compares it: without accents, in lower case."""
    # NFKD first: an en space or a full-width slash becomes the plain one.
    return mapping.fold(unicodedata.normalize('NFKD', text).translate(_TYPED))


EXACT, PREFIX, SHORT, INSIDE, TYPO = range(5)
_WORD = re.compile(r'[^\W_]+\.?')
# Too common to say which name a short form stands for: "cesta sl." is not yet Slovenska.
_GENERIC = {'cesta', 'ulica', 'trg', 'pri', 'nad', 'pod', 'sola', 'dom', 'postaja'}
# Short forms written without a dot, and what they stand for: either side of a pair finds the other.
_PHRASES = [(('ap',), ('avtobusna', 'postaja')), (('zp',), ('zelezniska', 'postaja')), (('os',), ('osnovna', 'sola')),
            (('zd',), ('zdravstveni', 'dom')), (('gd',), ('gasilski', 'dom'))]
# Words that ask for a kind of station rather than name a place; the single ones only at the end ("Železniška cesta").
_KINDS = [(('zelezniska', 'postaja'), 'rail'), (('railway', 'station'), 'rail'), (('train', 'station'), 'rail'),
          (('avtobusna', 'postaja'), 'bus'), (('bus', 'station'), 'bus'), (('zelezniska',), 'rail'), (('avtobusna',), 'bus')]


# A long form still being typed already means its short form: "Kranj avtob" is on the way to "Kranj AP". The rail ones
# also mean the railway station that is named by its town alone ("Kranj zele").
_TYPING = [(('avtobusna', 'postaja'), 'ap', False), (('bus', 'station'), 'ap', False), (('zelezniska', 'postaja'), 'zp', True),
           (('railway', 'station'), 'zp', True), (('train', 'station'), 'zp', True), (('zdravstveni', 'dom'), 'zd', False),
           (('osnovna', 'sola'), 'os', False), (('gasilski', 'dom'), 'gd', False)]


def _typing(typed: tuple) -> tuple[list, list]:
    """The query with a long form that is still being typed read as its short form, and what is left of it without
    that for a railway station."""
    texts = tuple(w for w, _ in typed)
    variants, rail = [], []
    for long, short, station in _TYPING:
        for n in range(1, len(long) + 1):
            tail, rest = texts[-n:], typed[:-n]
            if len(tail) == n and tail[:-1] == long[:n - 1] and long[n - 1].startswith(tail[-1]) and tail != long \
                    and any(len(w) >= 3 for w, _ in rest):
                variants.append((*rest, (short, False)))
                if station:
                    rail.append(rest)
    return variants, rail


@lru_cache(maxsize=65536)
def words(name: str) -> tuple[tuple[str, bool], ...]:
    """The words of a name, folded, each with whether it is written with a dot."""
    return tuple((w.rstrip('.'), w.endswith('.')) for w in _WORD.findall(fold(name or '')))


class Vocabulary:
    """Every word of the names we know, to tell a word still being typed from a misspelt one; and which names have
    which word, so that a keystroke reads only the names that can answer it."""

    def __init__(self, names: Iterable[str]):
        self.folded: dict[str, str] = {}
        self.having: dict[str, set[str]] = {}  # word -> names; a word written with a dot as "sl."
        for name in names:
            self.folded[name] = fold(name)
            for w, dotted in words(name):
                self.having.setdefault(w, set()).add(name)
                if dotted:
                    self.having.setdefault(f'{w}.', set()).add(name)
        self.sorted = sorted(w for w in self.having if not w[0].isdigit() and not w.endswith('.'))
        self.numbers = sorted(w for w in self.having if w[0].isdigit() and not w.endswith('.'))
        self.by_length: dict[int, list[tuple[str, int]]] = {}
        for w in self.sorted:
            self.by_length.setdefault(len(w), []).append((w, _letters(w)))

    def with_word(self, word: str, fixes: dict) -> set[str]:
        """Names with a word that `word` matches in any way (_word_match)."""
        out: set[str] = set()
        if word[0].isdigit():
            out |= self.having.get(word, set())
        else:
            for i in range(bisect_left(self.sorted, word), len(self.sorted)):
                if not self.sorted[i].startswith(word):
                    break
                out |= self.having[self.sorted[i]]
            for end in range(1, len(word)):
                out |= self.having.get(f'{word[:end]}.', set())
        for other in fixes.get(word, ()):
            out |= self.having[other]
        return out

    def has(self, word: str) -> bool:
        """A known word, or the start of one."""
        at = bisect_left(self.sorted, word)
        return at < len(self.sorted) and self.sorted[at].startswith(word)

    def near(self, word: str) -> dict[str, int]:
        """Known words a letter (two from eight letters) from `word`, with how far each is."""
        limit = 2 if len(word) >= 8 else 1
        letters, out = _letters(word), {}
        for length in range(len(word) - limit, len(word) + limit + 1):
            for other, theirs in self.by_length.get(length, ()):
                # A change brings or takes at most two kinds of letter: a cheap test before the full one.
                if (letters ^ theirs).bit_count() <= 2 * limit and (d := _distance(word, other, limit)) <= limit:
                    out[other] = d
        return out


def _letters(word: str) -> int:
    """The set of a word's letters, as bits."""
    out = 0
    for c in word:
        out |= 1 << (ord(c) & 63)
    return out


def _distance(a: str, b: str, limit: int) -> int:
    """Letters added, left out, changed or swapped with their neighbour; anything above `limit` is limit + 1."""
    before: list[int] = []
    last = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        row = [i]
        for j, y in enumerate(b, 1):
            d = min(last[j] + 1, row[j - 1] + 1, last[j - 1] + (x != y))
            if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                d = min(d, before[j - 2] + 1)
            row.append(d)
        if min(row) > limit and min(last) > limit:
            return limit + 1
        before, last = last, row
    return min(last[-1], limit + 1)


def _replaced(sequence: tuple, old: tuple, new: tuple) -> Optional[tuple]:
    for i in range(len(sequence) - len(old) + 1):
        if tuple(w for w, _ in sequence[i:i + len(old)]) == old:
            return sequence[:i] + tuple((w, False) for w in new) + sequence[i + len(old):]
    return None


class Query:
    def __init__(self, q: str, vocabulary: Vocabulary):
        self.needle = fold(q.strip())
        typed = words(q)
        self.kind = None
        for phrase, kind in _KINDS:
            texts = tuple(w for w, _ in typed)
            at = len(texts) - len(phrase) if len(phrase) == 1 else next(
                (i for i in range(len(texts)) if texts[i:i + len(phrase)] == phrase), -1)
            if at < 0 or texts[at:at + len(phrase)] != phrase:
                continue
            rest = typed[:at] + typed[at + len(phrase):]
            if any(len(w) >= 3 for w, _ in rest):
                typed, self.kind = rest, kind
                break
        # The other ways of saying the same: a short form written out or back, the place's other names.
        self.variants = [typed]
        for short, long in _PHRASES:
            for old, new in ((short, long), (long, short)):
                if other := _replaced(typed, old, new):
                    self.variants.append(other)
        self.variants += [words(a) for a in sorted(other_names(self.needle))]
        for i in range(1, len(typed)):  # both names typed, as maps write them: "Koper / Capodistria"
            first, second = typed[:i], typed[i:]
            if ' '.join(w for w, _ in second) in other_names(' '.join(w for w, _ in first)):
                self.variants += [first, second]
        # Still typing the words for a kind of stop: these match as a word begun does, no better.
        self.typing, self.typing_rail = _typing(words(q))
        # A word no name has, nor begins one with: a typing error. A three-letter one only beside a word that is right.
        right = any(vocabulary.has(w) for w, _ in typed if len(w) >= 3)
        self.fixes = {w: vocabulary.near(w) for w, _ in typed
                      if len(w) >= (3 if right else 4) and not w[0].isdigit() and not vocabulary.has(w)}
        # The names that can answer: those with a match for every word of one variant, or holding the text itself.
        self.candidates = {name for name, folded in vocabulary.folded.items() if self.needle in folded}
        for variant in (*self.variants, *self.typing, *self.typing_rail):
            sets = [vocabulary.with_word(w, self.fixes) for w, _ in variant]
            if sets:
                self.candidates |= set.intersection(*sets)
        self.known = vocabulary.folded

    def match(self, name: str, rail: bool = False) -> Optional[int]:
        """How well a name answers this query (EXACT best), or None. `rail`: the name is a railway station's."""
        if name not in self.candidates and name in self.known:
            return None
        own = words(name)
        best = None
        for variant in self.variants:
            found = _assign(variant, own, self.fixes)
            if found is not None and (best is None or found < best):
                best = found
        for variant in (*self.typing, *(self.typing_rail if rail else ())):
            found = _assign(variant, own, self.fixes)
            if found is not None and (best is None or max(found, PREFIX) < best):
                best = max(found, PREFIX)
        if (best is None or best > INSIDE) and self.needle in fold(name):
            return INSIDE
        return best


def _word_match(query: tuple[str, bool], name: tuple[str, bool], fixes: dict) -> Optional[tuple[int, int]]:
    """(class, tie break) of one query word against one name word."""
    q, q_dotted = query
    n, n_dotted = name
    if q == n:
        return (EXACT, 0) if q_dotted or not n_dotted else (PREFIX, 0)
    if q[0].isdigit() or n[0].isdigit():
        return None
    if n.startswith(q):
        return PREFIX, 0
    if n_dotted and q.startswith(n):
        return SHORT, 1 if len(n) == 1 else 0  # "s." could be Spodnja, Srednja or Slovenska
    if n in fixes.get(q, ()):
        return TYPO, fixes[q][n]
    return None


def _assign(query: tuple, name: tuple, fixes: dict) -> Optional[int]:
    """Each query word to a name word of its own: the worst class used, None when a word finds none."""
    if not query or len(query) > len(name):  # every query word needs a name word of its own
        return None
    options = sorted((m, i, j) for i, q in enumerate(query) for j, n in enumerate(name) if (m := _word_match(q, n, fixes)))
    taken: dict[int, int] = {}
    used = set()
    for (cls, _), i, j in options:
        if i not in taken and j not in used:
            taken[i] = cls
            used.add(j)
    if len(taken) < len(query):
        return None
    # A short form counts only beside a place word that matches as typed.
    if SHORT in taken.values() and not any(c <= PREFIX and len(query[i][0]) >= 3 and query[i][0] not in _GENERIC for i, c in taken.items()):
        return None
    return max(taken.values())


def corrected(q: str, vocabulary: Vocabulary, seen: Iterable[str] = ()) -> Optional[str]:
    """`q` with its one misspelt word put right, for the geocoders: a word of five letters or more that no name has,
    nor any of `seen` (the words of what the geocoders did find), a single letter from a single known word. A different
    ending is grammar, not a typing error ("Dunajska", "Dunajsko"). The rest stays as typed; numbers are never touched."""
    seen = set(seen)
    fixed = []
    for match in re.finditer(r'[^\W\d_]{5,}', q):
        word = fold(match[0])
        if vocabulary.has(word) or any(other.startswith(word) for other in seen):
            continue
        near = [w for w, d in vocabulary.near(word).items() if d == 1 and w[:-1] != word[:-1] and w != word[:-1]]
        if len(near) > 1:
            return None
        fixed += [(match, w) for w in near]
    if len(fixed) != 1:
        return None
    match, word = fixed[0]
    if match[0][0].isupper():
        word = word[0].upper() + word[1:]
    return q[:match.start()] + word + q[match.end():]


# ---------------------------------------------------------------- what places are called (OpenStreetMap)

PLACE_NAMES = Path(__file__).resolve().parent / 'data' / 'place_names.json'  # scripts/build-place-names.py
FULL_NAME_METERS = 8000  # a short form is written out after a settlement this near the stop


class Place(NamedTuple):
    latitude: float
    longitude: float
    home: bool  # in Slovenia
    kind: str  # OSM place: city, town, village, hamlet or suburb
    local: str  # as the place calls itself
    slovene: str
    names: frozenset[str]  # folded; not the Croatian ones of places abroad


@lru_cache(maxsize=1)
def places() -> tuple[Place, ...]:
    out = []
    for latitude, longitude, country, kind, *given in json.loads(PLACE_NAMES.read_text(encoding='utf-8'))['places']:
        given += [''] * (6 - len(given))
        parts = [[n.strip() for n in re.split(r' / |/', name) if n.strip()] for name in given]
        local = parts[0][0]
        slovene = parts[1][0] if parts[1] else local
        if country != 'SI':  # "Celovec ob Vrbskem jezeru" is Celovec
            slovene = re.split(r' (?:ob|na) ', slovene)[0]
        # Mariazell is "Celje" in Croatian, and nobody who types that means it.
        known = {fold(n) for of in (parts if country == 'SI' else parts[:5]) for n in of} | {fold(slovene)}
        out.append(Place(latitude, longitude, country == 'SI', kind, local, slovene, frozenset(known)))
    return tuple(out)


@lru_cache(maxsize=1)
def _by_name() -> dict[str, list[Place]]:
    out: dict[str, list[Place]] = {}
    for place in places():
        for name in place.names:
            out.setdefault(name, []).append(place)
    return out


def other_names(q: str) -> set[str]:
    """What else the places called `q` are called: "Capodistria" is Koper. The whole query must be a name."""
    typed = fold(q.strip())
    by_name = _by_name()
    return {n for place in by_name.get(typed, ()) for n in place.names if n != typed
            # Monfalcone is "Tržič" in Slovene, and Tržič is a town of Slovenia: not what "Monfalcone" asks for.
            and (place.home or not any(p.home for p in by_name[n]))}


TOWN_ABROAD_METERS = 10_000  # a stop this near answers for the town abroad


def town_abroad(q: str, stations: Iterable[dict]) -> tuple[Optional[dict], Optional[int]]:
    """The city or town abroad called `q` as a search result, when none of `stations` (those found) is there to answer
    for it ("Celovec"), and where it belongs: first (0); third where a place in Slovenia has the name too (2); last if
    that one abroad is only a town (None)."""
    typed = fold(q.split('/')[0].strip())  # "Celovec / Klagenfurt", as the result itself is named
    found = _by_name().get(typed, ())
    abroad = [p for p in found if not p.home and p.kind in ('city', 'town')]
    if not abroad:
        return None, None
    place = min(abroad, key=lambda p: (p.kind != 'city', math.hypot(p.latitude - 46.05, p.longitude - 14.5)))
    if any(_meters(place, s['latitude'], s['longitude']) <= TOWN_ABROAD_METERS for s in stations):
        return None, None
    name = place.local if fold(place.slovene) == fold(place.local) else f'{place.slovene} / {place.local}'
    at = 0 if not any(p.home for p in found) else 2 if place.kind == 'city' else None
    return {'id': f'town-abroad:{place.latitude},{place.longitude}', 'name': name, 'detail': None, 'category': 'town',
            'kind': 'address', 'latitude': place.latitude, 'longitude': place.longitude}, at


def _meters(place: Place, latitude: float, longitude: float) -> float:
    return math.hypot((place.latitude - latitude) * 110_574, (place.longitude - longitude) * 77_000)


@lru_cache(maxsize=1)
def _settlements() -> dict[tuple[int, int, str], list[tuple[tuple[str, ...], Place]]]:
    """Slovenia's settlements by (number of words, position of a word, the word)."""
    out: dict = {}
    for place in places():
        if place.home:
            own = tuple(w for w, _ in words(place.slovene))
            for i, word in enumerate(own):
                out.setdefault((len(own), i, word), []).append((own, place))
    return out


@lru_cache(maxsize=16384)
def full_name(name: str, latitude: float, longitude: float) -> str:
    """A stop's name with its short forms written out where that is certain: the short form and the words beside it
    are exactly one settlement near the stop ("Sl.Konjice" is "Slovenske Konjice"; "Sele/Sl.Gradcu" stays)."""
    tokens = list(_WORD.finditer(name))
    for length in range(min(6, len(tokens)), 1, -1):
        for start in range(len(tokens) - length + 1):
            run = tokens[start:start + length]
            # A dash joins the words of one name ("Srednja vas - Goriče"), which its first two must not be read apart from.
            if any(name[a.end():b.start()].strip() not in ('', '-') for a, b in zip(run, run[1:])):
                continue
            typed = [(fold(t[0].rstrip('.')), t[0].endswith('.')) for t in run]
            anchor = next((i for i, (w, dotted) in enumerate(typed) if not dotted and len(w) >= 3), None)
            if anchor is None or not any(dotted for _, dotted in typed):
                continue
            found = {
                place.slovene for own, place in _settlements().get((length, anchor, typed[anchor][0]), ())
                if all(full.startswith(w) and len(full) > len(w) if dotted else full == w for (w, dotted), full in zip(typed, own))
                and _meters(place, latitude, longitude) <= FULL_NAME_METERS
            }
            if len(found) == 1:
                return full_name(name[:run[0].start()] + found.pop() + name[run[-1].end():], latitude, longitude)
    return name
