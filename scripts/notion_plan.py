#!/usr/bin/env python3
"""
Read and update the training plan in Notion.

Usage:
  python3 scripts/notion_plan.py show [--full]     this week, next week, races, checkpoints (--full: plan text too)
  python3 scripts/notion_plan.py review --pain "none" --text "..." [--week YYYY-MM-DD]
  python3 scripts/notion_plan.py month-review --text "..." [--month YYYY-MM]
  python3 scripts/notion_plan.py checkpoint --name "..." --status Passed|Missed|Moved --result "..." [--date YYYY-MM-DD]
  python3 scripts/notion_plan.py set-week --week YYYY-MM-DD [--target "..."] [--long-run "..."] [--focus "..."]
  python3 scripts/notion_plan.py publish-history [--all]   recent months (or every month), marathon blocks and their pages

Setup, run once by hand:
  python3 scripts/notion_plan.py setup --seed FILE [--apply]
  python3 scripts/notion_plan.py retire-local [--apply]

The review commands take the numbers from the training history themselves; only the words are passed in.
Races are changed with marathon_config.py.
"""

import argparse
import json
import os
import sys
from datetime import date, timedelta
from typing import Any, Dict, List

import utils  # noqa: F401  (loads .env before the settings below are read)
import plan_store
from notion_api import NotionError

STATUSES = ['Planned', 'Passed', 'Missed', 'Moved']


def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def week_title(start: date) -> str:
    return start.isoformat()


def tidy(row: Dict) -> Dict:
    return {k: v for k, v in row.items() if v is not None and k != '_id'}


def show(full: bool = False, today: date = None) -> Dict[str, Any]:
    today = today or date.today()
    store = plan_store.store()
    this = monday(today)
    weeks = {r.get('Start'): tidy(r) for r in store.read('Weeks')}
    checkpoints = sorted((tidy(r) for r in store.read('Checkpoints')), key=lambda r: r.get('Date') or '9999')
    is_open = lambda c: c.get('Status') in (None, 'Planned', 'Moved')
    out = {
        'today': today.isoformat(),
        'this_week': weeks.get(this.isoformat()),
        'next_week': weeks.get((this + timedelta(weeks=1)).isoformat()),
        'upcoming_races': plan_store.upcoming(plan_store.load_races(), today),
        'checkpoints_due': [c for c in checkpoints if is_open(c) and (c.get('Date') or '9999') <= today.isoformat()],
        'checkpoints_ahead': [c for c in checkpoints if is_open(c) and (c.get('Date') or '9999') > today.isoformat()],
        'checkpoints_done': [c for c in checkpoints if not is_open(c)],
    }
    if full:
        out['plan'] = store.read(plan_store.PLAN_PAGE)
    if store.stale_since:
        out['warning'] = (f'Notion could not be read: {store.stale_reason}. This is the last good copy, '
                          f'from {store.stale_since}. Tell the athlete it may be out of date.')
    return out


def review(week: date, pain: str, text: str) -> Dict[str, Any]:
    import history
    db = history.connect()
    history.sync_caches(db)
    start = monday(week)
    n = history.week(db, start)
    values = {'Start': start.isoformat(), 'Actual km': n['km'], 'Longest km': n['longest_km'],
              'Easy run HR': n['easy_run_hr'], 'Strength sessions': n['strength_sessions'],
              'Pain': pain, 'Review': text}
    done = plan_store.store().upsert('Weeks', week_title(start), values)
    out = {'saved': f'week {start}', 'row': done, 'numbers': n}
    import marathon_pages
    try:
        out['pages_refreshed'] = marathon_pages.publish(db, plan_store.store(), plan_store.load_races(),
                                                        current_only=True)
    except NotionError as e:
        out['pages_error'] = str(e)     # the review itself is saved
    return out


def month_values(m: Dict) -> Dict[str, Any]:
    return {'Km': m['km'], 'Runs': m['runs'], 'Longest km': m['longest_km'], 'Easy run HR': m['easy_run_hr'],
            'Strength sessions': m['strength_sessions'], 'Fitness (CTL)': m['fitness_ctl']}


def month_review(month: str, text: str) -> Dict[str, Any]:
    import history
    db = history.connect()
    history.sync_caches(db)
    found = next((m for m in history.months(db) if m['month'] == month), None)
    done = plan_store.store().upsert('Months', month, {**(month_values(found) if found else {}), 'Review': text})
    return {'saved': f'month {month}', 'row': done, 'numbers': found}


def publish_history(every_month: bool = False) -> Dict[str, Any]:
    """Past months and marathon blocks. Leaves any Review text alone."""
    import history
    db = history.connect()
    history.sync_caches(db)
    store = plan_store.store()
    months = history.months(db, None if every_month else 3)
    for m in months:
        store.upsert('Months', m['month'], month_values(m))
    races = plan_store.load_races()
    blocks = history.blocks(db, races)
    for b in blocks:
        store.upsert('Training blocks', b['race'], {
            'Race date': b['race_date'], 'Finish': b['finish_time'], 'Average week km': b['average_week_km'],
            'Peak week km': b['peak_week_km'], 'Longest run km': b['longest_run_km'],
            'Runs 28 km+': b['runs_28k_plus'], 'Strength sessions': b['strength_sessions'],
            'Fitness (CTL)': b['fitness_ctl'], 'Weeks with data': b['weeks_with_runs'],
            'Weekly km': ', '.join(f'{k:g}' for k in b['weekly_km'])})
    import marathon_pages
    return {'months': len(months), 'training_blocks': [b['race'] for b in blocks],
            'pages': marathon_pages.publish(db, store, races)}


def checkpoint(name: str, status: str, result: str, when: str = None) -> Dict[str, Any]:
    store = plan_store.store()
    if not plan_store.find_row(store.read('Checkpoints', fresh=True), 'Checkpoint', name):
        names = [r.get('Checkpoint') for r in store.read('Checkpoints')]
        raise NotionError(f'No checkpoint called "{name}". Existing: {names}')
    if status == 'Moved' and not when:
        raise NotionError('A moved checkpoint needs its new --date')
    values = {'Status': status, 'Result': result, **({'Date': when} if when else {})}
    store.upsert('Checkpoints', name, values)
    return {'saved': name, 'status': status}


def set_week(week: date, changes: Dict[str, Any]) -> Dict[str, Any]:
    start = monday(week)
    if not changes:
        raise NotionError('Nothing to change: pass --target, --long-run or --focus')
    done = plan_store.store().upsert('Weeks', week_title(start), {'Start': start.isoformat(), **changes})
    return {'saved': f'week {start}', 'row': done, 'changed': changes}


def setup(seed_file: str, apply: bool) -> Dict[str, Any]:
    """Create the page and tables, then add seed rows that aren't there yet. Existing rows are never changed."""
    with open(seed_file, encoding='utf-8') as f:
        seed = json.load(f)
    store = plan_store.store()
    rows: Dict[str, List[Dict]] = {t: list(seed.get(t, [])) for t in ('Races', 'Weeks', 'Checkpoints')}
    named = {(r.get('Race') or '').lower() for r in rows['Races']}
    rows['Races'] += [{'Race': r['race_name'], **plan_store.row_from_race(r)}
                      for r in plan_store.legacy_races() if r['race_name'].lower() not in named]
    for table, items in rows.items():
        unknown = {k for r in items for k in r} - set(plan_store.SCHEMAS[table])
        if unknown:
            raise NotionError(f'Seed has unknown {table} columns: {sorted(unknown)}')
    existing = store.discover()
    plan = {'already_there': sorted(existing),
            'to_create': [n for n in [n for _, _, names in plan_store.LAYOUT for n in names] if n not in existing],
            'seed_rows': {t: len(items) for t, items in rows.items()}}
    if not apply:
        return {'dry_run': True, **plan}
    created = store.create_missing(seed['plan_markdown'])
    added: Dict[str, int] = {}
    for table, items in rows.items():
        title = plan_store.title_property(table)
        have = store.read(table, fresh=True)
        for item in items:
            if not plan_store.find_row(have, title, item[title]):
                store.client.create_row(store._id(table), {
                    k: plan_store.to_property(plan_store.SCHEMAS[table][k], v) for k, v in item.items()})
                added[table] = added.get(table, 0) + 1
        store._memo.pop(table, None)
        store.read(table, fresh=True)       # proves it reads back, and fills the last-good copy
    store.read(plan_store.PLAN_PAGE, fresh=True)
    return {'created': created, 'rows_added': added}


def retire_local(apply: bool) -> Dict[str, Any]:
    """Set marathons.json aside once every race in it is in Notion."""
    path = plan_store._path('marathons.json')
    if not os.path.exists(path):
        return {'status': 'nothing to do: marathons.json is already gone'}
    rows = plan_store.store().read('Races', fresh=True)
    missing = [r['race_name'] for r in plan_store.legacy_races()
               if not plan_store.find_row(rows, 'Race', r['race_name'])]
    if missing:
        raise NotionError(f'Not in Notion yet, so marathons.json stays: {missing}')
    if apply:
        os.replace(path, path + '.moved-to-notion')
    return {'status': 'moved aside' if apply else 'dry run: ready to move aside', 'races_checked': len(rows)}


def main() -> int:
    parser = argparse.ArgumentParser(description='Training plan in Notion')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('show')
    p.add_argument('--full', action='store_true')
    p = sub.add_parser('review')
    p.add_argument('--week', type=date.fromisoformat, default=None)
    p.add_argument('--pain', required=True)
    p.add_argument('--text', required=True)
    p = sub.add_parser('month-review')
    p.add_argument('--month', help='default: last month')
    p.add_argument('--text', required=True)
    p = sub.add_parser('checkpoint')
    p.add_argument('--name', required=True)
    p.add_argument('--status', required=True, choices=STATUSES)
    p.add_argument('--result', required=True)
    p.add_argument('--date', type=date.fromisoformat)
    p = sub.add_parser('set-week')
    p.add_argument('--week', type=date.fromisoformat, required=True)
    p.add_argument('--target')
    p.add_argument('--long-run')
    p.add_argument('--focus')
    p = sub.add_parser('publish-history')
    p.add_argument('--all', action='store_true')
    p = sub.add_parser('setup')
    p.add_argument('--seed', required=True)
    p.add_argument('--apply', action='store_true')
    p = sub.add_parser('retire-local')
    p.add_argument('--apply', action='store_true')
    a = parser.parse_args()

    today = date.today()
    if not plan_store.configured():
        print(json.dumps({'error': 'Notion is not connected: NOTION_TOKEN and NOTION_PAGE_ID are not set.'}))
        return 1
    try:
        if a.command == 'show':
            out = show(a.full, today)
        elif a.command == 'review':
            out = review(a.week or today, a.pain, a.text)
        elif a.command == 'month-review':
            out = month_review(a.month or (today.replace(day=1) - timedelta(days=1)).strftime('%Y-%m'), a.text)
        elif a.command == 'checkpoint':
            out = checkpoint(a.name, a.status, a.result, a.date and a.date.isoformat())
        elif a.command == 'set-week':
            changes = {'Target km': a.target, 'Long run': a.long_run, 'Focus': a.focus}
            out = set_week(a.week, {k: v for k, v in changes.items() if v is not None})
        elif a.command == 'publish-history':
            out = publish_history(a.all)
        elif a.command == 'setup':
            out = setup(a.seed, a.apply)
        else:
            out = retire_local(a.apply)
    except NotionError as e:
        print(json.dumps({'error': str(e), 'saved': False}, ensure_ascii=False))
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
