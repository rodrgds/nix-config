#!/usr/bin/python3
"""MCP server that lets agents read the 2ndbrain vault and make small edits.

Serves MCP over HTTP (stateless, JSON responses) on 127.0.0.1. The vault
folder is the vault-agent LiveSync daemon's copy: files written here sync to
every device. Agents reach it through Executor and the home-nas tunnel at
https://mind.rgo.pt/<token>/mcp (or /mcp with "Authorization: Bearer
<token>").

Writing rules, enforced here and not left to the agent:
- add_to_inbox only creates a new note in inbox/ or appends to one there.
- Elsewhere, notes change only by appending, by replacing one exact passage,
  or by creating a note that does not exist yet. Those tools are marked
  destructive so Executor asks the owner first.
- Nothing is deleted, renamed or rewritten whole; hidden folders (.obsidian)
  and non-Markdown files are never written.

Standard library only. See README.md.

  python3 -I server.py --vault /vault --token-file /run/token [--port 3007]
"""
import argparse
import datetime
import hmac
import json
import os
import re
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROTOCOL_VERSIONS = ('2025-06-18', '2025-03-26', '2024-11-05')
READABLE = ('.md', '.canvas', '.base')
MAX_READ = 512 * 1024
MAX_WRITE = 64 * 1024
MAX_BODY = 256 * 1024
INBOX = 'inbox'

INSTRUCTIONS = """\
This is Rodrigo's Obsidian vault (2ndbrain). It syncs to his devices.

Layout:
- quarters/YYYY-Q#.md: quarterly goals (Paper Planner Year view, 12-week year), \
one "- [ ] goal" per line. Use read_quarters and add_quarter_goal.
- daily/YYYY-MM-DD.md: daily notes (Paper Planner Week view), one entry per line \
("- [ ] task" or plain note). Tasks tagged #focus are that week's focus. Use \
read_daily_notes and add_daily_entry.
- daily/Recurring.md: recurring rules like "- [ ] Workout + creatine @ daily" \
that fill daily notes.
- inbox/: uncategorized captures only, and inbox/Ideas.md is a running list of \
ideas. Use add_to_inbox (no confirmation needed). Never put quarterly goals or \
dated/focus tasks in inbox/.
- notes/: kept notes. Tags: #person for a person, #trip for a trip. Links are [[Note name]].
- site/: published personal website (posts, pages).
- bases/: Obsidian Bases views (Notes.base, People.base, Trips.base).

Editing: do only what he asked, as small as possible. Use the specific tool for \
the destination (add_quarter_goal for quarterly goals, add_daily_entry for daily \
tasks/notes/#focus, add_to_inbox for uncategorized captures/ideas). Outside \
inbox/, every write asks him first: prefer targeted edits (add_quarter_goal, \
add_daily_entry, append_to_note, replace_in_note), keep his wording, never \
reorganise or reformat his notes, and say what you changed. Nothing can be \
deleted or rewritten whole."""


class ToolError(Exception):
    pass


class Vault:
    def __init__(self, root):
        self.root = os.path.realpath(root)
        self.lock = threading.Lock()

    # Paths -----------------------------------------------------------------

    def resolve(self, path, must_exist=True):
        """The real path of a vault-relative path, refusing anything outside it."""
        if not isinstance(path, str) or not path.strip():
            raise ToolError('path is required')
        rel = path.strip().replace('\\', '/').strip('/')
        parts = rel.split('/')
        if any(p in ('', '.', '..') or p.startswith('.') for p in parts):
            raise ToolError('invalid path: %s' % path)
        full = os.path.join(self.root, *parts)
        real = os.path.realpath(full)
        if real != full or not real.startswith(self.root + os.sep):
            raise ToolError('invalid path: %s' % path)
        if must_exist and not os.path.isfile(real):
            raise ToolError('no such note: %s' % rel)
        return real

    def rel(self, full):
        return os.path.relpath(full, self.root).replace(os.sep, '/')

    def files(self, folder=''):
        start = self.resolve_dir(folder)
        for dirpath, dirnames, filenames in os.walk(start):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith('.')
                                 and not os.path.islink(os.path.join(dirpath, d)))
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                if name.startswith('.') or os.path.islink(full) or not name.endswith(READABLE):
                    continue
                yield full

    def resolve_dir(self, folder):
        if not folder or folder.strip('/ ') == '':
            return self.root
        full = self.resolve(folder, must_exist=False)
        if not os.path.isdir(full):
            raise ToolError('no such folder: %s' % folder)
        return full

    # Reading ---------------------------------------------------------------

    def read(self, path):
        full = self.resolve(path)
        if not full.endswith(READABLE):
            raise ToolError('only notes (.md), canvases and bases can be read')
        if os.path.getsize(full) > MAX_READ:
            raise ToolError('note is larger than %d bytes' % MAX_READ)
        with open(full, encoding='utf-8', errors='replace') as f:
            return f.read()

    def list(self, folder='', sort='name', limit=200):
        entries = [(self.rel(f), os.path.getmtime(f), os.path.getsize(f)) for f in self.files(folder)]
        if sort == 'modified':
            entries.sort(key=lambda e: e[1], reverse=True)
        limit = clamp(limit, 1, 2000)
        return {
            'total': len(entries),
            'notes': [{'path': p, 'modified': iso(m), 'bytes': s} for p, m, s in entries[:limit]],
        }

    def search(self, query, folder='', limit=20):
        terms = [t for t in re.split(r'\s+', (query or '').lower()) if t]
        if not terms:
            raise ToolError('query is required')
        hits = []
        for full in self.files(folder):
            if os.path.getsize(full) > MAX_READ:
                continue
            rel = self.rel(full)
            with open(full, encoding='utf-8', errors='replace') as f:
                text = f.read()
            low = text.lower()
            name = rel.lower()
            if not all(t in low or t in name for t in terms):
                continue
            score = sum(low.count(t) for t in terms) + sum(10 for t in terms if t in name)
            lines = []
            for n, line in enumerate(text.splitlines(), 1):
                if any(t in line.lower() for t in terms):
                    lines.append('%d: %s' % (n, line.strip()[:240]))
                    if len(lines) == 5:
                        break
            hits.append((score, os.path.getmtime(full), rel, lines))
        hits.sort(key=lambda h: (-h[0], -h[1]))
        limit = clamp(limit, 1, 100)
        return {
            'total': len(hits),
            'results': [{'path': r, 'modified': iso(m), 'lines': l} for _, m, r, l in hits[:limit]],
        }

    def daily(self, start, end=None):
        first = parse_date(start)
        last = parse_date(end) if end else first
        if last < first:
            first, last = last, first
        if (last - first).days > 62:
            raise ToolError('at most 62 days at once')
        out = []
        day = first
        while day <= last:
            path = 'daily/%s.md' % day.isoformat()
            try:
                out.append({'date': day.isoformat(), 'path': path, 'text': self.read(path)})
            except ToolError:
                pass
            day += datetime.timedelta(days=1)
        today = datetime.date.today()
        return {'today': today.isoformat(), 'current_quarter': quarter_label(today), 'notes': out}

    def quarters(self, year=None, quarter=None):
        today = datetime.date.today()
        yr = parse_year(year if year is not None else today.year)
        qs = [parse_quarter(quarter)] if quarter is not None else [1, 2, 3, 4]
        out = []
        for q in qs:
            path = 'quarters/%d-Q%d.md' % (yr, q)
            try:
                text = self.read(path)
                exists = True
            except ToolError:
                text = ''
                exists = False
            goals, done, total = parse_goals(text)
            out.append({
                'quarter': q,
                'path': path,
                'exists': exists,
                'done': done,
                'total': total,
                'goals': goals,
                'text': text,
            })
        return {'today': today.isoformat(), 'current_quarter': quarter_label(today), 'year': yr, 'quarters': out}

    # Writing ---------------------------------------------------------------

    def add_quarter_goal(self, year, quarter, goal):
        yr = parse_year(year)
        q = parse_quarter(quarter)
        clean = single_line(goal, 'goal')
        clean = re.sub(r'^\s*[-*+]\s+(?:\[[^\]]\]\s*)?', '', clean).strip()
        if not clean:
            raise ToolError('goal is required')
        line = '- [ ] %s' % clean
        path = 'quarters/%d-Q%d.md' % (yr, q)
        with self.lock:
            full = self.writable(path, must_exist=False)
            if os.path.isfile(full):
                existing = self.read(path)
                if has_entry(existing, line):
                    return {'path': path, 'goal': line, 'already_present': True}
                self.write(full, appended(existing, line))
                return {'path': path, 'goal': line, 'appended': True}
            self.write(full, line + '\n')
        return {'path': path, 'goal': line, 'created': True}

    def add_daily_entry(self, date, text, task=True, focus=False):
        day = parse_date(date)
        clean = single_line(text, 'text')
        is_focus = bool(focus)
        is_task = True if is_focus else (True if task is None else bool(task))
        if is_task and not re.match(r'^[-*+]\s+', clean):
            clean = '- [ ] %s' % clean
        elif is_focus and not re.match(r'^[-*+]\s+\[[^\]]\]\s*', clean):
            clean = '- [ ] %s' % re.sub(r'^[-*+]\s+', '', clean)
        if is_focus and not FOCUS_RE.search(clean):
            clean = '%s #focus' % clean
        path = 'daily/%s.md' % day.isoformat()
        with self.lock:
            full = self.writable(path, must_exist=False)
            if os.path.isfile(full):
                existing = self.read(path)
                if has_entry(existing, clean):
                    return {'path': path, 'entry': clean, 'already_present': True}
                self.write(full, appended(existing, clean))
                return {'path': path, 'entry': clean, 'appended': True}
            self.write(full, clean + '\n')
        return {'path': path, 'entry': clean, 'created': True}

    def writable(self, path, must_exist):
        if not isinstance(path, str) or not path.strip().endswith('.md'):
            raise ToolError('only Markdown notes (.md) can be written')
        return self.resolve(path, must_exist=must_exist)

    def write(self, full, text):
        os.makedirs(os.path.dirname(full), exist_ok=True)
        # A hidden temporary file, which the sync daemon ignores, then one rename.
        fd, tmp = tempfile.mkstemp(prefix='.agent-', dir=os.path.dirname(full))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
                f.write(text)
            os.replace(tmp, full)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def add_to_inbox(self, text, note=None):
        text = checked_text(text)
        with self.lock:
            if note:
                name = note.strip().removesuffix('.md')
                if '/' in name or '\\' in name:
                    raise ToolError('note is a name inside inbox/, not a path')
                path = '%s/%s.md' % (INBOX, safe_name(name))
                full = self.resolve(path, must_exist=False)
                if os.path.isfile(full):
                    self.write(full, appended(self.read(path), text))
                    return {'path': path, 'appended': True}
            else:
                stamp = datetime.datetime.now().strftime('%Y-%m-%d %H%M')
                first = re.sub(r'[#\[\]*_`>]', '', text.strip().splitlines()[0]).strip()
                path = '%s/%s.md' % (INBOX, safe_name(first[:60]) or stamp)
                full = self.resolve(path, must_exist=False)
                if os.path.exists(full):
                    path = '%s/%s %s.md' % (INBOX, safe_name(first[:60]) or 'Capture', stamp)
                    full = self.resolve(path, must_exist=False)
            if os.path.exists(full):
                raise ToolError('%s already exists' % path)
            self.write(full, text.rstrip('\n') + '\n')
            return {'path': path, 'created': True}

    def append(self, path, text):
        text = checked_text(text)
        with self.lock:
            full = self.writable(path, must_exist=True)
            self.write(full, appended(self.read(path), text))
        return {'path': self.rel(full), 'appended': True}

    def replace(self, path, old, new):
        if not isinstance(old, str) or not old:
            raise ToolError('old_text is required')
        if not isinstance(new, str):
            raise ToolError('new_text is required (it may be empty)')
        checked_text(new or ' ')
        with self.lock:
            full = self.writable(path, must_exist=True)
            text = self.read(path)
            count = text.count(old)
            if count != 1:
                raise ToolError('old_text must appear exactly once in the note; it appears %d times' % count)
            # Small edits only: never most of a note at once.
            if len(text) > 400 and len(old) > len(text) / 2:
                raise ToolError('that replaces most of the note; make a smaller, targeted change')
            self.write(full, text.replace(old, new, 1))
        return {'path': self.rel(full), 'replaced': True}

    def create(self, path, text):
        text = checked_text(text)
        with self.lock:
            full = self.writable(path, must_exist=False)
            if os.path.exists(full):
                raise ToolError('%s already exists; use append_to_note or replace_in_note' % path)
            self.write(full, text.rstrip('\n') + '\n')
        return {'path': self.rel(full), 'created': True}


def clamp(value, low, high):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return high if high < 200 else 200


def iso(mtime):
    return datetime.datetime.fromtimestamp(mtime).isoformat(timespec='seconds')


def parse_date(value):
    try:
        return datetime.date.fromisoformat(str(value))
    except ValueError:
        raise ToolError('dates are YYYY-MM-DD: %s' % value)


def parse_year(value):
    try:
        year = int(value)
    except (TypeError, ValueError):
        raise ToolError('year must be a 4-digit year, e.g. 2027')
    if year < 2000 or year > 2100:
        raise ToolError('year must be between 2000 and 2100')
    return year


def parse_quarter(value):
    if isinstance(value, str):
        m = re.fullmatch(r'\s*[qQ]?\s*([1-4])\s*', value)
        if m:
            return int(m.group(1))
    try:
        q = int(value)
    except (TypeError, ValueError):
        raise ToolError('quarter must be 1, 2, 3 or 4')
    if q not in (1, 2, 3, 4):
        raise ToolError('quarter must be 1, 2, 3 or 4')
    return q


def quarter_label(day):
    return '%d-Q%d' % (day.year, (day.month - 1) // 3 + 1)


FOCUS_RE = re.compile(r'(^|\s)#focus(?=$|[\s.,;:!?)])', re.IGNORECASE)
TASK_RE = re.compile(r'^\s*[-*+]\s+\[([^\]]?)\]\s*(.*)$')


def single_line(text, label):
    if not isinstance(text, str):
        raise ToolError('%s is required' % label)
    clean = re.sub(r'\s+', ' ', text).strip()
    if not clean:
        raise ToolError('%s is required' % label)
    if len(clean.encode('utf-8')) > MAX_WRITE:
        raise ToolError('%s is larger than %d bytes' % (label, MAX_WRITE))
    return clean


def entry_key(raw):
    line = raw.strip()
    m = TASK_RE.match(line)
    if m:
        return ('- [ ] ' + m.group(2).strip()).lower()
    return line.lower()


def body_lines(text):
    lines = text.splitlines()
    start = 0
    if lines and lines[0].strip() == '---':
        for i in range(1, len(lines)):
            if lines[i].strip() in ('---', '...'):
                start = i + 1
                break
    return [line.rstrip('\r') for line in lines[start:] if line.strip()]


def parse_goals(text):
    goals = []
    done = 0
    total = 0
    for line in body_lines(text):
        m = TASK_RE.match(line)
        if m:
            checked = m.group(1) != ' '
            total += 1
            if checked:
                done += 1
            goals.append({'text': m.group(2).strip(), 'done': checked, 'raw': line})
        else:
            goals.append({'text': line.strip(), 'done': False, 'raw': line})
    return goals, done, total


def has_entry(existing, line):
    target = entry_key(line)
    return any(entry_key(other) == target for other in body_lines(existing))


def safe_name(name):
    name = re.sub(r'[\\/:*?"<>|#^\[\]\x00-\x1f]', ' ', name)
    return re.sub(r'\s+', ' ', name).strip(' .')


def checked_text(text):
    if not isinstance(text, str) or not text.strip():
        raise ToolError('text is required')
    if len(text.encode('utf-8')) > MAX_WRITE:
        raise ToolError('text is larger than %d bytes' % MAX_WRITE)
    return text


def appended(existing, text):
    if existing and not existing.endswith('\n'):
        existing += '\n'
    return existing + text.rstrip('\n') + '\n'


def schema(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required),
            'additionalProperties': False}


STR = {'type': 'string'}
INT = {'type': 'integer'}
BOOL = {'type': 'boolean'}
READ_ONLY = {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False}
ASKS = {'readOnlyHint': False, 'destructiveHint': True, 'idempotentHint': False, 'openWorldHint': False}

TOOLS = [
    {
        'name': 'search_notes',
        'description': 'Find notes containing all the words of a query (case-insensitive), in their text or path. '
                       'Returns paths and matching lines, best first.',
        'inputSchema': schema({'query': STR, 'folder': {**STR, 'description': 'Limit to a folder, e.g. "quarters", "daily", "notes", "inbox"'},
                               'limit': {**INT, 'description': 'Default 20, at most 100'}}, ['query']),
        'annotations': {'title': 'Search notes', **READ_ONLY},
        'run': lambda v, a: v.search(a.get('query'), a.get('folder', ''), a.get('limit', 20)),
    },
    {
        'name': 'read_note',
        'description': 'Read a note (.md), canvas or base by its vault path, e.g. "quarters/2027-Q2.md", "daily/Recurring.md", or "inbox/Ideas.md".',
        'inputSchema': schema({'path': STR}, ['path']),
        'annotations': {'title': 'Read a note', **READ_ONLY},
        'run': lambda v, a: {'path': a.get('path'), 'text': v.read(a.get('path'))},
    },
    {
        'name': 'list_notes',
        'description': 'List notes in a folder (and its subfolders), e.g. "quarters", "daily", "inbox", "notes", "site", "bases", '
                       'by name or most recently modified first.',
        'inputSchema': schema({'folder': STR, 'sort': {'type': 'string', 'enum': ['name', 'modified']},
                               'limit': {**INT, 'description': 'Default 200'}}),
        'annotations': {'title': 'List notes', **READ_ONLY},
        'run': lambda v, a: v.list(a.get('folder', ''), a.get('sort', 'name'), a.get('limit', 200)),
    },
    {
        'name': 'read_quarters',
        'description': 'Read Rodrigo\'s quarterly goals (quarters/YYYY-Q#.md) for a year or a single quarter, '
                       'with done/total progress counts and today\'s date. Use this whenever asked about goals or quarters.',
        'inputSchema': schema({'year': {**INT, 'description': '4-digit year, e.g. 2027 (defaults to current year)'},
                               'quarter': {**INT, 'description': 'Optional quarter 1 to 4 (omit to read all four quarters)'}}),
        'annotations': {'title': 'Read quarterly goals', **READ_ONLY},
        'run': lambda v, a: v.quarters(a.get('year'), a.get('quarter')),
    },
    {
        'name': 'read_daily_notes',
        'description': 'Read daily notes (daily/YYYY-MM-DD.md) from start to end (YYYY-MM-DD, at most 62 days), '
                       'including daily tasks and #focus weekly focus tasks. Days without a note are skipped.',
        'inputSchema': schema({'start': STR, 'end': STR}, ['start']),
        'annotations': {'title': 'Read daily notes', **READ_ONLY},
        'run': lambda v, a: v.daily(a.get('start'), a.get('end')),
    },
    {
        'name': 'add_quarter_goal',
        'description': 'Add a goal ("- [ ] ...") to a quarter note (quarters/YYYY-Q#.md), creating the quarter note if needed '
                       'and skipping duplicates. ALWAYS use this for quarterly goals instead of add_to_inbox. Asks the owner first.',
        'inputSchema': schema({'year': {**INT, 'description': '4-digit year, e.g. 2027'},
                               'quarter': {**INT, 'description': 'Quarter number 1 to 4'},
                               'goal': {**STR, 'description': 'One-line goal text (without "- [ ] ")'}},
                              ['year', 'quarter', 'goal']),
        'annotations': {'title': 'Add a quarterly goal', **ASKS},
        'run': lambda v, a: v.add_quarter_goal(a.get('year'), a.get('quarter'), a.get('goal')),
    },
    {
        'name': 'add_daily_entry',
        'description': 'Add a task, weekly #focus task, or note line to a daily note (daily/YYYY-MM-DD.md), '
                       'creating the daily note if needed and skipping duplicates. ALWAYS use this for dated tasks, reminders, '
                       'or weekly focus instead of add_to_inbox. Asks the owner first.',
        'inputSchema': schema({'date': {**STR, 'description': 'YYYY-MM-DD'},
                               'text': {**STR, 'description': 'One-line task or note text'},
                               'task': {**BOOL, 'description': 'Format as a "- [ ] " task (default true)'},
                               'focus': {**BOOL, 'description': 'Tag as #focus for that week\'s focus (default false)'}},
                              ['date', 'text']),
        'annotations': {'title': 'Add a daily entry', **ASKS},
        'run': lambda v, a: v.add_daily_entry(a.get('date'), a.get('text'), a.get('task', True), a.get('focus', False)),
    },
    {
        'name': 'add_to_inbox',
        'description': 'Capture an uncategorized thought or idea in inbox/: a new note named after its first line, or, with note, '
                       'appended to that inbox note (e.g. note "Ideas" for inbox/Ideas.md). No confirmation needed. '
                       'Do NOT use for quarterly goals (use add_quarter_goal), daily tasks or weekly #focus (use add_daily_entry), '
                       'or edits to existing notes.',
        'inputSchema': schema({'text': {**STR, 'description': 'Markdown to add'},
                               'note': {**STR, 'description': 'Name of an inbox note to append to, e.g. "Ideas"'}}, ['text']),
        'annotations': {'title': 'Add to inbox', 'readOnlyHint': False, 'destructiveHint': False,
                        'idempotentHint': False, 'openWorldHint': False},
        'run': lambda v, a: v.add_to_inbox(a.get('text'), a.get('note')),
    },
    {
        'name': 'append_to_note',
        'description': 'Add text to the end of an existing note outside inbox/. '
                       'For quarterly goals use add_quarter_goal; for daily tasks/entries use add_daily_entry. Asks the owner first.',
        'inputSchema': schema({'path': STR, 'text': STR}, ['path', 'text']),
        'annotations': {'title': 'Append to a note', **ASKS},
        'run': lambda v, a: v.append(a.get('path'), a.get('text')),
    },
    {
        'name': 'replace_in_note',
        'description': 'Replace one exact passage of a note (old_text must appear exactly once; keep it short). '
                       'Use for small targeted edits such as ticking off a task or goal ("- [ ] X" to "- [x] X"), '
                       'changing goal wording, or editing daily/Recurring.md. Asks the owner first.',
        'inputSchema': schema({'path': STR, 'old_text': STR, 'new_text': STR}, ['path', 'old_text', 'new_text']),
        'annotations': {'title': 'Edit a note', **ASKS},
        'run': lambda v, a: v.replace(a.get('path'), a.get('old_text'), a.get('new_text')),
    },
    {
        'name': 'create_note',
        'description': 'Create a new kept note outside inbox/, e.g. "notes/Ana.md" with tag #person. '
                       'Fails if it exists. For quarterly goals use add_quarter_goal; for daily notes use add_daily_entry. Asks the owner first.',
        'inputSchema': schema({'path': STR, 'text': STR}, ['path', 'text']),
        'annotations': {'title': 'Create a note', **ASKS},
        'run': lambda v, a: v.create(a.get('path'), a.get('text')),
    },
]
BY_NAME = {t['name']: t for t in TOOLS}


def handle(vault, message):
    """One JSON-RPC message in, its response (or None for a notification) out."""
    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
        return error(None, -32600, 'invalid request')
    mid = message.get('id')
    method = message.get('method')
    params = message.get('params') or {}
    if mid is None:
        return None
    if method == 'initialize':
        asked = params.get('protocolVersion')
        return result(mid, {
            'protocolVersion': asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': {'name': 'mind', 'title': "Rodrigo's vault", 'version': '1.1.0'},
            'instructions': INSTRUCTIONS,
        })
    if method == 'ping':
        return result(mid, {})
    if method == 'tools/list':
        return result(mid, {'tools': [{k: v for k, v in t.items() if k != 'run'} for t in TOOLS]})
    if method == 'tools/call':
        tool = BY_NAME.get(params.get('name'))
        if not tool:
            return error(mid, -32602, 'unknown tool: %s' % params.get('name'))
        args = params.get('arguments') or {}
        if not isinstance(args, dict):
            return error(mid, -32602, 'arguments must be an object')
        try:
            out = tool['run'](vault, args)
        except ToolError as e:
            return result(mid, {'content': [{'type': 'text', 'text': str(e)}], 'isError': True})
        return result(mid, {'content': [{'type': 'text', 'text': json.dumps(out, ensure_ascii=False)}],
                            'structuredContent': out})
    return error(mid, -32601, 'method not found: %s' % method)


def result(mid, value):
    return {'jsonrpc': '2.0', 'id': mid, 'result': value}


def error(mid, code, message):
    return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': code, 'message': message}}


def make_handler(vault, token):
    expected = token.encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = 'mind'
        sys_version = ''

        def authorized(self):
            path = self.path.split('?', 1)[0]
            given = b''
            m = re.fullmatch(r'/([A-Za-z0-9_-]{32,})/mcp/?', path)
            if m:
                given = m.group(1).encode()
            elif re.fullmatch(r'/mcp/?', path):
                auth = self.headers.get('Authorization', '')
                if auth.startswith('Bearer '):
                    given = auth[7:].strip().encode()
            else:
                return None
            return hmac.compare_digest(given, expected)

        def reply(self, status, body=None):
            data = json.dumps(body).encode() if body is not None else b''
            self.send_response(status)
            if body is not None:
                self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            ok = self.authorized()
            if ok is None:
                return self.reply(404, {'error': 'not found'})
            if not ok:
                return self.reply(401, {'error': 'unauthorized'})
            length = int(self.headers.get('Content-Length') or 0)
            if length <= 0 or length > MAX_BODY:
                return self.reply(413 if length > MAX_BODY else 400, error(None, -32700, 'bad body'))
            try:
                message = json.loads(self.rfile.read(length))
            except ValueError:
                return self.reply(400, error(None, -32700, 'parse error'))
            if isinstance(message, list):
                out = [r for r in (handle(vault, m) for m in message) if r is not None]
                return self.reply(200, out) if out else self.reply(202)
            out = handle(vault, message)
            return self.reply(200, out) if out is not None else self.reply(202)

        def do_GET(self):
            ok = self.authorized()
            if ok is None:
                return self.reply(404, {'error': 'not found'})
            # No server-initiated stream: this server only answers requests.
            return self.reply(405 if ok else 401)

        do_DELETE = do_GET

        def log_message(self, fmt, *args):
            # Never log the path: it carries the token.
            sys.stderr.write('%s %s\n' % (self.command, args[1] if len(args) > 1 else ''))

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--vault', required=True)
    parser.add_argument('--token-file', required=True)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=3007)
    args = parser.parse_args()
    with open(args.token_file) as f:
        token = f.read().strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,}', token):
        sys.exit('token must be at least 32 URL-safe characters')
    vault = Vault(args.vault)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(vault, token))
    print('mind: serving %s on %s:%d' % (vault.root, args.host, args.port), file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
