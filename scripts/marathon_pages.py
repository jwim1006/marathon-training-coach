#!/usr/bin/env python3
"""
A training page per marathon, laid out like a training sheet: a row per week, a column per day.

Each page is the body of that race's row in the Notion "Training blocks" table, and one more page
puts all the marathons side by side. Everything above the "Notes" heading is rebuilt from
history.db; everything from that heading down belongs to the athlete and is always kept.

Run through notion_plan.py: `publish-history` builds every page, and the weekly review refreshes
the block that is under way.
"""

import re
import statistics
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

import history
from history import BLOCK_WEEKS, monday

NOTES = '## Notes'
NOTES_START = f'{NOTES}\n\nYours to write in. Everything above this heading is rebuilt from Garmin; from here down is kept.'
DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
REPS = {'short_reps', 'km_reps', 'long_reps'}
KIND_LABELS = {'tempo': 'Tempo', 'long_run': 'Long run'}
# Garmin's own titles say where, not what: "Solihull Running", "Treadmill Running".
AUTO_TITLE = re.compile(r'(^|\s)(running|run)$|^zwift', re.I)
OTHER_SPORTS = [('swim', re.compile(r'swim', re.I)), ('ride', re.compile(r'cycl|ride|bike|zwift', re.I))]
LONG_KM = 24


def clock(minutes: float) -> str:
    s = round(minutes * 60)
    return f'{s // 3600}:{s // 60 % 60:02}:{s % 60:02}'


def pace(km: float, minutes: float) -> str:
    return history._pace(km, minutes * 60) or ''


def cell_text(text: str) -> str:
    """Text safe inside a Notion markdown table cell."""
    return re.sub(r'([\\|<>*_`\[\]$~])', r'\\\1', ' '.join(text.split()))


# ============================================================================
# WHAT EACH DAY WAS
# ============================================================================

def rep_summary(laps: List[Dict]) -> str:
    """'8 × 1600 m @ 4:09', or a range when the reps differ. Empty when no reps are found."""
    from workout_analysis import analyze_intervals
    reps = analyze_intervals(laps)['reps'] if laps else []
    if len(reps) < 2:
        return ''
    sizes = [r['distance_m'] for r in reps]
    seconds = sum(r['duration_s'] for r in reps)
    at = f" @ {pace(sum(sizes) / 1000, seconds / 60)}"
    middle = statistics.median(sizes)
    if all(abs(s - middle) <= max(60, 0.06 * middle) for s in sizes):
        step = 100 if middle >= 700 else 50
        return f'{len(reps)} × {round(middle / step) * step} m{at}'
    return f'{len(reps)} reps, {round(min(sizes) / 100) * 100}–{round(max(sizes) / 100) * 100} m{at}'


def rep_pace_for(title: str, reps: str) -> str:
    """' (reps @ 3:53)' when the detected rep count is one the athlete's own name mentions.

    Detection misreads mixed sets and short jogs, so a count that isn't in the name isn't trusted.
    """
    count = re.match(r'\d+', reps)
    if not count or count.group() not in re.findall(r'\d+', title):
        return ''
    return f" (reps @ {reps.rsplit(' @ ', 1)[1]})"


def day_cell(activities: List[Dict], sessions: Dict[str, Dict], race: str = '') -> str:
    runs = [a for a in activities if history.is_run(a) and a['km'] >= 0.3]
    parts = []
    if runs:
        main = max(runs, key=lambda a: a['km'])
        kinds = [sessions[r['id']] for r in runs if r['id'] in sessions]
        reps = next((s for s in (rep_summary(k['laps']) for k in kinds if k['kind'] in REPS) if s), '')
        title = next((r['name'] for r in sorted(runs, key=lambda a: -a['km'])
                      if r['name'] and not AUTO_TITLE.search(r['name'])), '')
        kind = next((KIND_LABELS[k['kind']] for k in kinds if k['kind'] in KIND_LABELS), '')
        # The athlete's own name for a session beats anything worked out from the laps.
        label = race or (title + rep_pace_for(title, reps) if title else reps or kind)
        total = sum(r['km'] for r in runs)
        head = f'{total:.1f} km'
        if not label or label != reps:
            head += f' @ {pace(main["km"], main["minutes"])}'
        parts.append(f'**{head}**' if race or any(k['kind'] != 'easy' for k in kinds) or main['km'] >= LONG_KM else head)
        if label:
            parts.append(cell_text(label))
        if main['hr']:
            parts.append(f'HR {main["hr"]}')
    elif race:
        parts.append(f'**{cell_text(race)}**')
    gym = sum(a['minutes'] for a in activities if history.is_strength(a))
    if gym:
        parts.append(f'Gym {gym:.0f} min')
    for label, pattern in OTHER_SPORTS:
        if any(a['type'].lower() == label or (a['type'] == 'Workout' and pattern.search(a['name'] or ''))
               for a in activities if not history.is_run(a)):
            parts.append(label.capitalize())
    return '<br />'.join(parts)


def key_sessions(db) -> Dict[str, Dict]:
    """Activity id -> kind and laps, in the shape workout_analysis reads."""
    out: Dict[str, Dict] = {}
    for r in db.execute("SELECT id, kind FROM key_sessions WHERE source='garmin' AND fetched_at IS NOT NULL"):
        out[r['id']] = {'kind': r['kind'], 'laps': []}
    for r in db.execute("SELECT * FROM laps WHERE source='garmin' ORDER BY activity_id, lap"):
        if r['activity_id'] in out:
            out[r['activity_id']]['laps'].append({
                'distance': r['km'] * 1000, 'moving_time': r['seconds'], 'average_heartrate': r['hr'] or 0,
                'max_heartrate': r['max_hr'] or 0,
                'average_speed': r['km'] * 1000 / r['seconds'] if r['seconds'] else 0})
    return out


# ============================================================================
# PAGES
# ============================================================================

def table(header: List[str], rows: List[List[Any]]) -> str:
    lines = [header, ['---'] * len(header), *rows]
    return '\n'.join('| ' + ' | '.join('' if c is None else str(c) for c in line) + ' |' for line in lines)


def short_date(d: date) -> str:
    return f'{d.day} {d:%b}'


def block_page(db, race: Dict, races: List[Dict], sessions: Dict[str, Dict], plan: Optional[Dict[str, Dict]] = None,
               today: Optional[date] = None) -> str:
    """The generated part of one marathon's page."""
    today = today or date.today()
    race_day = date.fromisoformat(race['race_date'])
    race_week = monday(race_day)
    first = race_week - timedelta(weeks=BLOCK_WEEKS - 1)
    by_day: Dict[str, List[Dict]] = {}
    for a in history.load(db, first, race_week + timedelta(days=6)):
        by_day.setdefault(a['day'], []).append(a)
    race_on = {r['race_date']: r['race_name'] + (f", {r['finish_time']}" if r.get('finish_time') else '')
               for r in races if r.get('status') == 'completed'}
    plan = plan or {}
    planned = any((first + timedelta(weeks=i)).isoformat() in plan for i in range(BLOCK_WEEKS))

    rows = []
    for i in range(BLOCK_WEEKS):
        start = first + timedelta(weeks=i)
        if start > today and not planned:
            break
        days = [start + timedelta(days=d) for d in range(7)]
        acts = [a for d in days for a in by_day.get(d.isoformat(), [])]
        n = history.summarise([a for a in acts if a['day'] < race['race_date']])
        left = BLOCK_WEEKS - 1 - i
        target = plan.get(start.isoformat(), {}).get('Target km')
        cells = [day_cell(by_day.get(d.isoformat(), []), sessions, race_on.get(d.isoformat(), '')) or
                 ('' if d >= today or d > race_day else 'Rest') for d in days]
        done = start <= today
        rows.append([f'**{short_date(start)}**<br />' + (f'{left} to go' if left else 'Race week'), *cells,
                     *([cell_text(str(target)) if target else ''] if planned else []),
                     f'**{n["km"]:.0f}**' if done else '', f'{n["longest_km"]:.0f}' if done and n['runs'] else '',
                     n['easy_run_hr'] if done else ''])
    header = ['Week', *DAYS, *(['Plan km'] if planned else []), 'Km', 'Longest', 'Easy HR']
    facts = [f"**Race:** {race_day.day} {race_day:%B %Y}"]
    for label, key in (('Finish', 'finish_time'), ('Target', 'target_time'), ('Average HR', 'avg_hr')):
        if race.get(key):
            facts.append(f'**{label}:** {race[key]}')
    if race.get('notes'):
        facts.append(f"**Race notes:** {cell_text(race['notes'])}")
    return ('## Result\n\n' + '\n'.join(f'- {f}' for f in facts)
            + '\n\n## Week by week\n\nKm in race week leaves out the race. Pace is min/km for the longest run of the day; '
              'reps show the average rep pace.\n\n' + table(header, rows))


def label(block: Dict) -> str:
    year = block['race_date'][:4]
    return cell_text(block['race'] if year in block['race'] else f"{block['race']} {year}")


def comparison_page(blocks: List[Dict]) -> str:
    """Every marathon side by side: totals first, then week by week."""
    if not blocks:
        return 'Nothing to compare yet.'
    ordered = sorted(blocks, key=lambda b: b['race_date'], reverse=True)
    totals = table(
        ['Marathon', 'Finish', 'Km a week', 'Peak week', 'Last 2 weeks', 'Run days a week', 'Runs 28 km+', 'Longest',
         'Gym a week', 'Best half in the year before'],
        [[label(b), b['finish_time'], f"{b['average_week_km']:.0f}", f"{b['peak_week_km']:.0f}",
          ' / '.join(f'{k:.0f}' for k in b['weekly_km'][-2:]), b['run_days_per_week'], b['runs_28k_plus'],
          f"{b['longest_run_km']:.0f}", b['strength_per_week'], b['best_half_before'] or ''] for b in ordered])
    names = [label(b) for b in ordered]

    def weekly(key: str) -> str:
        length = max(len(b[key]) for b in ordered)
        return table(['Weeks to go', *names],
                     [[length - i, *(f'{b[key][i]:.0f}' if i < len(b[key]) else '' for b in ordered)]
                      for i in range(length)])
    return ('## At a glance\n\nThe 15 weeks before each race week, newest first. Finish times are partly watch times, '
            'so check the Races table before quoting one.\n\n' + totals
            + '\n\n## Km each week\n\n' + weekly('weekly_km') + '\n\n## Longest run each week\n\n' + weekly('weekly_longest_km'))


def with_notes(generated: str, existing: str) -> str:
    """The new page text, keeping whatever the athlete wrote under Notes."""
    at = re.search(rf'^{re.escape(NOTES)}\b.*', existing or '', re.M | re.S)
    return f'{generated}\n\n{at.group(0).strip() if at else NOTES_START}'


def publish(db, store, races: List[Dict], current_only: bool = False, today: Optional[date] = None) -> List[str]:
    """Rebuild the marathon pages and the comparison. Returns the races written."""
    import plan_store
    today = today or date.today()
    rows = {r['Start']: r for r in store.read('Weeks')}
    sessions = key_sessions(db)
    done = []
    for race in history.marathons(races):
        race_day = date.fromisoformat(race['race_date'])
        begins = monday(race_day) - timedelta(weeks=BLOCK_WEEKS - 1)
        under_way = begins <= today <= race_day + timedelta(days=7)
        if today < begins or race.get('status') == 'cancelled' or (current_only and not under_way):
            continue
        row = plan_store.find_row(store.read('Training blocks'), 'Race', race['race_name'])
        if not row:
            store.upsert('Training blocks', race['race_name'], {'Race date': race['race_date']})
            row = plan_store.find_row(store.read('Training blocks'), 'Race', race['race_name'])
        page = block_page(db, race, races, sessions, rows, today)
        store.client.replace_markdown(row['_id'], with_notes(page, store.client.markdown(row['_id'])))
        done.append(race['race_name'])
    if done:
        page_id = store.page_id(plan_store.COMPARE_PAGE)
        current = history.compare(db, races, today).get('current')
        text = comparison_page(history.blocks(db, races, today) + ([current] if current else []))
        store.client.replace_markdown(page_id, with_notes(text, store.client.markdown(page_id)))
    return done
