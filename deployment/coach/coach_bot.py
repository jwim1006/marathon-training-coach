#!/usr/bin/env python3
"""
Telegram <-> Claude Code bridge for the marathon coach. Replaces OpenClaw.

One process, standard library only:
  * long-polls the Telegram bot and answers messages from the athlete's chat
    by running `claude -p` in this repo, resuming one ongoing conversation;
  * runs the scheduled daily check, weekly review and monthly comparison in that
    same conversation, so replying to an alert continues the thread;
  * notices newly synced activities and sends a card with a short comment for each.

Messages from any other chat are ignored. Claude runs in dontAsk mode with a
fixed tool allowlist: it can run the coach scripts, read files and edit the
coach memory, nothing else.

Env vars:
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   required
    CLAUDE_CODE_OAUTH_TOKEN                from `claude setup-token` (subscription)
    COACH_MODEL                            default: sonnet
    COACH_TELEGRAM_POLL                    0 disables polling (schedules still run)
    COACH_ACTIVITY_POLL_MINUTES            how often to look for new activities, default 60; 0 disables
    NOTION_TOKEN, NOTION_PAGE_ID           the training plan's home (see scripts/plan_store.py)

Usage:
    python3 coach_bot.py                   run forever
    python3 coach_bot.py --run-job daily   run one job now and send it
    python3 coach_bot.py --run-job weekly --print   run one job, print instead of sending
"""

import argparse
import html
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(os.environ.get('COACH_REPO', Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(REPO / 'scripts'))
from send_telegram import split_message  # noqa: E402

CONFIG_DIR = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'marathon-training-coach'
MEMORY_DIR = CONFIG_DIR / 'coach-memory'
STATE_FILE = MEMORY_DIR / 'bot_state.json'

MODEL = os.environ.get('COACH_MODEL', 'sonnet')
POLL_TIMEOUT = 30          # seconds; also bounds how late a schedule check can be
CLAUDE_TIMEOUT = 15 * 60
CATCH_UP_WINDOW = timedelta(hours=3)   # run a missed job if we wake up within this window
ACTIVITY_POLL = timedelta(minutes=int(os.environ.get('COACH_ACTIVITY_POLL_MINUTES') or 60))
ACTIVITY_SETTLE = timedelta(minutes=15)   # warm-up, main set and cool-down often sync separately
ACTIVITY_TIMEOUT = 120
CARD_TIMEOUT = 300
MIN_RUN_KM = 2
RUN_TYPES = ('Run', 'VirtualRun', 'TrailRun')
TELEGRAM_LIMIT = 4000
SYNC_FAILURES_BEFORE_ALERT = 3
SKIP = 'SKIP'

def _abs_rule(path: Path) -> str:
    # Permission rules read "/x" as project-relative; absolute paths need a leading "//".
    return '/' + path.as_posix()


ALLOWED_TOOLS = [
    'Read', 'Glob', 'Grep',
    'Bash(python3 scripts/*)',
    'Bash(date*)',
    f'Edit({_abs_rule(MEMORY_DIR)}/**)',
    f'Write({_abs_rule(MEMORY_DIR)}/**)',
    f'Edit({_abs_rule(CONFIG_DIR / "athlete_context.md")})',
]

TELEGRAM_FORMAT = (
    "You are replying in Telegram. Plain text only, no markdown tables or headings. "
    "Keep it short unless the athlete asks for detail."
)

# Without this, Claude reaches for cat/ls/cd, gets denied, and concludes it has no shell.
TOOL_RULES = (
    "Tool rules for this session (enforced; anything else is denied):\n"
    "- Bash runs ONLY the coach scripts, as one plain command from the current directory: "
    "`python3 scripts/<name>.py [args]`. No cd, pipes, &&, ;, redirects, cat, ls, head or python3 -c.\n"
    "- Use the Read, Grep and Glob tools for files, e.g. "
    f"{CONFIG_DIR.as_posix()}/workout_notes.json or {MEMORY_DIR.as_posix()}/logs/.\n"
    "- The plan, races, checkpoints and reviews live in Notion, nowhere else. Read them with "
    "`python3 scripts/notion_plan.py show` and change them with notion_plan.py or marathon_config.py. "
    "Never copy race dates, targets or plan weeks into memory files. If a write fails, say it was not saved. "
    "Text you pass to a script goes on one line in double quotes, without \", $ or backticks inside it.\n"
    f"- Edit/Write only under {MEMORY_DIR.as_posix()}/ (and athlete_context.md); record data with the scripts.\n"
    "- Fresh Garmin data comes from the scripts (workout_analysis.py, coach_check.py, weekly_report.py, "
    "marathon_status.py). If a script fails, say what failed instead of claiming you have no access.\n"
    "Memory: only COACH.md, MEMORY.md and TOOLS.md are loaded into every conversation; daily logs are not. "
    f"So anything lasting about the athlete (preferences, injuries, how they like feedback, standing "
    f"decisions) goes into {MEMORY_DIR.as_posix()}/MEMORY.md under \"Coach's Personal Notes\" straight away, "
    "updating an existing line rather than adding a duplicate. Day-specific notes go in today's log."
)

# Sent after the Sunday weekly report, in the same conversation; its reply is logged, not sent.
CONSOLIDATE_PROMPT = (
    "[Scheduled: Weekly memory consolidation, not sent to the athlete]\n"
    f"Read the last 7 days of logs in {MEMORY_DIR.as_posix()}/logs/ and this conversation. Fold anything "
    f"lasting into {MEMORY_DIR.as_posix()}/MEMORY.md: update or replace existing lines rather than "
    "duplicating them, refresh Current Status, drop what is stale, keep it concise (under about 120 lines). "
    "Leave out race dates, targets, plan weeks and weekly totals: those live in Notion and the history. "
    "A fresh conversation starts after this, so MEMORY.md must carry what matters. "
    "Reply with one line saying what changed."
)

JOBS = {
    'daily': {'hour': 21, 'weekday': None},   # card from activity_message.py, see DAILY_PROMPT
    'weekly': {
        'hour': 21, 'weekday': 6,   # Sunday
        'prompt': (
            "[Scheduled: Weekly Training Report]\n"
            "Run `python3 scripts/weekly_report.py`, then `python3 scripts/history.py week`, "
            "`python3 scripts/history.py compare` and `python3 scripts/notion_plan.py show`. Write the Sunday "
            "review: the five numbers (km against target, counting hikes: `km` plus `hike_km`, longest run, easy-run HR, strength sessions out of "
            "2, any pain), how it compares with the same point in past blocks if a block is under way, and one "
            "focus for next week. The athlete's running coach sets the sessions, so suggest, don't prescribe. Take pain "
            "from the conversation and notes; if unknown, say so. Save the review with `python3 "
            "scripts/notion_plan.py review --pain \"...\" --text \"...\"`, and say so if saving failed."
        ),
    },
    'monthly': {
        'hour': 21, 'weekday': None, 'day': 1,
        'prompt': (
            "[Scheduled: Monthly Review]\n"
            "Run `python3 scripts/notion_plan.py publish-history`, `python3 scripts/history.py months --last 6`, "
            "`python3 scripts/history.py compare` and `python3 scripts/notion_plan.py show`. In max 8 short "
            "lines, review the month that just ended: the trend in volume, strength and fitness, how it "
            "compares with the plan and with past blocks, and whether the next checkpoint looks on track. Save "
            "it with `python3 scripts/notion_plan.py month-review --text \"...\"`, and say so if saving failed."
        ),
    },
}

COMMENT_RULES = (
    "The athlete gets the card as it is, with your reply underneath, so reply with the comment only: plain "
    "text, no greeting, no heading, and don't repeat the card's numbers unless you are drawing a conclusion "
    "from them. Use only figures from the card, the facts or a script. Distances in km. "
)

ACTIVITY_PROMPT = (
    "[Automatic: new activity synced from Garmin]\n"
    "Card:\n{card}\n\nFacts:\n{facts}\n\n"
    + COMMENT_RULES +
    "Write 2 to 4 sentences saying what the session means, not what happened: how it compares with the most "
    "relevant similar past session (give its date), what that says about fitness, recovery or the goal marathon "
    "pace when relevant, and advice only if there is something to do. Judge reps or stretches, not averages. "
    "If several things could explain a number, say so instead of picking one. A session just after a race or "
    "a big jump in volume should be read in that light. Strength and other sports: 1 or 2 sentences.\n"
    "- `athlete_scores` is the feel and effort given on the watch: never ask for a score. Say so if it felt "
    "harder than the numbers suggest.\n"
    "- If you already discussed this session, add only what is new, in one sentence.\n"
    "- Key session (intervals, tempo, long run or race) not yet in `python3 scripts/workout_notes.py list "
    "--last 5` as done: log it once with `workout_notes.py add`, passing feel_for_notes as --feel and putting "
    "effort in --notes. If this key session and the one before it both have feel 4 or lower, say the plan's "
    "stop-and-reassess rule applies."
)

DAILY_PROMPT = (
    "[Scheduled: Daily Training Check]\n"
    "Card:\n{card}\n\nFacts:\n{facts}\n\n"
    + COMMENT_RULES +
    "Reply with the one thing to do or know next, in at most 20 words: what to do about an alert, or what the "
    f"plan has coming up. If there is nothing useful to add, reply with exactly {SKIP}. If `checkpoints_due` is "
    "not empty, judge that checkpoint against the data instead, say pass or miss and what the plan says to do "
    "next in up to 3 short sentences, and record it with `notion_plan.py checkpoint`; if you can't judge it "
    "yet, ask for what is missing."
)

LOGIN_ALERT = (
    "I can't sync with Garmin, so I'm not seeing your new runs. The login has probably expired. "
    "On the server, run garmin_login.py once (see \"Garmin login\" in deployment/coach/README.md)."
)
SYNC_ALERT = "Garmin sync has been failing for a few hours, so I may be missing your latest runs. I'll keep trying."

CLAUDE_ERRORS = (
    "Sorry, I couldn't think that through just now (Claude error). Try again shortly.",
    "Sorry, that failed. I've started a fresh conversation; please resend.",
    "Sorry, that failed (Claude error). Try again shortly.",
)

logger = logging.getLogger('coach_bot')


# ----------------------------------------------------------------------------
# State
# ----------------------------------------------------------------------------

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding='utf-8'))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, indent=2), encoding='utf-8')
    tmp.replace(STATE_FILE)


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------

def telegram(method: str, payload: dict, timeout: int = 30) -> dict:
    token = os.environ['TELEGRAM_BOT_TOKEN']
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload).encode(),
        headers={'Content-Type': 'application/json'},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        result = json.load(resp)
    if not result.get('ok'):
        raise RuntimeError(f"Telegram {method} failed: {result.get('description', 'unknown')}")
    return result


def plain_text(text: str) -> str:
    """Drop markdown emphasis and headings; Telegram would show the symbols literally."""
    text = re.sub(r'\*\*(.+?)\*\*|__(.+?)__', lambda m: m[1] or m[2], text)
    return re.sub(r'(?m)^#{1,6}\s+', '', text)


def send_text(chat_id: str, text: str) -> None:
    for chunk in split_message(plain_text(text).strip() or '(no reply)'):
        telegram('sendMessage', {'chat_id': chat_id, 'text': chunk})


def card_text(card: str) -> str:
    """A card without its HTML tags."""
    return html.unescape(re.sub(r'</?(?:b|pre)>', '', card))


def send_card(chat_id: str, card: str, comment: str = '') -> None:
    """A laid-out card (Telegram HTML), with the coach's comment underneath."""
    comment = plain_text(comment).strip()
    if len(card) + len(html.escape(comment)) > TELEGRAM_LIMIT:
        send_card(chat_id, card)
        send_text(chat_id, comment)
        return
    text = card + (f'\n\n{html.escape(comment)}' if comment else '')
    try:
        telegram('sendMessage', {'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML'})
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        logger.warning("Telegram refused the card's layout; sending it as plain text")
        send_text(chat_id, card_text(card) + (f'\n\n{comment}' if comment else ''))


# ----------------------------------------------------------------------------
# Claude
# ----------------------------------------------------------------------------

def persona_prompt() -> str:
    """Persona and long-term memory, supplied as an appended system prompt."""
    parts = [TELEGRAM_FORMAT, TOOL_RULES]
    for name in ('COACH.md', 'MEMORY.md', 'TOOLS.md'):
        path = MEMORY_DIR / name
        if path.is_file():
            parts.append(path.read_text(encoding='utf-8'))
    parts.append(f"Today is {datetime.now(timezone.utc):%A %Y-%m-%d} (UTC).")
    return '\n\n'.join(parts)


def ask_claude(prompt: str, session_id: str | None) -> tuple[str, str | None]:
    """Run one Claude turn. Returns (reply text, session id to resume next time)."""
    cmd = ['claude', '-p', '--model', MODEL, '--output-format', 'json',
           '--permission-mode', 'dontAsk',
           '--append-system-prompt', persona_prompt()]
    if session_id:
        cmd += ['--resume', session_id]
    cmd += ['--allowedTools', *ALLOWED_TOOLS]
    env = {k: v for k, v in os.environ.items() if k != 'ANTHROPIC_API_KEY'}  # force subscription auth
    proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding='utf-8',
                          cwd=REPO, env=env, timeout=CLAUDE_TIMEOUT)
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError:
        logger.error("claude exited %s: %s", proc.returncode, proc.stderr.strip()[-500:])
        return CLAUDE_ERRORS[0], session_id
    if result.get('is_error'):
        logger.error("claude returned an error result: %s", str(result.get('result'))[:500])
        if session_id:
            # A stale or missing session is the usual cause: start a new one next time.
            return CLAUDE_ERRORS[1], None
        return CLAUDE_ERRORS[2], None
    return result.get('result', ''), result.get('session_id') or session_id


# ----------------------------------------------------------------------------
# Handlers
# ----------------------------------------------------------------------------

def handle_message(state: dict, chat_id: str, text: str) -> None:
    if text.strip().lower() in ('/new', '/reset'):
        state.pop('session_id', None)
        save_state(state)
        send_text(chat_id, "Fresh conversation started. Memory files are kept.")
        return
    if text.strip().lower() == '/start':
        text = "Hi! Quick check-in please: how is my training looking?"
    try:
        telegram('sendChatAction', {'chat_id': chat_id, 'action': 'typing'})
    except (urllib.error.URLError, RuntimeError):
        pass
    if text.strip().lower() in ('done', '/done'):    # "just finished": look now instead of at the next check
        if check_activities(state, chat_id, datetime.now(timezone.utc), force=True)[0]:
            return
        text += "\n[Automatic: Garmin has nothing new yet. If they mean a session just finished, ask them to sync the watch.]"
    reply, state['session_id'] = ask_claude(text, state.get('session_id'))
    save_state(state)
    send_text(chat_id, reply)


def activity_message(*args: str):
    """Run scripts/activity_message.py and return what it prints."""
    proc = subprocess.run([sys.executable, str(REPO / 'scripts' / 'activity_message.py'), *args], capture_output=True,
                          text=True, encoding='utf-8', cwd=REPO, timeout=CARD_TIMEOUT)
    if proc.returncode:
        raise RuntimeError(f"activity_message.py failed: {proc.stderr.strip()[-500:]}")
    return json.loads(proc.stdout)


def comment_on(state: dict, prompt: str, message: dict) -> str:
    """Claude's words for under a card, or '' when it has none: the numbers still go out."""
    try:
        reply, state['session_id'] = ask_claude(
            prompt.format(card=card_text(message['card']), facts=json.dumps(message['facts'], ensure_ascii=False)),
            state.get('session_id'))
    except subprocess.TimeoutExpired:
        logger.error("Claude took too long over a comment")
        return ''
    reply = reply.strip()
    return '' if reply in CLAUDE_ERRORS or reply.strip('.') == SKIP else reply


def daily_message(state: dict) -> tuple[str, str]:
    """The daily card and its closing line; ('', '') on a day with nothing to say."""
    message = activity_message('--daily')
    if not message:
        return '', ''
    comment = comment_on(state, DAILY_PROMPT, message)
    return message['card'], f'👉 {comment}' if comment else ''


def run_job(state: dict, name: str, chat_id: str | None) -> str:
    if name == 'daily':
        card, comment = daily_message(state)
        state.setdefault('last_run', {})[name] = datetime.now(timezone.utc).date().isoformat()
        save_state(state)
        if chat_id and card:
            send_card(chat_id, card, comment)
        return f'{card_text(card)}\n{comment}'.strip()
    reply, state['session_id'] = ask_claude(JOBS[name]['prompt'], state.get('session_id'))
    state.setdefault('last_run', {})[name] = datetime.now(timezone.utc).date().isoformat()
    save_state(state)
    if chat_id:
        send_text(chat_id, reply)
    if name == 'weekly':
        consolidate_and_reset(state)
    return reply


def consolidate_and_reset(state: dict) -> None:
    """Fold the week into MEMORY.md, then start a fresh conversation (keeps threads short)."""
    summary, _ = ask_claude(CONSOLIDATE_PROMPT, state.get('session_id'))
    logger.info("Weekly memory consolidation: %s", summary.strip()[:300])
    state.pop('session_id', None)
    save_state(state)


def due_jobs(state: dict, now: datetime) -> list:
    due = []
    for name, job in JOBS.items():
        if job['weekday'] is not None and now.weekday() != job['weekday']:
            continue
        if job.get('day') and now.day != job['day']:
            continue
        scheduled = now.replace(hour=job['hour'], minute=0, second=0, microsecond=0)
        already = state.get('last_run', {}).get(name) == now.date().isoformat()
        if not already and scheduled <= now < scheduled + CATCH_UP_WINDOW:
            due.append(name)
    return due


# ----------------------------------------------------------------------------
# New activities
# ----------------------------------------------------------------------------

def recent_activities() -> dict:
    """Sync and list recent activities: {'activities': [...]} or {'error': ...}."""
    try:
        proc = subprocess.run([sys.executable, str(REPO / 'scripts' / 'new_activities.py')], capture_output=True,
                              text=True, encoding='utf-8', cwd=REPO, timeout=ACTIVITY_TIMEOUT)
        return json.loads(proc.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as e:
        return {'error': 'sync', 'reason': type(e).__name__}


def check_activities(state: dict, chat_id: str, now: datetime, force: bool = False) -> tuple[int, datetime]:
    """Send a card for each new activity. Returns how many went out and when to look again."""
    result = recent_activities()
    if 'error' in result:
        if not force:
            note_sync_failure(state, chat_id, result, now)
        return 0, now + ACTIVITY_POLL
    state.pop('sync_failures', None)

    found = {a['id']: a for a in result['activities']}
    if 'seen_activities' not in state:      # first ever check: everything so far is old news
        state['seen_activities'] = sorted(found)
        save_state(state)
        return 0, now + ACTIVITY_POLL

    fresh = [i for i in found if i not in state['seen_activities']]
    runs = sorted((i for i in fresh if found[i]['type'] in RUN_TYPES), key=lambda i: found[i]['start'])
    ready, again = [i for i in fresh if i not in runs], now + ACTIVITY_POLL
    if not any(found[i]['km'] >= MIN_RUN_KM for i in runs):
        # A short warm-up stays unseen, so it is grouped with the run that follows.
        state.pop('pending_runs', None)
    elif force or state.get('pending_runs') == runs:
        ready += runs
        state.pop('pending_runs', None)
    else:                                   # wait for the rest of the session to sync
        state['pending_runs'] = runs
        again = now + ACTIVITY_SETTLE
    save_state(state)

    sent = 0
    for message in activity_message(*ready) if ready else []:
        comment = comment_on(state, ACTIVITY_PROMPT, message)
        # Saved before sending: a repeat after a crash is worse than one missed message.
        state['seen_activities'] = remember(state, message['ids'])
        save_state(state)
        send_card(chat_id, message['card'], f'💬 {comment}' if comment else '')
        sent += 1
    # Anything without a card (not in the history) must not be looked up again at every check.
    left = [i for i in ready if i not in state['seen_activities']]
    if left:
        logger.warning("No card for %s", ', '.join(left))
        state['seen_activities'] = remember(state, left)
        save_state(state)
    return sent, again


def remember(state: dict, ids: list) -> list:
    return (state['seen_activities'] + ids)[-200:]


def note_sync_failure(state: dict, chat_id: str, result: dict, now: datetime) -> None:
    """One message per outage per day, and only once it is clearly not a blip."""
    state['sync_failures'] = state.get('sync_failures', 0) + 1
    logger.warning("Activity sync failed (%s), %s in a row", result.get('reason') or result['error'],
                   state['sync_failures'])
    today = now.date().isoformat()
    if state['sync_failures'] >= SYNC_FAILURES_BEFORE_ALERT and state.get('sync_alerted') != today:
        state['sync_alerted'] = today
        save_state(state)
        send_text(chat_id, LOGIN_ALERT if result['error'] == 'login' else SYNC_ALERT)
        return
    save_state(state)


# ----------------------------------------------------------------------------
# Main loop
# ----------------------------------------------------------------------------

def serve(chat_id: str) -> None:
    poll = os.environ.get('COACH_TELEGRAM_POLL', '1') != '0'
    state = load_state()
    logger.info("Coach bot started (model=%s, polling=%s)", MODEL, poll)
    next_activity_check = datetime.now(timezone.utc)
    while True:
        for name in due_jobs(state, datetime.now(timezone.utc)):
            logger.info("Running scheduled job: %s", name)
            try:
                run_job(state, name, chat_id)
            except Exception:
                logger.exception("Scheduled job %s failed", name)
                state.setdefault('last_run', {})[name] = datetime.now(timezone.utc).date().isoformat()
                save_state(state)

        now = datetime.now(timezone.utc)
        if ACTIVITY_POLL and now >= next_activity_check:
            next_activity_check = now + ACTIVITY_POLL
            try:
                next_activity_check = check_activities(state, chat_id, now)[1]
            except Exception:
                logger.exception("New-activity check failed")

        if not poll:
            time.sleep(POLL_TIMEOUT)
            continue
        try:
            updates = telegram('getUpdates', {'offset': state.get('offset', 0), 'timeout': POLL_TIMEOUT,
                                              'allowed_updates': ['message']},
                               timeout=POLL_TIMEOUT + 10)['result']
        except (urllib.error.URLError, RuntimeError, TimeoutError) as e:
            # 409 means another bot instance (e.g. the old Zeabur OpenClaw) is polling this token.
            logger.warning("Telegram poll failed (%s); retrying", type(e).__name__)
            time.sleep(10)
            continue

        for update in updates:
            state['offset'] = update['update_id'] + 1
            save_state(state)
            message = update.get('message') or {}
            text = message.get('text')
            if str(message.get('chat', {}).get('id')) != chat_id or not text:
                continue   # ignore strangers, groups and non-text messages
            try:
                handle_message(state, chat_id, text)
            except Exception:
                logger.exception("Failed to handle message")
                try:
                    send_text(chat_id, "Something went wrong on my side. Please try again.")
                except Exception:
                    pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Telegram bridge for the Claude Code marathon coach")
    parser.add_argument('--run-job', choices=sorted(JOBS), help="run one scheduled job now and exit")
    parser.add_argument('--print', action='store_true', help="with --run-job: print instead of sending")
    parser.add_argument('--whoami', action='store_true',
                        help="list chats that recently messaged the bot (to find TELEGRAM_CHAT_ID)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if args.whoami:
        # Read-only peek: no offset is sent, so these messages are still delivered to the bot later.
        for update in telegram('getUpdates', {'allowed_updates': ['message']})['result']:
            chat = (update.get('message') or {}).get('chat', {})
            if chat:
                print(f"chat_id={chat.get('id')}  name={chat.get('first_name', '')} {chat.get('username', '')}")
        return 0
    chat_id = os.environ.get('TELEGRAM_CHAT_ID', '').strip()
    needs_telegram = not (args.run_job and args.print)
    if needs_telegram and not (chat_id and os.environ.get('TELEGRAM_BOT_TOKEN')):
        print("Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set", file=sys.stderr)
        return 2

    if args.run_job:
        if args.print:
            # Dry run: throwaway session, state untouched, so tonight's real job still runs
            print('\n'.join((card_text(p) for p in daily_message({}))) if args.run_job == 'daily'
                  else ask_claude(JOBS[args.run_job]['prompt'], None)[0])
        else:
            run_job(load_state(), args.run_job, chat_id)
        return 0
    serve(chat_id)
    return 0


if __name__ == '__main__':
    sys.exit(main())
