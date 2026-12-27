"""Addresses and institutions from our own index (searchbuild.py), asked beside the geocoders (places.py).

Every word typed must be found in a result, and one of them in its name, not only in its town. A result is *sure*
when each word is a whole word of it or a known short form (the last may still be being typed) and it has the house
number asked for or all of its name was typed: those go before everything the geocoders say. The rest are ranked with
the geocoders' answers. No index, or one that cannot be read, is no results: search is then as without it.
"""
import logging
import math
import os
import re
import sqlite3
import threading
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple, Optional

from django.conf import settings

from . import names, searchbuild

logger = logging.getLogger(__name__)
MAX_SURE = 12
MAX_OTHER = 6
MAX_CANDIDATES = 1500  # streets read for a query without a house number, the largest places first
# Words of street names that people shorten ("c.", "ul"): the start of one stands for it.
_STREET_WORDS = ('cesta', 'ulica', 'trg', 'pot', 'naselje', 'nabrezje', 'svetega', 'sveta')
_SKIPPED = {'slovenija', 'slovenia', 'st', 'stevilka', 'hs'}  # typed, and in no name
# A number with a dot before a word is part of a name ("Cesta 4. julija"), never a house number.
_ORDINAL = re.compile(r'\b\d+\.\s*(?=[^\W\d_])')
_NUMBER = re.compile(r'(\d{1,3})([a-z]?)')

WHOLE, HALF = 0, 1
_local = threading.local()
_warned: set = set()


class Asked(NamedTuple):
    words: tuple[str, ...]  # folded, in the order typed, without the house number
    number: Optional[tuple[int, str]]
    name_only: bool = False  # the only number read as part of a name ("Cesta 4 julija"): a street's whole name or nothing


def parse(q: str) -> list[Asked]:
    """The query as the index reads it, with each way of writing a short phrase out ("zd" and "zdravstveni dom")."""
    typed = [w for w, _ in names.words(q) if w not in _SKIPPED]
    if len(typed) > 12:  # no address is this long, and every short form in it is another pass over the institutions
        return []
    ordinals = sum(1 for _ in _ORDINAL.finditer(q))
    at = None
    for i in range(len(typed) - 1, -1, -1):
        if _NUMBER.fullmatch(typed[i]):
            at = i
            break
    number, dated = None, False
    # The first numbers of a query with a dotted one are a name's ("Ulica 25. maja" has no house number).
    if at is not None and (not ordinals or sum(1 for w in typed[:at] if w.isdigit()) >= ordinals):
        match = _NUMBER.fullmatch(typed[at])
        number = int(match[1]), match[2]
        # "Cesta 4 julija" and "Trg 1 maja", typed without the dot: the number may be the name's own.
        dated = at + 1 < len(typed) and typed[at + 1].isalpha() and sum(1 for w in typed if w[0].isdigit()) == 1
        named = tuple(typed)
        typed = typed[:at] + typed[at + 1:]
    variants = [tuple(typed)]
    for short, long in names._PHRASES:
        for old, new in ((short, long), (long, short)):
            for i in range(len(typed) - len(old) + 1):
                if tuple(typed[i:i + len(old)]) == old:
                    variants.append((*typed[:i], *new, *typed[i + len(old):]))
    asked = [Asked(v, number) for v in variants] + ([Asked(named, None, True)] if dated else [])
    return [a for a in asked if any(len(w) >= 2 and not w.isdigit() for w in a.words)]


def _match(word: str, own: set[str], last: bool) -> Optional[int]:
    """WHOLE for a word of `own` or a known short form of one, HALF for the start of one, None otherwise. A number is
    only ever the whole number."""
    if word in own:
        return WHOLE
    if word[0].isdigit():
        return None
    starts = [o for o in own if o.startswith(word)]
    if not starts:
        return None
    if any(o in _STREET_WORDS for o in starts):
        return WHOLE
    return HALF


class Fit(NamedTuple):
    sure: bool  # but for the house number, which the caller knows
    full: bool  # every word of one of its names was typed
    untyped: int  # words of its name nobody typed, street words aside
    town: int  # 0: the settlement or post was typed whole; 1: half; 2: the municipality; 3: no town


def fit(asked: Asked, named: str, place: str, region: str = '') -> Optional[Fit]:
    """How a result's words answer the query, or None when they do not."""
    aliases = [line.split() for line in named.split('\n') if line]
    own = {w for alias in aliases for w in alias}
    town_words, region_words = set(place.split()), set(region.split())
    in_name, levels, town = 0, [], 3
    for i, word in enumerate(asked.words):
        last = i == len(asked.words) - 1
        here = _match(word, own, last)
        there = _match(word, town_words, last)
        if here is not None and (there is None or here <= there):
            level = here
            in_name += not word.isdigit()
        elif there is not None:
            level = there
            town = min(town, there)
        else:
            level = _match(word, region_words, last)
            if level is None:
                return None
            town = min(town, 2)
        levels.append((level, last))
    if not in_name:
        return None

    def covered(alias: list[str]) -> bool:
        return all(any(o == w or (o in _STREET_WORDS and o.startswith(w)) for w in asked.words) for o in alias)

    full = any(covered(alias) for alias in aliases)
    untyped = min(sum(1 for o in alias if o not in _STREET_WORDS and not any(o.startswith(w) for w in asked.words))
                  for alias in aliases)
    sure = all(level == WHOLE or last for level, last in levels)
    return Fit(sure, full, untyped, town)


def _distance(near: Optional[tuple[float, float]], latitude: float, longitude: float) -> float:
    if not near:
        return 0
    meters = math.hypot((latitude - near[0]) * 110_574, (longitude - near[1]) * 77_000)
    return round(math.log1p(meters / 2000), 1)


def _fts(words: tuple[str, ...]) -> str:
    return ' AND '.join(f'"{w}"' if w.isdigit() else f'"{w}"*' for w in words)


def _streets(db: sqlite3.Connection, asked: Asked, near) -> list[tuple[bool, tuple, dict]]:
    columns = 's.name, s.settlement, s.post_code, s.post, s.village, s.size, s.named, s.place, s.region'
    if asked.number:
        number, letter = asked.number
        rows = db.execute(f'SELECT s.id, {columns}, h.letter, h.lat, h.lon FROM street_words w JOIN street s ON s.id = w.rowid '
                          'JOIN house h ON h.street = s.id AND h.number = ? WHERE street_words MATCH ?',
                          (number, _fts(asked.words))).fetchall()
    else:
        rows = db.execute(f"SELECT s.id, {columns}, '', s.lat, s.lon FROM street_words w JOIN street s ON s.id = w.rowid "
                          'WHERE street_words MATCH ? ORDER BY s.size DESC LIMIT ?', (_fts(asked.words), MAX_CANDIDATES)).fetchall()
    typed = ' '.join(asked.words)
    best: dict[int, tuple] = {}
    for row in rows:
        # Of a number's houses the one asked for, else the one without a letter, else another letter.
        if asked.number:
            closeness = 0 if row[10] == asked.number[1] else 1 if row[10] == '' else 2
        else:
            closeness = 0
        if row[0] not in best or (closeness, row[10]) < (best[row[0]][0], best[row[0]][1][10]):
            best[row[0]] = closeness, row
    out, streets = [], set()
    for closeness, row in sorted(best.values(), key=lambda b: (b[1][3], b[1][0])):  # by post code: a street with two is one
        street_id, name, settlement, post_code, post, village, size, named, place, region, letter, lat, lon = row
        if village and not asked.number:
            continue  # a village itself is the geocoders' and the stations' to find
        found = fit(asked, named, place, region)
        if not found or not asked.number and (name, settlement) in streets or asked.name_only and not found.full:
            continue
        streets.add((name, settlement))
        latitude, longitude = lat / 1e6, lon / 1e6
        shown = f'{name} {asked.number[0]}{letter}' if asked.number else name
        within = settlement if names.fold(settlement) != names.fold(post) and settlement != name else ''
        sure = found.sure and (bool(asked.number) or found.full)
        # A street named exactly as typed first, whatever else holds all its words: without a number the order is an
        # institution of that name (0), a street of it (1), other institutions (2), other streets (3).
        exact = typed in named.split('\n')
        rank = (-1 if asked.name_only else 0 if asked.number else 1 if exact else 3, not exact, not found.full, found.untyped,
                found.town, closeness, _distance(near, latitude, longitude), -size, shown)
        out.append((sure, rank, {
            'id': f'gurs:{latitude:.6f},{longitude:.6f}' + ('' if asked.number else ':street'), 'name': shown, 'detail': ', '.join(p for p in (within, f'{post_code} {post}') if p),
            'category': 'address' if asked.number else 'street', 'kind': 'address', 'latitude': latitude, 'longitude': longitude,
            '_town': f'{settlement} {post}'}))
    return out


def _institutions(db: sqlite3.Connection, asked: Asked, near) -> list[tuple[bool, tuple, dict]]:
    words = asked.words + ((f'{asked.number[0]}{asked.number[1]}',) if asked.number else ())  # "Vrtec 2" is a name
    asked = Asked(words, asked.number)
    rows = db.execute('SELECT i.osm, i.name, i.category, i.detail, i.town, i.lat, i.lon, i.weight, i.named, i.place '
                      'FROM inst_words w JOIN inst i ON i.id = w.rowid WHERE inst_words MATCH ?', (_fts(words),))
    matched = [(row, found) for row in rows if (found := fit(asked, row[8], row[9]))]
    # One name over many doors (every office of an insurer is "Triglav") says nothing about which is meant.
    alike = Counter(names.fold(row[1]) for row, _ in matched)
    out = []
    for (osm, name, category, detail, town, latitude, longitude, weight, named, place), found in matched:
        # One named exactly as typed first: "Gimnazija Kranj" before the "Gimnazija" in Kranj.
        exact = ' '.join(asked.words) in named.split('\n')
        rank = (1 if asked.number else 0 if exact else 2, not exact, not found.full,
                found.town if found.town < 3 else 1, -weight, found.untyped, _distance(near, latitude, longitude), len(name), name)
        sure = found.sure and found.full and (alike[names.fold(name)] == 1 or found.town <= 1)
        out.append((sure, rank, {
            'id': f'osm:{osm}', 'name': name, 'detail': detail or None, 'category': category, 'kind': 'poi',
            'latitude': latitude, 'longitude': longitude, '_town': town, '_names': set(named.split('\n'))}))
    return out


def _connection() -> Optional[sqlite3.Connection]:
    """This thread's connection to the index as it now is (a new build replaces the file)."""
    path = settings.PRESTOP_SEARCH_INDEX
    if not path:
        return None
    try:
        now = os.stat(path)
    except OSError:
        return None
    key = (path, now.st_ino, now.st_mtime_ns, now.st_size)
    if getattr(_local, 'key', None) != key:
        if getattr(_local, 'db', None) is not None:
            _local.db.close()
        _local.key, _local.db = key, None
        db = sqlite3.connect(f'{Path(path).resolve().as_uri()}?mode=ro', uri=True)
        schema = db.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
        if not schema or schema[0] != str(searchbuild.SCHEMA):
            db.close()
            _local.key = None
            return None
        _local.db = db
    return _local.db


def close() -> None:
    """Lets go of this thread's connection (tests replace the file, which Windows refuses while it is open)."""
    if getattr(_local, 'db', None) is not None:
        _local.db.close()
    _local.key = _local.db = None


def search(q: str, near: Optional[tuple[float, float]] = None) -> tuple[list[dict], list[dict]]:
    """(sure results, other results) for a query, each best first. Results carry `_town` for places.merge."""
    try:
        db = _connection()
        if db is None:
            return [], []
        found: dict[str, tuple] = {}
        for asked in parse(q):
            streets = _streets(db, asked, near)
            if asked.number and not streets:  # the register has no such number: the street itself, to choose from
                streets = [(False, rank, result) for _, rank, result in _streets(db, Asked(asked.words, None), near)]
            for sure, rank, result in (*streets, *_institutions(db, asked, near)):
                order = (not sure, *rank)
                if result['id'] not in found or order < found[result['id']][0]:
                    found[result['id']] = order, sure, result
        ordered = sorted(found.values(), key=lambda entry: entry[0])
        return ([r for _, sure, r in ordered if sure][:MAX_SURE], [r for _, sure, r in ordered if not sure][:MAX_OTHER])
    except (sqlite3.Error, ValueError, OSError) as e:
        # Once per cause: without the typed text, which is never logged.
        if type(e).__name__ not in _warned:
            _warned.add(type(e).__name__)
            logger.warning('Search index unreadable (%s): searching without it', type(e).__name__)
        _local.key = None
        return [], []


@lru_cache(maxsize=4)
def _meta(path: str, inode: int, changed: int, size: int) -> Optional[dict]:
    return searchbuild.read_meta(Path(path))


def status() -> dict:
    """What the index holds, for /health and /capabilities: `state` is ok, missing or broken."""
    path = settings.PRESTOP_SEARCH_INDEX
    try:
        now = os.stat(path) if path else None
    except OSError:
        now = None
    meta = _meta(path, now.st_ino, now.st_mtime_ns, now.st_size) if now else None
    if not meta or meta.get('schema') != str(searchbuild.SCHEMA):
        return {'state': 'broken' if path and os.path.exists(path) else 'missing', 'date': None, 'addresses': 0, 'institutions': 0}
    return {'state': 'ok', 'date': meta.get('date') or None, 'addresses': int(meta.get('houses') or 0),
            'institutions': int(meta.get('institutions') or 0)}
