#!/usr/bin/env python3
"""
Telegram cards for new activities and the daily check. The numbers are laid out here, so every
message looks the same; the bot only asks Claude for the comment underneath.

Usage:
  python3 scripts/activity_message.py ID [ID ...]   a card per session, with facts for the comment
  python3 scripts/activity_message.py --daily       today's card; null when there is nothing to say

Prints JSON. Cards are Telegram HTML. Weekly volume is runs plus hikes.
"""

import argparse
import contextlib
import io
import json
import os
import statistics
import sys
from datetime import date, datetime, timedelta, timezone
from html import escape
from typing import Any, Dict, List, Optional, Tuple

import history
import marathon_pages
import plan_store
import utils
from marathon_pages import AUTO_TITLE, REPS, clock, pace
from notion_api import NotionError
from workout_analysis import analyze_activity, analyze_intervals

logger = utils.setup_logging('activity_message', os.path.join(utils.CONFIG_DIR, 'activity_message.log'))

SESSION_GAP = timedelta(minutes=60)     # a warm-up, main set and cool-down recorded separately
LABELS = {'race': ('🏁', 'Race'), 'long_run': ('🏃', 'Long run'), 'tempo': ('🔥', 'Tempo'),
          **{k: ('🔥', 'Intervals') for k in REPS}}
OTHER = {'Hike': ('🥾', 'Hike'), 'Walk': ('🚶', 'Walk'), 'Swim': ('🏊', 'Swim'), 'Ride': ('🚴', 'Ride'),
         'VirtualRide': ('🚴', 'Ride')}


# ============================================================================
# WEEK
# ============================================================================

def volume(activities: List[Dict]) -> Tuple[float, float]:
    """Run km and hike km."""
    return (round(sum(a['km'] for a in activities if history.is_run(a)), 1),
            round(sum(a['km'] for a in activities if a['type'] == 'Hike'), 1))


def plan_week(start: date) -> Dict[str, Any]:
    if not plan_store.configured():
        return {}
    try:
        row = next((r for r in plan_store.store().read('Weeks') if r.get('Start') == start.isoformat()), {})
    except NotionError as e:
        logger.warning("Plan not available: %s", e)
        return {}
    return {k: v for k, v in row.items() if v is not None and k != '_id'}


def week_line(db, day: date) -> str:
    start = history.monday(day)
    run, hike = volume(history.load(db, start, day))
    before = sum(volume(history.load(db, start - timedelta(days=7), start - timedelta(days=1))))
    target = str(plan_week(start).get('Target km') or '').replace('km', '').strip()
    return (f'📊 Week: {run + hike:.1f}' + (f' / {escape(target)}' if target else '') + ' km'
            + (f' (run {run:.1f} + hike {hike:.1f})' if hike else '') + f' · last week {before:.1f}')


def strength_count(db, day: date) -> str:
    done = sum(history.is_strength(a) for a in history.load(db, history.monday(day), day))
    return f'{done}/{utils.get_strength_target_per_week()}'


# ============================================================================
# ONE SESSION
# ============================================================================

def table(head: Tuple[str, str], rows: List[Tuple[str, str, Any]]) -> str:
    """Three aligned columns, narrow enough for a phone."""
    lines = [(head[0], head[1], 'HR')] + [(a, b, str(c or '–')) for a, b, c in rows]
    wide = [max(len(l[i]) for l in lines) for i in range(3)]
    return '<pre>' + escape('\n'.join(
        f'{a:<{wide[0]}}  {b:>{wide[1]}}  {c:>{wide[2]}}' for a, b, c in lines)) + '</pre>'


def rep_table(reps: List[Dict]) -> str:
    in_km = statistics.median(r['distance_m'] for r in reps) >= 700
    size = lambda r: f"{r['distance_m'] / 1000:.1f}" if in_km else str(round(r['distance_m'] / 10) * 10)
    return table((f"Rep {'km' if in_km else 'm':>4}", 'Pace'),
                 [(f'{i:<3} {size(r):>4}', pace(r['distance_m'] / 1000, r['duration_s'] / 60), r['avg_hr'])
                  for i, r in enumerate(reps, 1)])


def split_table(laps: List[Dict]) -> str:
    """Pace and HR over stretches of a steady run; a short remainder joins the last stretch."""
    total = sum(l['distance_m'] for l in laps) / 1000
    size = 5 if total >= 15 else 2 if total >= 9 else 1
    groups: List[List[Dict]] = [[]]
    for lap in laps:
        if sum(l['distance_m'] for l in groups[-1]) >= (size - 0.05) * 1000:
            groups.append([])
        groups[-1].append(lap)
    if len(groups) > 1 and sum(l['distance_m'] for l in groups[-1]) < size * 500:
        tail = groups.pop()
        groups[-1] += tail
    rows, at = [], 0.0
    for g in groups:
        km, seconds = sum(l['distance_m'] for l in g) / 1000, sum(l['duration_s'] for l in g)
        first, last = round(at) + 1, max(round(at + km), round(at) + 1)
        beats = [(l['avg_hr'], l['duration_s']) for l in g if l['avg_hr']]
        hr = round(sum(h * s for h, s in beats) / sum(s for _, s in beats)) if beats else None
        rows.append((str(first) if first == last else f'{first}-{last}', pace(km, seconds / 60), hr))
        at += km
    return table(('km', 'Pace'), rows)


def tidy_title(name: str) -> str:
    name = ' '.join((name or '').split())
    return '' if not name or AUTO_TITLE.search(name) else name[:77] + '…' if len(name) > 78 else name


def laps_of(activity_id: str) -> Dict:
    detail = (utils.cached_activity_detail(activity_id, logger)
              or utils.fetch_activity_detail(activity_id, logger))
    if not detail:
        logger.warning("No lap detail for %s", activity_id)
    return detail or {}


def run_card(db, runs: List[Dict]) -> Dict[str, Any]:
    main = max(runs, key=lambda a: a['km'])
    detail = laps_of(main['id'])
    analysis = analyze_activity(detail) if detail else {}
    kind = history.session_kind(detail.get('laps') or [], main['km'], detail.get('event') or '')
    reps = analysis.get('analysis', {}).get('reps') or [] if kind in REPS else []
    slow = main['minutes'] / main['km'] >= history.easy_pace_limit()
    icon, label = LABELS.get(kind) or (('🟢', 'Easy run') if slow else ('🏃', 'Run'))
    title = tidy_title(main['name']) or label

    middle = clock(main['minutes']) if len(reps) > 1 or kind == 'race' else f"{pace(main['km'], main['minutes'])}/km"
    head = [f"{icon} <b>{escape(title)}</b>",
            f"{main['km']:.1f} km · {middle}" + (f" · HR {main['hr']}" if main['hr'] else '')]
    extra = sum(r['km'] for r in runs) - main['km']
    if extra >= 0.1:
        head.append(f'+ {extra:.1f} km warm-up / cool-down')
    body = ''
    if len(reps) > 1:
        body = rep_table(reps)
    elif (kind in LABELS or not slow) and len(analysis.get('laps') or []) > 2:
        body = split_table(analysis['laps'])

    scores = analysis.get('athlete_scores') or {}
    scored = [f"Feel: {scores['feel']}" if scores.get('feel') else '',
              f"Effort {scores['effort_out_of_10']}/10" if scores.get('effort_out_of_10') else '']
    day = date.fromisoformat(main['day'])
    tail = [' · '.join(s for s in scored if s), week_line(db, day)]
    return {'card': '\n'.join(head) + '\n' + '\n'.join(p for p in [body, *tail] if p),
            'facts': {'session': 'easy' if slow and kind not in LABELS else kind, 'date': main['day'],
                      'athlete_scores': scores, 'reps': reps, 'laps': [] if reps else analysis.get('laps') or [],
                      'similar_past_sessions': similar(db, main, kind, reps, slow), **context(day)}}


def similar(db, main: Dict, kind: str, reps: List[Dict], slow: bool) -> List[Dict]:
    """Recent sessions of the same sort, newest first, for an honest comparison."""
    day = date.fromisoformat(main['day'])
    back = 400 if reps else 120 if kind == 'long_run' else 45
    past = [a for a in history.load(db, day - timedelta(days=back), day - timedelta(days=1)) if history.is_run(a)]
    known, out = marathon_pages.key_sessions(db), []
    for a in reversed(past):
        found = known.get(a['id']) or {}
        row = {'date': a['day'], 'name': tidy_title(a['name']), 'km': round(a['km'], 1),
               'pace': pace(a['km'], a['minutes']), 'hr': a['hr']}
        if found.get('kind') == 'race':
            continue
        if reps:
            if found.get('kind') not in REPS:
                continue
            old = analyze_intervals(found['laps'])['reps'] if found.get('laps') else []
            size = statistics.median(r['distance_m'] for r in reps)
            if len(old) < 2 or abs(statistics.median(r['distance_m'] for r in old) - size) > 0.2 * size:
                continue
            metres, seconds = sum(r['distance_m'] for r in old), sum(r['duration_s'] for r in old)
            row.update(reps=len(old), rep_pace=pace(metres / 1000, seconds / 60),
                       rep_hr=round(statistics.mean(r['avg_hr'] for r in old)))
        elif abs(a['km'] - main['km']) > 0.35 * main['km'] or \
                (a['minutes'] / a['km'] >= history.easy_pace_limit()) != slow:
            continue
        out.append(row)
        if len(out) == 5:
            break
    return out


def context(day: date) -> Dict[str, Any]:
    """What the comment needs to judge a session: the last race, the next marathon and the plan."""
    try:
        races = plan_store.load_races()
    except NotionError as e:
        logger.warning("Races not available: %s", e)
        races = []
    out: Dict[str, Any] = {'plan_this_week': plan_week(history.monday(day)),
                           'plan_next_week': plan_week(history.monday(day) + timedelta(days=7))}
    past = [r for r in races if r['race_date'] < day.isoformat() and r.get('status') != 'cancelled']
    if past:
        last = max(past, key=lambda r: r['race_date'])
        out['last_race'] = {'name': last['race_name'],
                            'days_ago': (day - date.fromisoformat(last['race_date'])).days}
    ahead = next((r for r in plan_store.upcoming(races, day) if float(r.get('distance_km') or 0) >= 42), None)
    if ahead:
        out['next_marathon'] = {'name': ahead['race_name'], 'target_time': ahead.get('target_time'),
                                'weeks_away': (date.fromisoformat(ahead['race_date']) - day).days // 7}
        if ahead.get('target_seconds'):
            out['next_marathon']['target_pace'] = pace(float(ahead['distance_km']), ahead['target_seconds'] / 60)
    return out


def other_line(db, a: Dict) -> str:
    if history.is_strength(a):
        return f"💪 <b>Strength</b> · {a['minutes']:.0f} min · {strength_count(db, date.fromisoformat(a['day']))} this week"
    icon, label = OTHER.get(a['type']) or ('🏅', tidy_title(a['name']) or a['type'])
    return (f'{icon} <b>{escape(label)}</b>' + (f" · {a['km']:.1f} km" if a['km'] >= 0.1 else '')
            + f" · {a['minutes']:.0f} min" + (f" · HR {a['hr']}" if a['hr'] else ''))


def other_card(db, a: Dict) -> Dict[str, Any]:
    day = date.fromisoformat(a['day'])
    past = [{'date': p['day'], 'type': p['type'], 'km': round(p['km'], 1), 'minutes': round(p['minutes'])}
            for p in history.load(db, day - timedelta(days=28), day - timedelta(days=1)) if p['type'] == a['type']]
    return {'card': other_line(db, a) + '\n' + week_line(db, day),
            'facts': {'session': a['type'], 'date': a['day'], 'same_type_last_28_days': past, **context(day)}}


def sessions(runs: List[Dict]) -> List[List[Dict]]:
    """Runs recorded back to back belong to one session."""
    groups: List[List[Dict]] = []
    for r in sorted(runs, key=lambda a: a['start']):
        if groups:
            last = groups[-1][-1]
            ended = datetime.fromisoformat(last['start']) + timedelta(minutes=last['minutes'])
            if datetime.fromisoformat(r['start']) - ended <= SESSION_GAP:
                groups[-1].append(r)
                continue
        groups.append([r])
    return groups


def cards(db, ids: List[str]) -> List[Dict[str, Any]]:
    rows = {a['id']: a for a in history.load(db)}
    found = [rows[i] for i in ids if i in rows]
    # Without any distance there is no pace to show.
    runs = [a for a in found if history.is_run(a) and a['km'] >= 0.1]
    out = [{'ids': [a['id'] for a in g], 'start': g[0]['start'], **run_card(db, g)} for g in sessions(runs)]
    out += [{'ids': [a['id']], 'start': a['start'], **other_card(db, a)} for a in found if a not in runs]
    return sorted(out, key=lambda m: m['start'])


# ============================================================================
# THE DAY
# ============================================================================

def check_alerts() -> Dict[str, Any]:
    """The daily checks. They sync first, so run this before reading the history."""
    import coach_check
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        coach_check.main()
    return json.loads(printed.getvalue())


def day_part(a: Dict) -> str:
    label = 'run' if history.is_run(a) else 'strength' if history.is_strength(a) else \
        (OTHER.get(a['type']) or ('', tidy_title(a['name']) or a['type']))[1].lower()
    return f"{label} {a['km']:.1f} km" if a['km'] >= 0.1 else f"{label} {a['minutes']:.0f} min"


def daily(db, day: date, checked: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    done = history.load(db, day, day)
    alerts = checked.get('alerts') or []
    due: List[Dict] = []
    if plan_store.configured():
        import notion_plan
        try:
            due = notion_plan.show(today=day)['checkpoints_due']
        except NotionError as e:
            logger.warning("Checkpoints not available: %s", e)
    if not (done or alerts or due or checked.get('error')):
        return None
    lines = [f'📅 <b>{day:%a} {day.day} {day:%b}</b>',
             'Today: ' + (', '.join(escape(day_part(a)) for a in done) or 'rest'),
             week_line(db, day), f'💪 Strength {strength_count(db, day)}']
    lines += [f"⚠️ {escape(a['message'])}" for a in alerts]
    if checked.get('error'):
        lines.append("⚠️ Garmin didn't sync, so today may be incomplete")
    elif not alerts:
        lines.append('✅ No alerts')
    return {'card': '\n'.join(lines), 'facts': {'alerts': alerts, 'checkpoints_due': due, **context(day)}}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('ids', nargs='*')
    p.add_argument('--daily', action='store_true')
    a = p.parse_args()
    if not a.ids and not a.daily:
        p.error('pass activity ids or --daily')
    checked = check_alerts() if a.daily else {}
    db = history.connect()
    history.sync_caches(db)
    out = daily(db, datetime.now(timezone.utc).date(), checked) if a.daily else cards(db, a.ids)
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
