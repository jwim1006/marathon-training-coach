#!/usr/bin/env python3
"""
Minimal Notion client (standard library only).

Retries follow Notion's guidance: 429 and 529 mean nothing was saved, so any request can be
repeated; other 5xx answers may hide a write that did succeed, so only reads and
set-to-this-value updates are repeated, never creates.
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterator, List, Optional

API = 'https://api.notion.com/v1'
VERSION = '2026-12-01'
TEXT_LIMIT = 2000        # characters per rich text item
MAX_TRIES = 4
MAX_WAIT = 30


class NotionError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def parse_id(value: str) -> str:
    """A page id from an id or a pasted page link."""
    path = urllib.parse.urlparse(value.strip()).path
    # The id is the last 32 characters: a title ending in a-f would otherwise run into it.
    found = re.search(r'[0-9a-fA-F]{32}$', path.rstrip('/').replace('-', ''))
    if not found:
        raise NotionError('NOTION_PAGE_ID is not a Notion page link or id')
    h = found[0].lower()
    return f'{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}'


def rich_text(text: str) -> List[Dict]:
    return [{'type': 'text', 'text': {'content': text[i:i + TEXT_LIMIT]}}
            for i in range(0, len(text), TEXT_LIMIT)]


def to_property(kind: str, value: Any) -> Dict:
    """A property value in the shape the API writes. None clears it."""
    if kind in ('title', 'rich_text'):
        return {kind: rich_text(str(value)) if value not in (None, '') else []}
    if value in (None, ''):
        return {kind: None}
    if kind == 'number':
        return {'number': float(value)}
    if kind == 'date':
        return {'date': {'start': str(value)}}
    if kind == 'select':
        return {'select': {'name': str(value)}}
    raise ValueError(f'unsupported property type {kind}')


def from_property(prop: Dict) -> Any:
    kind = prop.get('type')
    value = prop.get(kind)
    if kind in ('title', 'rich_text'):
        return ''.join(t.get('plain_text') or (t.get('text') or {}).get('content', '') for t in value or []) or None
    if kind == 'date':
        return (value or {}).get('start')
    if kind == 'select':
        return (value or {}).get('name')
    return value


class Notion:
    def __init__(self, token: str, timeout: int = 20):
        self._token = token
        self._timeout = timeout

    def request(self, method: str, path: str, body: Optional[Dict] = None, query: Optional[List] = None,
                repeatable: Optional[bool] = None) -> Dict:
        if repeatable is None:
            repeatable = method in ('GET', 'PATCH')
        url = f'{API}/{path}' + ('?' + urllib.parse.urlencode(query) if query else '')
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(1, MAX_TRIES + 1):
            req = urllib.request.Request(url, data=data, method=method, headers={
                'Authorization': f'Bearer {self._token}', 'Notion-Version': VERSION,
                'Content-Type': 'application/json'})
            wait = 2 ** attempt
            try:
                with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:
                message, status = self._explain(e), e.code
                retry = status in (429, 529) or (status >= 500 and repeatable)
                try:
                    wait = int(e.headers.get('Retry-After') or wait)
                except ValueError:
                    pass
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                message, status, retry = f'Notion unreachable ({type(e).__name__})', None, repeatable
            if not retry or attempt == MAX_TRIES or wait > MAX_WAIT:
                raise NotionError(message, status)
            time.sleep(wait)
        raise NotionError('Notion request failed')

    @staticmethod
    def _explain(e: urllib.error.HTTPError) -> str:
        try:
            body = json.load(e)
            detail = f"{body.get('code')}: {body.get('message')}"
        except (ValueError, OSError, AttributeError):
            detail = e.reason
        hint = {401: ' (check NOTION_TOKEN)',
                404: ' (is the Marathon page shared with the connection?)'}.get(e.code, '')
        return f'Notion HTTP {e.code} {detail}{hint}'

    # --- structure ---------------------------------------------------------

    def children(self, block_id: str) -> Iterator[Dict]:
        cursor = None
        while True:
            query = [('page_size', 100)] + ([('start_cursor', cursor)] if cursor else [])
            page = self.request('GET', f'blocks/{block_id}/children', query=query)
            yield from page.get('results', [])
            cursor = page.get('next_cursor')
            if not page.get('has_more') or not cursor:
                return

    def data_source_id(self, database_id: str) -> str:
        sources = self.request('GET', f'databases/{database_id}').get('data_sources') or []
        if not sources:
            raise NotionError(f'Notion database {database_id} has no readable data source')
        return sources[0]['id']

    def create_database(self, parent_page: str, title: str, properties: Dict[str, Dict]) -> str:
        """Create a database under a page; returns its data source id."""
        db = self.request('POST', 'databases', {
            'parent': {'type': 'page_id', 'page_id': parent_page}, 'title': rich_text(title),
            'is_inline': False, 'initial_data_source': {'properties': properties}})
        sources = db.get('data_sources')
        return sources[0]['id'] if sources else self.data_source_id(db['id'])

    def create_page(self, parent_page: str, title: str, markdown: str) -> str:
        return self.request('POST', 'pages', {
            'parent': {'page_id': parent_page}, 'properties': {'title': {'title': rich_text(title)}},
            'markdown': markdown})['id']

    def append_section(self, page_id: str, heading: str, note: str) -> None:
        self.request('PATCH', f'blocks/{page_id}/children', {'children': [
            {'type': 'heading_2', 'heading_2': {'rich_text': rich_text(heading)}},
            {'type': 'paragraph', 'paragraph': {'rich_text': rich_text(note)}}]}, repeatable=False)

    # --- content -----------------------------------------------------------

    def markdown(self, page_id: str) -> str:
        return self.request('GET', f'pages/{page_id}/markdown').get('markdown', '')

    def replace_markdown(self, page_id: str, text: str) -> None:
        self.request('PATCH', f'pages/{page_id}/markdown', {
            'type': 'replace_content', 'replace_content': {'new_str': text}})

    def rows(self, data_source: str, names: List[str]) -> List[Dict]:
        """Every row as {property name: value} plus '_id'. Properties must be named to be returned."""
        out, cursor = [], None
        query = [('filter_properties', n) for n in names]
        while True:
            body: Dict[str, Any] = {'page_size': 100}
            if cursor:
                body['start_cursor'] = cursor
            page = self.request('POST', f'data_sources/{data_source}/query', body, query, repeatable=True)
            for row in page.get('results', []):
                if row.get('in_trash'):
                    continue
                props = {k: from_property(v) for k, v in (row.get('properties') or {}).items()}
                out.append({'_id': row['id'], **props})
            cursor = page.get('next_cursor')
            if not page.get('has_more') or not cursor:
                return out

    def create_row(self, data_source: str, properties: Dict) -> str:
        return self.request('POST', 'pages', {'parent': {'data_source_id': data_source},
                                              'properties': properties})['id']

    def update_row(self, page_id: str, properties: Dict) -> None:
        self.request('PATCH', f'pages/{page_id}', {'properties': properties})

    def trash(self, page_id: str) -> None:
        self.request('PATCH', f'pages/{page_id}', {'in_trash': True})
