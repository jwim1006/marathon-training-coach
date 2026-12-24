#!/usr/bin/env python3
"""
Sync recent activities and list them as JSON, for the bot's post-run check-in.

Unlike the report scripts, this reports a failed sync as an error instead of quietly serving
the cache, so the bot can tell "no run today" from "the Garmin login has expired".
"""

import json
import os
import sys

from utils import CONFIG_DIR, setup_logging

logger = setup_logging('new_activities', os.path.join(CONFIG_DIR, 'new_activities.log'))
DAYS = 3


def main() -> int:
    import providers
    provider = providers.get_provider(logger)
    if not provider:
        print(json.dumps({'error': 'login'}))
        return 1
    try:
        recent = provider.refresh_activities(days=DAYS)
    except Exception as e:
        logger.error("Sync failed: %s", type(e).__name__)
        print(json.dumps({'error': 'sync', 'reason': type(e).__name__}))
        return 1
    print(json.dumps({'provider': provider.name, 'activities': [
        {'id': str(a['id']), 'type': a.get('type'), 'name': a.get('name') or '',
         'start': a.get('start_date_local') or a.get('start_date'),
         'km': round(float(a.get('distance') or 0) / 1000, 1)} for a in recent if a.get('id')]},
        ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
