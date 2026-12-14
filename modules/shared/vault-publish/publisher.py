#!/usr/bin/python3
"""Export the publishable part of the NAS vault mirror and push it to rgo-vps.

Runs on rgo-nas (DSM Python 3.8, standard library only) from cron. Each run:

1. waits until nothing under site/ changed for SETTLE_SECONDS, since the
   LiveSync daemon may be writing it;
2. builds an allowlisted export: Markdown notes under site/ as published, with
   Obsidian and HTML comments removed, the files
   directly in site/assets/ that the media index (site/assets/media.json, see
   docs/vault-content.md in the website repository) lists, and that index
   limited to those files. Listing a file in the index is what makes it
   public, as the website spec defines. A note is published through its
   snapshot: publishing in Obsidian writes `<name>.published.json` beside the
   note, {"version": 1, "publishedAt": "<ISO 8601>", "text": "<the note as
   published>"}, and the export holds that text at the note's path, whatever
   the note says now and whether or not its frontmatter has `publish: true`.
   Snapshots whose note is gone are ignored (deleting a note unpublishes it),
   and snapshot files are never exported. Legacy, during migration: a note
   without a snapshot is exported from its own text when its frontmatter says
   `publish: true`, and is a draft otherwise. JSON Canvas files (`.canvas`)
   under site/ (not site/assets/) are exported at their own path, with comments
   removed from text nodes, once they are valid JSON Canvas of at most
   MAX_CANVAS_BYTES: there is no snapshot, placing a canvas under site/ publishes it;
3. compares its manifest with the last successful push and stops when nothing
   changed;
4. pushes the tree, then the manifest, with rsync over a dedicated SSH key.
   The VPS accepts a snapshot only when the tree matches that manifest.

Everything else in the vault stays on the NAS. Unsafe paths and unlisted
assets are skipped and logged, never exported. A snapshot or canvas that cannot be read
or is malformed, a note without a snapshot that cannot be read or whose
frontmatter cannot be parsed with certainty, fails the whole run, as does losing a media index the last push had: publishing a partial
export would unpublish content. The next cron run retries.
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time

VAULT = '/volume1/docker/vault-mirror/vault'
STATE = '/volume1/docker/vault-mirror/publisher'
# The public address: SSH from rgo-nas to rgo-vps (Hermes's, as of December
# 2026) arrives from the home WAN, not the tailnet. known_hosts pins the key.
DESTINATION = 'site-content@46.224.132.97'

SITE = 'site'
ASSETS = 'site/assets'
# The media index: {"version": 1, "files": [{"id": ..., "file": "<name>", ...}]}.
SIDECAR = 'site/assets/media.json'
# Written beside a note when it is published: site/<dir>/<name>.published.json.
SNAPSHOT_SUFFIX = '.published.json'

# Keep these in step with the VPS receiver (tests assert they match).
ASSET_EXTENSIONS = frozenset({
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.avif', '.svg',
    '.pdf', '.mp3', '.m4a', '.ogg', '.mp4', '.webm', '.woff', '.woff2',
})
MAX_NOTE_BYTES = 1024 * 1024
MAX_CANVAS_BYTES = 1024 * 1024
MAX_ASSET_BYTES = 50 * 1024 * 1024
MAX_SIDECAR_BYTES = 1024 * 1024
MAX_FILES = 5000
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_COMPONENT = 255
MAX_PATH = 1024
# Seconds site/ must be unchanged before a run exports it.
SETTLE_SECONDS = 30
# The manifest of the last successful push.
PUSHED = 'pushed-manifest.json'

TRUE_VALUES = {'true', 'True', 'TRUE'}


def log(message):
    print('vault-publish: ' + message, file=sys.stderr)


def safe_component(name):
    return (0 < len(name.encode('utf-8', 'surrogateescape')) <= MAX_COMPONENT
            and name not in ('.', '..') and not name.startswith('.')
            and '/' not in name and '\\' not in name
            and not any(ord(c) < 32 or ord(c) == 127 for c in name))


def safe_path(path):
    """A relative export path: plain components, nothing hidden or escaping."""
    try:
        path.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return (len(path.encode('utf-8')) <= MAX_PATH and not path.startswith('/')
            and all(safe_component(part) for part in path.split('/')))


def walk(vault, top):
    """Regular files under vault/top as relative paths, never following links.

    Symlinks, special files and unsafe names are skipped and logged, so a link
    planted in the vault cannot pull another file into the export.
    """
    found = []
    if os.path.islink(os.path.join(vault, top)):
        log('skip symlink %s' % top)
        return found
    stack = [top]
    while stack:
        relative = stack.pop()
        try:
            entries = list(os.scandir(os.path.join(vault, relative)))
        except FileNotFoundError:
            continue
        for entry in entries:
            path = relative + '/' + entry.name
            if entry.name.startswith('.'):
                continue
            if not safe_path(path):
                log('skip unsafe path %r' % path)
                continue
            if entry.is_symlink():
                log('skip symlink %s' % path)
            elif entry.is_dir(follow_symlinks=False):
                stack.append(path)
            elif entry.is_file(follow_symlinks=False):
                found.append(path)
            else:
                log('skip special file %s' % path)
    return sorted(found)


def read_regular(vault, path, limit):
    """Read a regular file without following a symlink at any component."""
    fd = os.open(vault, os.O_RDONLY | os.O_DIRECTORY)
    try:
        parts = path.split('/')
        for part in parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    finally:
        os.close(fd)
    with os.fdopen(file_fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('not a regular file')
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError('larger than %d bytes' % limit)
    return data


# Characters that cannot start a YAML plain scalar, or that start a node this
# parser does not follow (anchors, aliases, tags, directives, reserved).
PLAIN_START_FORBIDDEN = set('[]{},&*!%@`#|>"\'')
BLOCK_SCALAR = re.compile(r'^[|>][1-9+-]{0,2}(?:[ \t]+#.*)?$')
KEY = re.compile(r'^([A-Za-z0-9_][A-Za-z0-9_-]*(?: [A-Za-z0-9_-]+)*):(?:[ ]+(.*))?$')


def _quoted_end(value):
    """Index of the quote closing the scalar that value starts with, or -1."""
    quote = value[0]
    index = 1
    while index < len(value):
        char = value[index]
        if quote == '"' and char == '\\':
            index += 2
            continue
        if char == quote:
            if quote == "'" and value[index + 1:index + 2] == "'":
                index += 2
                continue
            return index
        index += 1
    return -1


def _only_comment(rest):
    """True for '' or whitespace followed by a YAML comment."""
    return not rest.strip() or re.match(r'^[ \t]+#', rest) is not None


def _plain(value):
    """The plain scalar's text without a trailing comment, or None if risky."""
    if value[0] in PLAIN_START_FORBIDDEN or value[:2] in ('- ', '? ', ': ') or value in '-?:':
        return None
    text = re.split(r'[ \t]#', value, maxsplit=1)[0].rstrip()
    # A YAML parser reads `a: b` inside a value as a nested mapping (an error)
    # and a tab-indented continuation differently; refuse rather than guess.
    if ': ' in text or ':\t' in text or text.endswith(':') or '\t' in text:
        return None
    return text


def _flow_sequence(value):
    """True for a one-line flow sequence of simple scalars, like [a, "b c"]."""
    index = 1
    expect_item = True
    while index < len(value):
        char = value[index]
        if char == ' ':
            index += 1
        elif char == ']' and (not expect_item or index == 1):
            return _only_comment(value[index + 1:])
        elif char == ',' and not expect_item:
            expect_item = True
            index += 1
        elif expect_item and char in '"\'':
            end = _quoted_end(value[index:])
            if end < 0:
                return False
            index += end + 1
            expect_item = False
        elif expect_item:
            item = re.match(r'[^\[\]{},:#"\'&*!%@`|>?\t-][^\[\]{},:#\t]*', value[index:])
            if not item:
                return False
            index += item.end()
            expect_item = False
        else:
            return False
    return False  # Unclosed, or a trailing comma (accepted by some parsers only).


def _scalar(value):
    """Classify a value after `key: ` as (kind, text) or None if unparsable.

    kind is 'empty' (a nested block may follow), 'block' (| or > scalar),
    'flow' or 'scalar'. text is the plain or quoted scalar as written, so a
    quoted "true" never equals the plain true.
    """
    value = (value or '').rstrip(' \t')
    if not value or value.startswith('#'):
        return 'empty', ''
    if value[0] in '"\'':
        end = _quoted_end(value)
        if end < 0 or not _only_comment(value[end + 1:]):
            return None
        return 'scalar', value[:end + 1]
    if value[0] in '|>':
        return ('block', '') if BLOCK_SCALAR.match(value) else None
    if value[0] == '[':
        return ('flow', '') if _flow_sequence(value) else None
    text = _plain(value)
    return None if text is None else ('scalar', text)


def _frontmatter(text):
    """Parse the frontmatter block: (publishes, end offset of the block).

    publishes is True only for `publish: true`, False for a note without
    frontmatter or without that value, and None for frontmatter this parser
    cannot read with certainty. It accepts a deliberately small YAML subset:
    top-level `key: value` lines with plain, quoted, block or one-line flow
    sequence values, and one level of nested list items or `key: value` lines
    under an empty key. Anything else, including duplicate keys, tabs,
    anchors, multi-line quoted or plain scalars and a `...` terminator, is
    unparsable, so the site's YAML parser never reads something this one
    read differently.
    """
    offset = 1 if text.startswith('\ufeff') else 0
    if not text.startswith('---\n', offset) and not text.startswith('---\r\n', offset):
        return False, 0
    position = text.index('\n', offset) + 1
    keys = set()
    publish = []
    context = None  # Kind of the last top-level value.
    nested = None  # (indent, 'seq' or 'map', keys) of the block under it.
    while position < len(text):
        newline = text.find('\n', position)
        if newline < 0:
            return None, 0  # No closing delimiter.
        line = text[position:newline].rstrip('\r')
        position = newline + 1
        if line == '---':
            if len(publish) != 1:
                return (None if publish else False), position
            return publish[0] in TRUE_VALUES, position
        if line == '...':
            return None, 0
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(' '))
        if line[indent:indent + 1] == '\t':
            return None, 0
        if context == 'block' and indent > 0:
            continue  # Literal text of a | or > scalar.
        if line.lstrip().startswith('#'):
            continue
        body = line[indent:]
        if indent == 0 and not (body == '-' or body.startswith('- ')):
            match = KEY.match(body)
            if not match:
                return None, 0
            key = match.group(1)
            if key in keys:
                return None, 0
            keys.add(key)
            parsed = _scalar(match.group(2))
            if parsed is None:
                return None, 0
            context, nested = parsed[0], None
            if key == 'publish':
                publish.append(parsed[1])
            continue
        # A nested line: allowed only under a key with an empty value.
        if context != 'empty':
            return None, 0
        if body == '-' or body.startswith('- '):
            kind, item = 'seq', body[2:]
        else:
            match = KEY.match(body)
            if not match or indent == 0:
                return None, 0
            kind, item = 'map', match.group(2)
        if nested is None:
            nested = (indent, kind, set())
        elif nested[:2] != (indent, kind):
            return None, 0
        if kind == 'map':
            if match.group(1) in nested[2]:
                return None, 0
            nested[2].add(match.group(1))
        parsed = _scalar(item)
        if parsed is None or parsed[0] not in ('scalar', 'flow'):
            return None, 0
    return None, 0  # No closing delimiter.


def frontmatter_publishes(text):
    """True only for a well-formed frontmatter block with `publish: true`.

    Returns None when the frontmatter cannot be parsed with certainty.
    """
    return _frontmatter(text)[0]


FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})')


def _backticks(line, index):
    return len(line) - index - len(line[index:].lstrip('`'))


def strip_comments(body):
    """Remove Obsidian %%comments%% and HTML <!-- comments --> from Markdown.

    Both may be inline or span lines; an unclosed comment runs to the end, as
    Obsidian hides it. Fenced code blocks and inline code spans are kept as
    written, since a comment marker there is literal text.
    """
    out = []
    fence = None
    comment = None  # The marker that closes the open comment.
    for line in body.splitlines(True):
        if comment is None:
            match = FENCE.match(line)
            if fence is not None:
                if (match and match.group(1)[0] == fence[0]
                        and len(match.group(1)) >= len(fence) and not line[match.end():].strip()):
                    fence = None
                out.append(line)
                continue
            if match and not (match.group(1)[0] == '`' and '`' in line[match.end():]):
                fence = match.group(1)
                out.append(line)
                continue
        kept = []
        index = 0
        while index < len(line):
            if comment is not None:
                end = line.find(comment, index)
                if end < 0:
                    break
                index, comment = end + len(comment), None
            elif line[index] == '`':
                # A code span closes at the next run of exactly as many backticks.
                run = _backticks(line, index)
                close = line.find('`', index + run)
                while close >= 0 and _backticks(line, close) != run:
                    close = line.find('`', close + _backticks(line, close))
                end = index + run if close < 0 else close + run
                kept.append(line[index:end])
                index = end
            elif line.startswith('%%', index):
                comment, index = '%%', index + 2
            elif line.startswith('<!--', index):
                comment, index = '-->', index + 4
            else:
                kept.append(line[index])
                index += 1
        text = ''.join(kept)
        if comment is not None and text.strip() and line.endswith('\n'):
            text += '\n'  # Text before a comment that runs on keeps its line break.
        out.append(text)
    return ''.join(out)


def published_note(text):
    """The note as published: frontmatter unchanged, comments stripped."""
    _, end = _frontmatter(text)
    return text[:end] + strip_comments(text[end:])


def read_canvas(vault, path):
    """A canvas as exported: comments stripped from text nodes, or ValueError/OSError."""
    document = json.loads(read_regular(vault, path, MAX_CANVAS_BYTES).decode('utf-8'))
    problem = canvas_problem(document)
    if problem:
        raise ValueError(problem)
    for node in document.get('nodes', []):
        if node['type'] == 'text':
            node['text'] = strip_comments(node['text'])
    return (json.dumps(document, ensure_ascii=False, indent='\t') + '\n').encode('utf-8')


def read_snapshot(vault, path):
    """The text of a publish snapshot, or ValueError/OSError if unusable."""
    data = json.loads(read_regular(vault, path, MAX_NOTE_BYTES).decode('utf-8'))
    if (not isinstance(data, dict) or data.get('version') != 1
            or isinstance(data.get('version'), bool)
            or not isinstance(data.get('text'), str)
            or not isinstance(data.get('publishedAt'), str)):
        raise ValueError('expected {"version": 1, "publishedAt": str, "text": str}')
    return data['text']


def media_index(data):
    """Return (index, listed file names) from media.json bytes, or None."""
    try:
        index = json.loads(data.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    files = index.get('files') if isinstance(index, dict) else None
    if not isinstance(files, list) or not all(
            isinstance(item, dict) and isinstance(item.get('file'), str) for item in files):
        return None
    return index, [item['file'] for item in files]


def canvas_problem(document):
    """None if document is a usable JSON Canvas, else a short problem."""
    if not isinstance(document, dict):
        return 'top level is not an object'
    nodes = document.get('nodes', [])
    edges = document.get('edges', [])
    if not isinstance(nodes, list) or not isinstance(edges, list):
        return 'nodes and edges must be lists'
    ids = set()
    for node in nodes:
        if not isinstance(node, dict):
            return 'node is not an object'
        if not isinstance(node.get('id'), str) or not isinstance(node.get('type'), str):
            return 'node needs a string id and type'
        for key in ('x', 'y', 'width', 'height'):
            value = node.get(key)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value != value or value in (float('inf'), float('-inf'))):
                return 'node %s needs a finite number %s' % (node['id'], key)
        if node['id'] in ids:
            return 'duplicate node id %s' % node['id']
        ids.add(node['id'])
        if node['type'] == 'text' and not isinstance(node.get('text'), str):
            return 'text node %s needs a string text' % node['id']
    for edge in edges:
        if not isinstance(edge, dict):
            return 'edge is not an object'
        if not all(isinstance(edge.get(key), str) for key in ('id', 'fromNode', 'toNode')):
            return 'edge needs string id, fromNode and toNode'
        if edge['fromNode'] not in ids or edge['toNode'] not in ids:
            return 'edge %s names an unknown node' % edge['id']
    return None


class Incomplete(ValueError):
    """The mirror could not be read completely; publishing now could drop content."""


def newest_change(vault, top=SITE):
    """The latest mtime or ctime of anything under vault/top, links not followed.

    ctime catches writes that keep a note's original mtime (LiveSync restores
    it) and deletions, which only touch the parent directory.
    """
    newest = 0.0
    for directory, names, files in os.walk(os.path.join(vault, top)):
        for name in [''] + names + files:
            try:
                info = os.lstat(os.path.join(directory, name))
            except FileNotFoundError:
                continue
            newest = max(newest, info.st_mtime, info.st_ctime)
    return newest


def build_export(vault, require_sidecar=False):
    """Return {relative path: bytes} for the allowlisted export.

    Raises Incomplete when a snapshot or a canvas is malformed, when a note without one
    cannot be read or its frontmatter parsed, or when require_sidecar is set and the media index is
    missing or unreadable: a partial export would unpublish content.
    """
    files = walk(vault, SITE)

    export = {}
    failed = []
    notes = {path for path in files
             if path.endswith('.md') and not path.startswith(ASSETS + '/')}
    snapshots = {}
    for path in files:
        if not path.endswith(SNAPSHOT_SUFFIX) or path.startswith(ASSETS + '/'):
            continue
        target = path[:-len(SNAPSHOT_SUFFIX)] + '.md'
        if target not in notes:
            log('%s: note is gone, snapshot ignored (deleting a note unpublishes it)' % path)
            continue
        try:
            snapshots[target] = read_snapshot(vault, path)
        except (OSError, ValueError) as error:
            log('%s: unreadable or malformed snapshot, %s' % (path, error))
            failed.append(path)
    for path in sorted(notes):
        if path in snapshots:
            text = snapshots[path]
            if _frontmatter(text)[0] is None:
                snapshot = path[:-3] + SNAPSHOT_SUFFIX
                log('%s: unparsable frontmatter' % snapshot)
                failed.append(snapshot)
                continue
            export[path] = published_note(text).encode('utf-8')
            continue
        try:
            text = read_regular(vault, path, MAX_NOTE_BYTES).decode('utf-8')
        except (OSError, ValueError) as error:
            log('%s: unreadable, %s' % (path, error))
            failed.append(path)
            continue
        published = frontmatter_publishes(text)
        if published is None:
            log('%s: unparsable frontmatter' % path)
            failed.append(path)
        elif published:
            export[path] = published_note(text).encode('utf-8')
    for path in sorted(files):
        if path.endswith('.canvas') and not path.startswith(ASSETS + '/'):
            try:
                export[path] = read_canvas(vault, path)
            except (OSError, ValueError) as error:
                log('%s: unreadable or malformed canvas, %s' % (path, error))
                failed.append(path)
    if failed:
        raise Incomplete('%d note(s) or canvas(es) under %s/ unreadable or unparsable, nothing pushed: %s'
                         % (len(failed), SITE, ', '.join(failed[:5])))

    parsed = None
    if SIDECAR not in files:
        log('%s: missing, no assets exported' % SIDECAR)
    else:
        try:
            parsed = media_index(read_regular(vault, SIDECAR, MAX_SIDECAR_BYTES))
        except (OSError, ValueError) as error:
            log('%s: unreadable, %s' % (SIDECAR, error))
        else:
            if parsed is None:
                log('%s: not exported, expected {"files": [{"file": ...}, ...]}' % SIDECAR)
    if parsed is None and require_sidecar:
        raise Incomplete('%s missing or unreadable but the last push had it, nothing pushed'
                         % SIDECAR)
    if parsed is not None:
        index, names = parsed
        exported = set()
        for name in names:
            path = ASSETS + '/' + name
            if ('/' in name or not safe_component(name) or path not in files
                    or os.path.splitext(name)[1].lower() not in ASSET_EXTENSIONS):
                log('%s: listed in %s but missing or not allowed, not exported'
                    % (path, SIDECAR))
                continue
            try:
                export[path] = read_regular(vault, path, MAX_ASSET_BYTES)
                exported.add(name)
            except (OSError, ValueError) as error:
                log('%s: skipped, %s' % (path, error))
        index = dict(index)
        index['files'] = [item for item in index['files'] if item['file'] in exported]
        export[SIDECAR] = (json.dumps(index, indent=2, ensure_ascii=False) + '\n').encode('utf-8')

    if len(export) > MAX_FILES or sum(map(len, export.values())) > MAX_TOTAL_BYTES:
        raise ValueError('export exceeds %d files or %d bytes' % (MAX_FILES, MAX_TOTAL_BYTES))
    return export


def manifest(export):
    files = [{'path': path, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
             for path, data in sorted(export.items())]
    return (json.dumps({'version': 1, 'files': files}, indent=1, sort_keys=True) + '\n').encode('utf-8')


def write_tree(root, export):
    if os.path.lexists(root):
        shutil.rmtree(root)
    os.mkdir(root, 0o755)
    for path, data in export.items():
        target = os.path.join(root, path)
        os.makedirs(os.path.dirname(target), 0o755, exist_ok=True)
        with open(target, 'wb') as handle:
            handle.write(data)
        os.chmod(target, 0o644)


def replace_file(path, data):
    temporary = path + '.tmp'
    with open(temporary, 'wb') as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def push(state, destination, rsync='rsync'):
    ssh = ' '.join([
        'ssh', '-i', os.path.join(state, 'id_ed25519'), '-o', 'IdentitiesOnly=yes',
        '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
        '-o', 'UserKnownHostsFile=' + os.path.join(state, 'known_hosts'),
        '-o', 'ConnectTimeout=20',
    ])
    # Plain options only: rrsync on the VPS vets the server-side arguments.
    base = [rsync, '--recursive', '--times', '-e', ssh]
    # The tree first, then the manifest that the VPS waits for.
    subprocess.run(base + ['--delete', os.path.join(state, 'export') + '/', destination + ':tree/'],
                   check=True, timeout=1800)
    # Into the directory, not onto an explicit file name: the VPS's rsync 3.5
    # cannot replace an existing file named as the destination ("could not
    # make way for new regular file").
    subprocess.run(base + [os.path.join(state, 'manifest.json'), destination + ':'],
                   check=True, timeout=300)


def last_pushed(state):
    """(raw manifest, set of paths) of the last successful push."""
    try:
        with open(os.path.join(state, PUSHED), 'rb') as handle:
            raw = handle.read()
    except FileNotFoundError:
        return None, set()
    try:
        return raw, {entry['path'] for entry in json.loads(raw.decode('utf-8'))['files']}
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        raise ValueError('%s is corrupt; remove it to push from scratch' % PUSHED)


def run(vault, state, destination, dry_run=False, rsync='rsync', allow_empty=False,
        settle=SETTLE_SECONDS, clock=time.time):
    with open(os.path.join(state, 'lock'), 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log('another run is in progress')
            return 'busy'
        # LiveSync writes a note as it arrives; wait until site/ is quiet so
        # the export does not catch half a change.
        before = newest_change(vault)
        if clock() - before < settle:
            log('site/ changed in the last %d s; waiting for the next run' % settle)
            return 'settling'
        previous, previous_paths = last_pushed(state)
        export = build_export(vault, require_sidecar=SIDECAR in previous_paths)
        if newest_change(vault) != before:
            log('site/ changed while exporting; waiting for the next run')
            return 'settling'
        if not allow_empty and not any(path.endswith('.md') for path in export):
            # An empty or half-synced mirror must not blank the live site.
            log('no published notes found; keeping the last pushed snapshot')
            return 'empty'
        listing = manifest(export)
        digest = hashlib.sha256(listing).hexdigest()
        if listing == previous:
            return 'unchanged'
        write_tree(os.path.join(state, 'export'), export)
        replace_file(os.path.join(state, 'manifest.json'), listing)
        if dry_run:
            log('dry run: %d files, manifest %s' % (len(export), digest))
            return 'dry-run'
        push(state, destination, rsync)
        replace_file(os.path.join(state, PUSHED), listing)
        log('pushed %d files, manifest %s' % (len(export), digest))
        return 'pushed'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--vault', default=VAULT)
    parser.add_argument('--state', default=STATE)
    parser.add_argument('--destination', default=DESTINATION)
    parser.add_argument('--dry-run', action='store_true',
                        help='build the export and manifest in --state without pushing')
    parser.add_argument('--allow-empty', action='store_true',
                        help='push even when no note is published (unpublishes everything)')
    parser.add_argument('--settle', type=int, default=SETTLE_SECONDS,
                        help='seconds site/ must be unchanged before exporting')
    args = parser.parse_args(argv)
    os.umask(0o022)
    try:
        run(args.vault, args.state, args.destination, args.dry_run, allow_empty=args.allow_empty,
            settle=args.settle)
    except Incomplete as error:
        log('incomplete mirror, retrying next run: %s' % error)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        log('failed: %s' % error)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
