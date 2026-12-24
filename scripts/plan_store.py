#!/usr/bin/env python3
"""
The plan, races, checkpoints and reviews: one home, in Notion.

With NOTION_TOKEN and NOTION_PAGE_ID set, Notion is the only place these are written. Every
read goes to Notion first and refreshes notion_cache.json, a last-good copy that is used only
when Notion can't be reached and is never edited or written back. Writes fail loudly instead of
falling back to a local file, because a second copy is exactly what this design avoids.

Without those settings, races come from marathons.json as before.
"""

import json
import os
import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from notion_api import Notion, NotionError, parse_id, to_property

PLAN_PAGE = 'Training plan'
COMPARE_PAGE = 'Marathon comparison'
PAGES = {PLAN_PAGE, COMPARE_PAGE}

SCHEMAS: Dict[str, Dict[str, str]] = {
    'Races': {
        'Race': 'title', 'Date': 'date', 'Distance km': 'number', 'Status': 'select', 'Target': 'rich_text',
        'Finish': 'rich_text', 'Block start': 'date', 'Average HR': 'number', 'Notes': 'rich_text'},
    'Weeks': {
        'Week': 'title', 'Start': 'date', 'Phase': 'rich_text', 'Target km': 'rich_text', 'Long run': 'rich_text',
        'Focus': 'rich_text', 'Actual km': 'number', 'Longest km': 'number', 'Easy run HR': 'number',
        'Strength sessions': 'number', 'Pain': 'rich_text', 'Review': 'rich_text'},
    'Checkpoints': {
        'Checkpoint': 'title', 'Date': 'date', 'Target': 'rich_text', 'If missed': 'rich_text',
        'Status': 'select', 'Result': 'rich_text'},
    'Months': {
        'Month': 'title', 'Km': 'number', 'Runs': 'number', 'Longest km': 'number', 'Easy run HR': 'number',
        'Strength sessions': 'number', 'Fitness (CTL)': 'number', 'Review': 'rich_text'},
    'Training blocks': {
        'Race': 'title', 'Race date': 'date', 'Finish': 'rich_text', 'Average week km': 'number',
        'Peak week km': 'number', 'Longest run km': 'number', 'Runs 28 km+': 'number',
        'Strength sessions': 'number', 'Fitness (CTL)': 'number', 'Weeks with data': 'number',
        'Weekly km': 'rich_text'},
}
OPTIONS = {'Races': ['Planned', 'Completed', 'Cancelled'],
           'Checkpoints': ['Planned', 'Passed', 'Missed', 'Moved']}

# The Marathon page, top to bottom. New items land at the end of the page, so this is also the build order.
LAYOUT = [
    ('Now', 'What to do this week, and what is coming up.', ['Weeks', 'Checkpoints', 'Races']),
    ('The plan', 'The goal, the phases and the race plan.', [PLAN_PAGE]),
    ('Looking back', 'Filled in by the coach.', [COMPARE_PAGE, 'Training blocks', 'Months']),
]


def _config_dir() -> str:
    base = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    return os.path.join(base, 'marathon-training-coach')


def _path(name: str) -> str:
    return os.path.join(_config_dir(), name)


def _read_json(name: str, default: Any) -> Any:
    try:
        with open(_path(name), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def _write_json(name: str, payload: Any) -> None:
    path = _path(name)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f'{path}.{os.getpid()}.tmp'     # a chat and a scheduled job can save at the same moment
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def configured() -> bool:
    return bool(os.environ.get('NOTION_TOKEN', '').strip() and os.environ.get('NOTION_PAGE_ID', '').strip())


def title_property(table: str) -> str:
    return next(name for name, kind in SCHEMAS[table].items() if kind == 'title')


class PlanStore:
    IDS, CACHE = 'notion_ids.json', 'notion_cache.json'

    def __init__(self, client: Optional[Notion] = None, parent: Optional[str] = None):
        self.client = client or Notion(os.environ['NOTION_TOKEN'].strip())
        self.parent = parent or parse_id(os.environ['NOTION_PAGE_ID'])
        self._memo: Dict[str, Any] = {}
        self.stale_since: Optional[str] = None    # set when a read fell back to the last-good copy
        self.stale_reason = ''

    # --- locating things ---------------------------------------------------

    def _ids(self) -> Dict[str, str]:
        saved = _read_json(self.IDS, {})
        return dict(saved.get('ids') or {}) if saved.get('parent') == self.parent else {}

    def _save_ids(self, ids: Dict[str, str]) -> None:
        _write_json(self.IDS, {'parent': self.parent, 'ids': ids})

    def discover(self) -> Dict[str, str]:
        """Find the plan page and tables under the parent page by title."""
        ids: Dict[str, str] = {}
        for block in self.client.children(self.parent):
            kind = block.get('type')
            title = (block.get(kind) or {}).get('title') if kind in ('child_page', 'child_database') else None
            if not title or title in ids:
                continue
            if kind == 'child_page' and title in PAGES:
                ids[title] = block['id']
            elif kind == 'child_database' and title in SCHEMAS:
                ids[title] = self.client.data_source_id(block['id'])
        self._save_ids(ids)
        return ids

    def _id(self, name: str) -> str:
        found = self._ids().get(name) or self.discover().get(name)
        if not found:
            raise NotionError(f'"{name}" was not found under the Marathon page. Run notion_plan.py setup.')
        return found

    def page_id(self, name: str) -> str:
        return self._id(name)

    # --- reading -----------------------------------------------------------

    def _fetch(self, name: str) -> Any:
        def get() -> Any:
            if name in PAGES:
                return self.client.markdown(self._id(name))
            return self.client.rows(self._id(name), list(SCHEMAS[name]))
        try:
            return get()
        except NotionError as e:
            if e.status != 404:
                raise
            self._save_ids({})      # recreated since we saved its id: look once more
            return get()

    def read(self, name: str, fresh: bool = False) -> Any:
        """The plan text or a table's rows. `fresh` refuses the last-good copy."""
        if name in self._memo:
            return self._memo[name]
        try:
            value = self._fetch(name)
        except NotionError as e:
            saved = _read_json(self.CACHE, {}).get(name)
            if fresh or not saved:
                raise
            self.stale_since = min(filter(None, [self.stale_since, saved['fetched_at']]))
            self.stale_reason = str(e)
            return saved['value']
        self._memo[name] = value
        cache = _read_json(self.CACHE, {})
        cache[name] = {'fetched_at': datetime.now(timezone.utc).isoformat(timespec='minutes'), 'value': value}
        _write_json(self.CACHE, cache)
        return value

    # --- writing -----------------------------------------------------------

    def upsert(self, table: str, key: str, values: Dict[str, Any]) -> str:
        """Set the named properties on the row titled `key`, creating it if needed."""
        schema = SCHEMAS[table]
        title = title_property(table)
        props = {name: to_property(schema[name], value) for name, value in values.items() if name != title}
        row = find_row(self.read(table, fresh=True), title, key)
        if row:
            self.client.update_row(row['_id'], props)
            row.update(values)
        else:
            new_id = self.client.create_row(self._id(table), {title: to_property('title', key), **props})
            self._memo[table].append({'_id': new_id, title: key, **values})
        return 'updated' if row else 'created'

    def remove(self, table: str, key: str) -> bool:
        row = find_row(self.read(table, fresh=True), title_property(table), key)
        if row:
            self.client.trash(row['_id'])
            self._memo.pop(table, None)
        return bool(row)

    def create_missing(self, plan_markdown: str) -> List[str]:
        """Create whichever of the page and tables don't exist yet. Never touches existing ones."""
        ids, made = self.discover(), []
        for heading, note, names in LAYOUT:
            if not any(name in ids for name in names):
                self.client.append_section(self.parent, heading, note)
            for name in names:
                if name in ids:
                    continue
                if name in PAGES:
                    text = plan_markdown if name == PLAN_PAGE else 'Filled in by notion_plan.py publish-history.'
                    ids[name] = self.client.create_page(self.parent, name, text)
                else:
                    config = {column: {kind: {'options': [{'name': o} for o in OPTIONS[name]]} if kind == 'select' else {}}
                              for column, kind in SCHEMAS[name].items()}
                    ids[name] = self.client.create_database(self.parent, name, config)
                self._save_ids(ids)
                made.append(name)
        return made


def find_row(rows: List[Dict], column: str, key: str) -> Optional[Dict]:
    wanted = key.strip().lower()
    return next((r for r in rows if (r.get(column) or '').strip().lower() == wanted), None)


_store: Optional[PlanStore] = None


def store() -> PlanStore:
    """One store per process, so a script reads each table at most once."""
    global _store
    if _store is None:
        _store = PlanStore()
    return _store


# ============================================================================
# RACES, in the dict shape the coach scripts already use
# ============================================================================

def seconds(text: Optional[str]) -> Optional[int]:
    m = re.fullmatch(r'(\d{1,2}):(\d{2}):(\d{2})', (text or '').strip())
    return int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) if m else None


def race_from_row(row: Dict) -> Dict[str, Any]:
    race = {'race_name': row.get('Race'), 'race_date': row.get('Date'), 'distance_km': row.get('Distance km'),
            'status': (row.get('Status') or 'Planned').lower(), 'target_time': row.get('Target'),
            'finish_time': row.get('Finish'), 'start_date': row.get('Block start'),
            'avg_hr': row.get('Average HR'), 'notes': row.get('Notes'),
            'target_seconds': seconds(row.get('Target')), 'finish_seconds': seconds(row.get('Finish'))}
    if race['finish_seconds'] and race['distance_km']:
        pace = race['finish_seconds'] / race['distance_km']
        race['avg_pace_min_km'] = f'{int(pace // 60)}:{int(pace % 60):02d}'
    return {k: v for k, v in race.items() if v is not None}


def row_from_race(race: Dict) -> Dict[str, Any]:
    status = race.get('status') or ('completed' if race.get('finish_time') else 'planned')
    return {'Date': race.get('race_date'), 'Distance km': race.get('distance_km'),
            'Status': status.capitalize(), 'Target': race.get('target_time'), 'Finish': race.get('finish_time'),
            'Block start': race.get('start_date'), 'Average HR': race.get('avg_hr'), 'Notes': race.get('notes')}


def legacy_races() -> List[Dict]:
    data = _read_json('marathons.json', [])
    return data if isinstance(data, list) else []


def load_races(fresh: bool = False) -> List[Dict]:
    if not configured():
        return legacy_races()
    races = [race_from_row(r) for r in store().read('Races', fresh) if r.get('Race') and r.get('Date')]
    return sorted(races, key=lambda r: r['race_date'])


def save_race(race: Dict) -> None:
    if configured():
        store().upsert('Races', race['race_name'], row_from_race(race))
        return
    races = [r for r in legacy_races() if r.get('race_name', '').lower() != race['race_name'].lower()] + [race]
    _write_json('marathons.json', sorted(races, key=lambda r: r.get('race_date', '')))


def remove_race(name: str) -> bool:
    if configured():
        return store().remove('Races', name)
    races = legacy_races()
    kept = [r for r in races if r.get('race_name', '').lower() != name.lower()]
    if len(kept) < len(races):
        _write_json('marathons.json', kept)
    return len(kept) < len(races)


def upcoming(races: List[Dict], today: Optional[date] = None) -> List[Dict]:
    now = (today or date.today()).isoformat()
    return sorted((r for r in races if (r.get('race_date') or '') >= now
                   and r.get('status') not in ('completed', 'cancelled')), key=lambda r: r['race_date'])
