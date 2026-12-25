#!/usr/bin/env python3
"""
Training history — every activity in one SQLite file, plus the summaries built from it.

The provider caches only hold what was synced since the coach was set up. This module keeps
the full record: a one-off Garmin import fills the past, and every later command folds in
whatever the normal sync has cached since, so nothing needs importing twice.

Usage:
  python3 scripts/history.py status                      what is stored
  python3 scripts/history.py week [--start YYYY-MM-DD]   the five weekly review numbers
  python3 scripts/history.py months [--last N]           month by month
  python3 scripts/history.py blocks                      the 16 weeks before each marathon
  python3 scripts/history.py compare                     this block vs the same point in past ones
  python3 scripts/history.py sessions [--kind K] [--last N]   races, long runs and workouts with laps
  python3 scripts/history.py sessions --id ID            every lap of one of them
  python3 scripts/history.py import --count              how much Garmin holds (two or three requests)
  python3 scripts/history.py import --run                one-off import; safe to stop and rerun
  python3 scripts/history.py import --laps FILE --max N  one-off laps for listed sessions, one request each

All dates are local training days. Strava's start_date is UTC while the Garmin fetcher stores
local time under the same key, so Strava rows use start_date_local.
"""

import argparse
import json
import math
import os
import sqlite3
import statistics
import sys
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

from utils import (
    CONFIG_DIR, VT1_HR, get_strength_min_duration_min, load_athlete_config, load_marathons,
    setup_logging,
)

logger = setup_logging('history', os.path.join(CONFIG_DIR, 'history.log'))

DB_FILE = os.path.join(CONFIG_DIR, 'history.db')
RUN_TYPES = {'Run', 'VirtualRun', 'TrailRun'}
STRENGTH_TYPES = {'WeightTraining', 'Crossfit'}
BLOCK_WEEKS = 16
MARATHON_KM = 42.0
HIKE_PACE = 8.0                  # min/km
SAME_START_SECONDS = 5 * 60      # two sources recording one activity
PAGE_SIZE = 100
PAGE_PAUSE_SECONDS = 5
LAP_PAUSE_SECONDS = 10
KINDS = ('race', 'long_run', 'long_reps', 'km_reps', 'short_reps', 'tempo', 'easy')

SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
    source TEXT NOT NULL, id TEXT NOT NULL, start TEXT NOT NULL, day TEXT NOT NULL,
    type TEXT NOT NULL, name TEXT, km REAL NOT NULL, minutes REAL NOT NULL, hr INTEGER,
    PRIMARY KEY (source, id));
CREATE INDEX IF NOT EXISTS activities_day ON activities(day);
CREATE TABLE IF NOT EXISTS activity_extras (
    source TEXT NOT NULL, id TEXT NOT NULL, elapsed_minutes REAL, max_hr INTEGER, event TEXT,
    PRIMARY KEY (source, id));
CREATE TABLE IF NOT EXISTS key_sessions (
    source TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, fetched_at TEXT,
    PRIMARY KEY (source, id));
CREATE TABLE IF NOT EXISTS laps (
    source TEXT NOT NULL, activity_id TEXT NOT NULL, lap INTEGER NOT NULL, km REAL NOT NULL,
    seconds REAL NOT NULL, elapsed_seconds REAL, hr INTEGER, max_hr INTEGER,
    PRIMARY KEY (source, activity_id, lap));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


# ============================================================================
# STORE
# ============================================================================

def connect(path: Optional[str] = None) -> sqlite3.Connection:
    path = path or DB_FILE
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return db


def _row(source: str, a: Dict[str, Any]) -> Optional[tuple]:
    raw = a.get('start_date_local') or a.get('start_date') or ''
    try:
        start = datetime.fromisoformat(raw.replace('Z', '')).replace(tzinfo=None)
    except ValueError:
        return None
    if not a.get('id'):
        return None
    kind = a.get('type') or a.get('sport_type') or 'Workout'
    hr = int(round(float(a.get('average_heartrate') or 0))) or None
    return (source, str(a['id']), start.isoformat(timespec='seconds'), start.date().isoformat(),
            kind, a.get('name') or '', float(a.get('distance') or 0) / 1000,
            float(a.get('moving_time') or 0) / 60, hr)


def upsert(db: sqlite3.Connection, source: str, activities: Iterable[Dict[str, Any]]) -> int:
    activities = [a for a in activities if isinstance(a, dict)]
    rows = [r for r in (_row(source, a) for a in activities) if r]
    # Kept apart from activities, so a sync that lacks these fields cannot blank them.
    extras = [(source, str(a['id']), float(a.get('elapsed_time') or 0) / 60 or None,
               _bpm(a.get('max_heartrate')), a.get('event') or None)
              for a in activities if a.get('id')]
    with db:
        db.executemany('INSERT OR REPLACE INTO activities VALUES (?,?,?,?,?,?,?,?,?)', rows)
        db.executemany('INSERT OR REPLACE INTO activity_extras VALUES (?,?,?,?,?)',
                       [e for e in extras if any(e[2:])])
    return len(rows)


def _bpm(value: Any) -> Optional[int]:
    return int(round(float(value or 0))) or None


def session_kind(laps: List[Dict[str, Any]], km: float, event: str = '') -> str:
    """Sort a session by its laps, reusing the coach's workout detection."""
    if event == 'race':
        return 'race'
    from workout_analysis import analyze_intervals, classify_structure
    kind = classify_structure(laps, km)
    if kind == 'intervals':
        reps = [r['distance_m'] for r in analyze_intervals(laps)['reps']]
        if not reps:
            return 'km_reps'
        size = statistics.median(reps)
        return 'short_reps' if size < 900 else 'km_reps' if size < 2500 else 'long_reps'
    if kind == 'tempo':
        # By pace, as HR lags in the first rep. Back-to-back long laps are one continuous tempo.
        speed = [l['distance'] / l['moving_time'] if (l.get('distance') or 0) >= 2500 and l.get('moving_time') else 0
                 for l in laps]
        work = [s >= 0.9 * max(speed) for s in speed]
        reps = sum(w and not before for w, before in zip(work, [False] + work))
        return 'long_reps' if reps >= 3 else 'tempo'
    return kind


def save_laps(db: sqlite3.Connection, source: str, activity_id: Any, laps: List[Dict[str, Any]],
              kind: str) -> None:
    """Store a session's laps. A kind chosen earlier is kept."""
    key = str(activity_id)
    with db:
        db.execute('DELETE FROM laps WHERE source=? AND activity_id=?', (source, key))
        db.executemany('INSERT INTO laps VALUES (?,?,?,?,?,?,?,?)', [
            (source, key, i, float(l.get('distance') or 0) / 1000, float(l.get('moving_time') or 0),
             float(l.get('elapsed_time') or 0) or None, _bpm(l.get('average_heartrate')),
             _bpm(l.get('max_heartrate'))) for i, l in enumerate(laps, 1)])
        db.execute('INSERT INTO key_sessions VALUES (?,?,?,?) '
                   'ON CONFLICT(source, id) DO UPDATE SET fetched_at=excluded.fetched_at',
                   (source, key, kind, date.today().isoformat()))


def sync_caches(db: sqlite3.Connection) -> None:
    """Fold in whatever the everyday provider sync has cached. No network."""
    for source, name in (('strava', 'activities_cache.json'), ('garmin', 'activities_cache_garmin.json')):
        try:
            with open(os.path.join(CONFIG_DIR, name), encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, list):
            upsert(db, source, data)
    events = {(r['source'], r['id']): r['event'] for r in db.execute(
        'SELECT source, id, event FROM activity_extras WHERE event IS NOT NULL')}
    stored = {(r['source'], r['id']) for r in db.execute(
        'SELECT source, id FROM key_sessions WHERE fetched_at IS NOT NULL')}
    for source, name in (('strava', 'activity_details_cache.json'), ('garmin', 'activity_details_cache_garmin.json')):
        try:
            with open(os.path.join(CONFIG_DIR, name), encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        for key, a in (data.items() if isinstance(data, dict) else ()):
            laps = a.get('laps') if isinstance(a, dict) else None
            if laps and a.get('type') in RUN_TYPES and (source, key) not in stored:
                save_laps(db, source, key, laps,
                          session_kind(laps, float(a.get('distance') or 0) / 1000,
                                       a.get('event') or events.get((source, key), '')))


def load(db: sqlite3.Connection, start: Optional[date] = None, end: Optional[date] = None) -> List[Dict]:
    """Activities in [start, end], oldest first. Garmin wins where both sources have one."""
    # A day either side, so a pair split across midnight is still recognised.
    lo = (start - timedelta(days=1)).isoformat() if start else '0000'
    hi = (end + timedelta(days=1)).isoformat() if end else '9999'
    rows = [dict(r) for r in db.execute(
        'SELECT a.*, x.elapsed_minutes FROM activities a LEFT JOIN activity_extras x USING (source, id) '
        'WHERE day BETWEEN ? AND ? ORDER BY start', (lo, hi))]
    if _meta(db, 'garmin_import_done'):
        # Garmin now covers the whole past. Matching on start time alone let Zwift runs through
        # twice, because Strava labels their local time in another time zone.
        rows = [r for r in rows if r['source'] == 'garmin']
    for r in rows:
        elapsed = r.pop('elapsed_minutes')
        if r['type'] in STRENGTH_TYPES and elapsed:
            r['minutes'] = max(r['minutes'], elapsed)   # moving time drops the rests between sets
    garmin: Dict[str, List[datetime]] = {}
    for r in rows:
        if r['source'] == 'garmin':
            garmin.setdefault(r['day'], []).append(datetime.fromisoformat(r['start']))

    def duplicate(r: Dict) -> bool:
        at = datetime.fromisoformat(r['start'])
        days = (at.date() + timedelta(days=d) for d in (-1, 0, 1))
        return any(abs((at - g).total_seconds()) <= SAME_START_SECONDS
                   for d in days for g in garmin.get(d.isoformat(), []))

    out = [r for r in rows if r['source'] == 'garmin' or not duplicate(r)]
    return [r for r in out if (not start or r['day'] >= start.isoformat())
            and (not end or r['day'] <= end.isoformat())]


# ============================================================================
# SUMMARIES
# ============================================================================

def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def is_run(a: Dict) -> bool:
    if a['type'] not in RUN_TYPES:
        return False
    # A bike ride recorded as a run: far too fast for its length.
    return not (a['km'] >= 25 and a['minutes'] / a['km'] < 3.3)


def is_strength(a: Dict) -> bool:
    return a['type'] in STRENGTH_TYPES and a['minutes'] >= get_strength_min_duration_min()


def is_hike(a: Dict) -> bool:
    """An all-day trail outing: its km count, but it is not a long run."""
    return a['km'] >= 20 and a['minutes'] / a['km'] > HIKE_PACE


def easy_pace_limit() -> float:
    """Minutes per km at or above which a run counts as easy.

    Pace, not average HR: an interval session's average sits below VT1 too.
    """
    try:
        return float(load_athlete_config().get('easy_pace_min_km') or 5.75)
    except (TypeError, ValueError):
        return 5.75


def training_load(a: Dict) -> float:
    """HR-based TSS. Zero without HR, so gaps in HR data understate fitness."""
    return (a['minutes'] / 60) * (a['hr'] / VT1_HR) ** 2 * 100 if a['hr'] else 0.0


def fitness(activities: List[Dict], on: date) -> Optional[Dict[str, float]]:
    """CTL / ATL / TSB (42- and 7-day averages) from running, at the end of `on`."""
    runs = [a for a in activities if is_run(a) and a['day'] <= on.isoformat()]
    if not runs:
        return None
    first = date.fromisoformat(runs[0]['day'])
    if (on - first).days < 42:
        return None     # not enough lead-in for the 42-day average to mean anything
    by_day: Dict[str, float] = {}
    for a in runs:
        by_day[a['day']] = by_day.get(a['day'], 0) + training_load(a)
    ctl = atl = 0.0
    ctl_k, atl_k = 1 - math.exp(-1 / 42), 1 - math.exp(-1 / 7)
    for i in range((on - first).days + 1):
        load_today = by_day.get((first + timedelta(days=i)).isoformat(), 0.0)
        ctl += (load_today - ctl) * ctl_k
        atl += (load_today - atl) * atl_k
    return {'fitness_ctl': round(ctl, 1), 'fatigue_atl': round(atl, 1), 'form_tsb': round(ctl - atl, 1)}


def summarise(activities: List[Dict]) -> Dict[str, Any]:
    runs = [a for a in activities if is_run(a)]
    limit = easy_pace_limit()
    easy = [a for a in runs if a['hr'] and a['km'] >= 3 and a['minutes'] / a['km'] >= limit]
    minutes = sum(a['minutes'] for a in easy)
    return {
        'km': round(sum(a['km'] for a in runs), 1),
        'runs': len(runs),
        'longest_km': round(max((a['km'] for a in runs if not is_hike(a)), default=0), 1),
        'easy_run_hr': round(sum(a['hr'] * a['minutes'] for a in easy) / minutes) if minutes else None,
        'strength_sessions': sum(is_strength(a) for a in activities),
    }


def week(db: sqlite3.Connection, start: date) -> Dict[str, Any]:
    start = monday(start)
    end = start + timedelta(days=6)
    out = {'week': start.isoformat(), **summarise(load(db, start, end))}
    # Kept apart from `km`, so past blocks stay comparable on running alone.
    out['hike_km'] = round(sum(a['km'] for a in load(db, start, end) if a['type'] == 'Hike'), 1)
    out['four_week_average_km'] = round(
        sum(summarise(load(db, start - timedelta(weeks=i), end - timedelta(weeks=i)))['km']
            for i in range(1, 5)) / 4, 1)
    out['fitness'] = fitness(load(db, end=end), min(end, date.today()))
    out['pain'] = 'not measured: take it from the conversation and workout notes'
    return out


def months(db: sqlite3.Connection, last: Optional[int] = None) -> List[Dict[str, Any]]:
    groups: Dict[str, List[Dict]] = {}
    everything = load(db)
    for a in everything:
        groups.setdefault(a['day'][:7], []).append(a)
    keys = sorted(groups)[-last:] if last else sorted(groups)
    out = []
    for key in keys:
        nxt = (date.fromisoformat(key + '-01') + timedelta(days=32)).replace(day=1)
        on = min(nxt - timedelta(days=1), date.today())
        fit = fitness(everything, on)
        out.append({'month': key, **summarise(groups[key]), 'fitness_ctl': fit and fit['fitness_ctl']})
    return out


def _block(db: sqlite3.Connection, race: Dict, upto_weeks_out: int = 1,
           races: Optional[List[Dict]] = None) -> Dict[str, Any]:
    """Weeks from BLOCK_WEEKS-1 out to `upto_weeks_out` out. Race week itself is left out."""
    race_day = date.fromisoformat(race['race_date'])
    race_week = monday(race_day)
    first = race_week - timedelta(weeks=BLOCK_WEEKS - 1)
    count = BLOCK_WEEKS - upto_weeks_out
    acts = load(db, first, race_week + timedelta(days=6))
    weekly = []
    for i in range(count):
        a, b = first + timedelta(weeks=i), first + timedelta(weeks=i, days=6)
        weekly.append(summarise([x for x in acts if a.isoformat() <= x['day'] <= b.isoformat()]))
    last_day = first + timedelta(weeks=count) - timedelta(days=1)
    runs = [x for x in acts if is_run(x) and x['day'] <= last_day.isoformat()]
    training = [r for r in runs if r['km'] < MARATHON_KM and not is_hike(r)]    # an earlier marathon is not a long run
    covered = sum(w['runs'] > 0 for w in weekly)
    fit = fitness(load(db, end=last_day), last_day)
    return {
        'race': race.get('race_name'), 'race_date': race['race_date'],
        'finish_time': race.get('finish_time'),
        'weeks': count, 'weeks_with_runs': covered,
        'average_week_km': round(statistics.mean(w['km'] for w in weekly), 1) if weekly else None,
        'peak_week_km': max((w['km'] for w in weekly), default=None),
        'longest_run_km': round(max((r['km'] for r in training), default=0), 1),
        'runs_28k_plus': sum(r['km'] >= 27.95 for r in training),
        'run_days_per_week': round(len({r['day'] for r in runs}) / count, 1) if count else None,
        'strength_sessions': sum(w['strength_sessions'] for w in weekly),
        'strength_per_week': round(sum(w['strength_sessions'] for w in weekly) / count, 1) if count else None,
        'best_half_before': best_half(races or [], race_day),
        'fitness_ctl': fit and fit['fitness_ctl'],
        'weekly_km': [w['km'] for w in weekly],
        'weekly_longest_km': [w['longest_km'] for w in weekly],
    }


def best_half(races: List[Dict], before: date) -> Optional[str]:
    """Fastest half marathon race in the year before `before`."""
    since = (before - timedelta(weeks=52)).isoformat()
    found = [r for r in races if 21 <= float(r.get('distance_km') or 0) <= 21.2 and r.get('status') == 'completed'
             and r.get('finish_seconds') and since <= r['race_date'] < before.isoformat()]
    return min(found, key=lambda r: r['finish_seconds'])['finish_time'] if found else None


def marathons(races: List[Dict]) -> List[Dict]:
    return sorted((r for r in races if float(r.get('distance_km') or 0) >= MARATHON_KM and r.get('race_date')),
                  key=lambda r: r['race_date'])


def blocks(db: sqlite3.Connection, races: List[Dict], today: Optional[date] = None) -> List[Dict[str, Any]]:
    today = today or date.today()
    out = [_block(db, r, races=races) for r in marathons(races) if r['race_date'] < today.isoformat()]
    return [b for b in out if b['weeks_with_runs']]


def compare(db: sqlite3.Connection, races: List[Dict], today: Optional[date] = None) -> Dict[str, Any]:
    """The current marathon block next to the same completed weeks of earlier ones."""
    today = today or date.today()
    upcoming = [r for r in marathons(races) if r['race_date'] >= today.isoformat()]
    if not upcoming:
        return {'status': 'no upcoming marathon in the race calendar'}
    race = upcoming[0]
    race_week = monday(date.fromisoformat(race['race_date']))
    start = race_week - timedelta(weeks=BLOCK_WEEKS - 1)
    # A week counts once it is over; the Sunday evening review counts the week it reviews.
    through = monday(today) + timedelta(weeks=1) if today.weekday() == 6 else monday(today)
    if through <= start:
        return {'status': 'block not under way', 'race': race.get('race_name'),
                'race_date': race['race_date'], 'block_starts': start.isoformat(),
                'last_four_weeks_km': [summarise(load(db, monday(today) - timedelta(weeks=i),
                                                      monday(today) - timedelta(weeks=i) + timedelta(days=6)))['km']
                                       for i in range(4, 0, -1)]}
    upto = max(1, (race_week - through).days // 7 + 1)
    past = [_block(db, r, upto) for r in marathons(races) if r['race_date'] < start.isoformat()]
    return {'status': 'in block', 'weeks_completed': BLOCK_WEEKS - upto,
            'current': _block(db, race, upto, races), 'previous': [b for b in past if b['weeks_with_runs']]}


def sessions(db: sqlite3.Connection, kind: Optional[str] = None, last: Optional[int] = None) -> List[Dict[str, Any]]:
    """Sessions with stored laps, newest first. Easy runs only when asked for by kind."""
    rows = [dict(r) for r in db.execute(
        'SELECT k.source, k.id, a.start, a.day, k.kind, a.name, a.km, a.minutes, a.hr, x.max_hr, x.elapsed_minutes, '
        '(SELECT COUNT(*) FROM laps l WHERE l.source=k.source AND l.activity_id=k.id) AS laps '
        'FROM key_sessions k JOIN activities a ON a.source=k.source AND a.id=k.id '
        'LEFT JOIN activity_extras x ON x.source=k.source AND x.id=k.id '
        'WHERE k.fetched_at IS NOT NULL ORDER BY a.start DESC')]
    garmin = [datetime.fromisoformat(r['start']) for r in rows if r['source'] == 'garmin']
    out = []
    for r in rows:
        at = datetime.fromisoformat(r.pop('start'))
        if r['source'] == 'strava' and any(abs((at - g).total_seconds()) <= SAME_START_SECONDS for g in garmin):
            continue
        if r['kind'] != kind and (kind or r['kind'] == 'easy'):
            continue
        out.append({**r, 'km': round(r['km'], 2), 'minutes': round(r['minutes'], 1),
                    'elapsed_minutes': r['elapsed_minutes'] and round(r['elapsed_minutes'], 1),
                    'pace': _pace(r['km'], r['minutes'] * 60)})
    return out[:last] if last else out


def _pace(km: float, seconds: float) -> Optional[str]:
    if km <= 0 or seconds <= 0:
        return None
    return '%d:%02d' % divmod(round(seconds / km), 60)


def session_laps(db: sqlite3.Connection, activity_id: str) -> Dict[str, Any]:
    rows = db.execute('SELECT * FROM laps WHERE activity_id=? ORDER BY source, lap', (activity_id,)).fetchall()
    if not rows:
        return {'error': f'no laps stored for {activity_id}'}
    return {'id': activity_id, 'laps': [
        {'lap': r['lap'], 'km': round(r['km'], 2), 'seconds': round(r['seconds']),
         'elapsed_seconds': r['elapsed_seconds'] and round(r['elapsed_seconds']),
         'pace': _pace(r['km'], r['seconds']), 'hr': r['hr'], 'max_hr': r['max_hr']} for r in rows]}


# ============================================================================
# GARMIN IMPORT (one-off)
# ============================================================================

def _meta(db: sqlite3.Connection, key: str, value: Optional[str] = None) -> Optional[str]:
    if value is not None:
        with db:
            db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, value))
        return value
    row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return row and row['value']


def import_garmin(db: sqlite3.Connection, client: Any, convert: Any,
                  pause: float = PAGE_PAUSE_SECONDS, max_pages: int = 200) -> Dict[str, Any]:
    """Page back through the activity list, newest first, saving after every page.

    The first error of any kind stops the run: retrying against a rate limit is what gets an
    account blocked. Rerunning resumes at the saved offset. Activities added in between only
    push older ones to higher offsets, so a resume can repeat rows but not skip them.
    """
    offset = int(_meta(db, 'garmin_import_offset') or 0)
    saved = 0
    for page in range(max_pages):
        if page:
            time.sleep(pause)
        try:
            raw = client.get_activities(offset, PAGE_SIZE)
        except Exception as e:
            return {'status': 'stopped', 'reason': type(e).__name__, 'saved_this_run': saved,
                    'next_offset': offset, 'advice': 'wait a few hours, then run the same command to resume'}
        if not isinstance(raw, list):
            return {'status': 'stopped', 'reason': 'unexpected response', 'saved_this_run': saved,
                    'next_offset': offset}
        saved += upsert(db, 'garmin', [convert(a) for a in raw if isinstance(a, dict) and a.get('activityId')])
        offset += len(raw)
        _meta(db, 'garmin_import_offset', str(offset))
        logger.info("Imported %d activities so far", offset)
        if len(raw) < PAGE_SIZE:
            _meta(db, 'garmin_import_done', date.today().isoformat())
            return {'status': 'complete', 'saved_this_run': saved, 'total_seen': offset}
    return {'status': 'stopped', 'reason': 'page limit', 'saved_this_run': saved, 'next_offset': offset}


def queue_sessions(db: sqlite3.Connection, wanted: List[Dict[str, Any]]) -> None:
    """Line up Garmin sessions for lap fetching. All or nothing, so a bad list changes nothing."""
    for w in wanted:
        if w.get('kind') not in KINDS:
            raise ValueError(f"unknown kind {w.get('kind')!r}")
        if not db.execute("SELECT 1 FROM activities WHERE source='garmin' AND id=?", (str(w['id']),)).fetchone():
            raise ValueError(f"no Garmin activity {w['id']}")
    with db:
        db.executemany("INSERT INTO key_sessions VALUES ('garmin',?,?,NULL) "
                       'ON CONFLICT(source, id) DO UPDATE SET kind=excluded.kind',
                       [(str(w['id']), w['kind']) for w in wanted])


def import_laps(db: sqlite3.Connection, client: Any, convert: Any, limit: int,
                pause: float = LAP_PAUSE_SECONDS) -> Dict[str, Any]:
    """Fetch laps for queued sessions, one request each, stopping at the first error."""
    pending = [(r['id'], r['kind']) for r in db.execute(
        "SELECT id, kind FROM key_sessions WHERE source='garmin' AND fetched_at IS NULL ORDER BY rowid")]
    done = 0
    for activity_id, kind in pending[:limit]:
        if done:
            time.sleep(pause)
        reason = None
        try:
            raw = client.get_activity_splits(activity_id)
        except Exception as e:
            reason = type(e).__name__
        if reason is None and not isinstance(raw, dict):
            reason = 'unexpected response'
        if reason:
            return {'status': 'stopped', 'reason': reason, 'activity_id': activity_id, 'saved_this_run': done,
                    'still_queued': len(pending) - done}
        laps = raw.get('lapDTOs') or raw.get('laps') or []
        save_laps(db, 'garmin', activity_id, [convert(l) for l in laps if isinstance(l, dict)], kind)
        done += 1
    return {'status': 'complete', 'saved_this_run': done, 'still_queued': len(pending) - done}


def status(db: sqlite3.Connection) -> Dict[str, Any]:
    sources = [dict(r) for r in db.execute(
        'SELECT source, COUNT(*) AS activities, MIN(day) AS first, MAX(day) AS last FROM activities GROUP BY source')]
    return {'sources': sources, 'after_removing_duplicates': len(load(db)),
            'sessions_with_laps': len(sessions(db)),
            'laps_still_queued': db.execute('SELECT COUNT(*) FROM key_sessions WHERE fetched_at IS NULL').fetchone()[0],
            'garmin_import_done': _meta(db, 'garmin_import_done')}


# ============================================================================
# CLI
# ============================================================================

def main() -> int:
    parser = argparse.ArgumentParser(description='Training history and block summaries')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('status')
    p = sub.add_parser('week')
    p.add_argument('--start', type=date.fromisoformat, default=None, help='any day in the week (default: this week)')
    p = sub.add_parser('months')
    p.add_argument('--last', type=int, default=6)
    sub.add_parser('blocks')
    sub.add_parser('compare')
    p = sub.add_parser('sessions')
    p.add_argument('--kind', choices=KINDS)
    p.add_argument('--last', type=int, default=20)
    p.add_argument('--id', help='show every lap of this session')
    p = sub.add_parser('import')
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--count', action='store_true', help='only ask Garmin how many activities there are')
    mode.add_argument('--run', action='store_true')
    mode.add_argument('--laps', metavar='FILE', help='JSON list of {"id", "kind"} to fetch laps for')
    p.add_argument('--max', type=int, help='most lap requests to make in this run (required with --laps)')
    args = parser.parse_args()
    if args.command == 'import' and args.laps and not (args.max and args.max > 0):
        parser.error('--laps needs --max')

    db = connect()
    sync_caches(db)
    if args.command == 'status':
        result: Any = status(db)
    elif args.command == 'week':
        result = week(db, args.start or date.today())
    elif args.command == 'months':
        result = months(db, args.last)
    elif args.command == 'blocks':
        result = blocks(db, load_marathons())
    elif args.command == 'compare':
        result = compare(db, load_marathons())
    elif args.command == 'sessions':
        result = session_laps(db, args.id) if args.id else sessions(db, args.kind, args.last)
    else:
        if args.laps:       # check the list before contacting Garmin
            with open(args.laps, encoding='utf-8') as f:
                queue_sessions(db, json.load(f))
        from garmin_fetcher import GarminProvider
        garmin = GarminProvider(logger)
        if not garmin.authenticate():
            print(json.dumps({'error': 'Garmin login failed. Run garmin_login.py, then try again.'}))
            return 1
        garmin.client.retry_attempts = 0    # the library retries server errors by default
        if args.count:
            total = garmin.client.count_activities()
            result = {'activities_on_garmin': total, 'pages_needed': total // PAGE_SIZE + 1,
                      'pause_between_pages_seconds': PAGE_PAUSE_SECONDS}
        elif args.laps:
            result = import_laps(db, garmin.client, garmin._convert_lap, args.max)
        else:
            result = import_garmin(db, garmin.client, garmin._convert_activity)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if not (isinstance(result, dict) and result.get('status') == 'stopped') else 1


if __name__ == '__main__':
    sys.exit(main())
