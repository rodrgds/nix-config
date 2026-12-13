#!/usr/bin/python3
"""Export the publishable part of the NAS vault mirror and push it to rgo-vps.

Runs on rgo-nas (DSM Python 3.8, standard library only) from cron. Each run:

1. builds an allowlisted export: Markdown notes under site/ whose frontmatter
   says `publish: true`, the site/assets/ files those notes reference, and the
   asset sidecar filtered to those files;
2. compares its manifest digest with the last successful push and stops when
   nothing changed;
3. pushes the tree, then the manifest, with rsync over a dedicated SSH key.
   The VPS accepts a snapshot only when the tree matches that manifest.

Everything else in the vault stays on the NAS. Unsafe or unparsable input is
skipped and logged, never exported.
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
import urllib.parse

VAULT = '/volume1/docker/obsidian-livesync/vault'
STATE = '/volume1/docker/obsidian-livesync/publisher'
# The public address: SSH from rgo-nas to rgo-vps (Hermes's, as of December
# 2026) arrives from the home WAN, not the tailnet. known_hosts pins the key.
DESTINATION = 'site-content@46.224.132.97'

SITE = 'site'
ASSETS = 'site/assets'
# One metadata file for every asset, keyed by path relative to site/assets.
SIDECAR = 'site/assets/assets.json'

# Keep these in step with the VPS receiver (tests assert they match).
ASSET_EXTENSIONS = frozenset({
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.avif',
    '.pdf', '.mp3', '.m4a', '.ogg', '.mp4', '.webm',
})
MAX_NOTE_BYTES = 1024 * 1024
MAX_ASSET_BYTES = 50 * 1024 * 1024
MAX_SIDECAR_BYTES = 1024 * 1024
MAX_FILES = 5000
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_COMPONENT = 255
MAX_PATH = 1024

FRONTMATTER_KEY = re.compile(r'^([A-Za-z0-9_][A-Za-z0-9_ -]*):(?:\s+(.*?))?\s*$')
TRUE_VALUES = {'true', 'True', 'TRUE'}
WIKILINK = re.compile(r'!?\[\[([^\[\]\n]+?)\]\]')
MARKDOWN_LINK = re.compile(r'!?\[[^\]\n]*\]\(\s*(<[^>\n]+>|[^)\s]+)(?:\s+"[^"\n]*")?\s*\)')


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


def frontmatter_publishes(text):
    """True only for a well-formed frontmatter block with `publish: true`.

    Returns None when the frontmatter cannot be parsed, so the caller skips the
    note. This reads the top-level keys of simple YAML; anything it does not
    understand at top level counts as unparsable rather than guessed at.
    """
    if text.startswith('﻿'):
        text = text[1:]
    lines = text.split('\n')
    if not lines or lines[0].rstrip('\r') != '---':
        return False
    publish = []
    for raw in lines[1:]:
        line = raw.rstrip('\r')
        if line in ('---', '...'):
            if len(publish) > 1:
                return None
            return bool(publish) and publish[0] in TRUE_VALUES
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if line[0] in ' \t' or line.startswith('- '):
            continue  # Nested value or list item of the previous key.
        match = FRONTMATTER_KEY.match(line)
        if not match:
            return None
        if match.group(1).strip() == 'publish':
            value = (match.group(2) or '').split(' #')[0].strip()
            publish.append(value)
    return None  # No closing delimiter.


def references(text):
    """Link targets in a note: Obsidian embeds and links, and Markdown links."""
    targets = []
    for match in WIKILINK.finditer(text):
        target = match.group(1).split('|', 1)[0].split('#', 1)[0].strip()
        if target:
            targets.append(('wiki', target))
    for match in MARKDOWN_LINK.finditer(text):
        target = match.group(1)
        if target.startswith('<'):
            target = target[1:-1]
        if re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', target) or target.startswith('#'):
            continue  # External URL, mailto:, in-page anchor.
        target = urllib.parse.unquote(target.split('#', 1)[0].split('?', 1)[0]).strip()
        if target:
            targets.append(('markdown', target))
    return targets


def normalize(path):
    """Collapse a vault-relative path; None when it would leave the vault."""
    parts = []
    for part in path.split('/'):
        if part in ('', '.'):
            continue
        if part == '..':
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return '/'.join(parts)


def resolve(kind, target, note, assets, by_name):
    """Map one reference to an asset path under site/assets, or None."""
    note_dir = note.rsplit('/', 1)[0]
    candidates = []
    if kind == 'markdown' and not target.startswith('/'):
        candidates.append(normalize(note_dir + '/' + target))
    stripped = target.lstrip('/')
    for base in ('', SITE + '/', ASSETS + '/'):
        candidates.append(normalize(base + stripped))
    if kind == 'wiki':
        candidates.append(normalize(note_dir + '/' + target))
    for candidate in candidates:
        if candidate in assets:
            return candidate
    if kind == 'wiki' and '/' not in target:
        # Obsidian resolves a bare name anywhere in the vault; within the
        # assets folder, prefer the shallowest unambiguous match.
        matches = sorted(by_name.get(target, ()), key=lambda p: (p.count('/'), p))
        if len(matches) == 1 or (len(matches) > 1 and matches[0].count('/') < matches[1].count('/')):
            return matches[0]
        if matches:
            log('%s: ambiguous asset %r, not exported' % (note, target))
    return None


def filter_sidecar(data, exported):
    """Keep only sidecar entries for exported assets; None if unrecognized."""
    try:
        sidecar = json.loads(data.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    names = {path[len(ASSETS) + 1:] for path in exported}
    if isinstance(sidecar, dict):
        return {key: value for key, value in sorted(sidecar.items()) if key in names}
    if isinstance(sidecar, list) and all(
            isinstance(item, dict) and isinstance(item.get('file', item.get('path')), str)
            for item in sidecar):
        return [item for item in sidecar if item.get('file', item.get('path')) in names]
    return None


def build_export(vault):
    """Return {relative path: bytes} for the allowlisted export."""
    files = walk(vault, SITE)
    assets = {
        path for path in files
        if path.startswith(ASSETS + '/') and path != SIDECAR
        and os.path.splitext(path)[1].lower() in ASSET_EXTENSIONS
    }
    by_name = {}
    for path in assets:
        by_name.setdefault(path.rsplit('/', 1)[1], []).append(path)

    export = {}
    referenced = set()
    for path in files:
        if not path.endswith('.md') or path.startswith(ASSETS + '/'):
            continue
        try:
            data = read_regular(vault, path, MAX_NOTE_BYTES)
            text = data.decode('utf-8')
        except (OSError, ValueError) as error:
            log('%s: skipped, %s' % (path, error))
            continue
        published = frontmatter_publishes(text)
        if published is None:
            log('%s: skipped, unparsable frontmatter' % path)
            continue
        if not published:
            continue
        export[path] = data
        for kind, target in references(text):
            asset = resolve(kind, target, path, assets, by_name)
            if asset:
                referenced.add(asset)

    for path in sorted(referenced):
        try:
            export[path] = read_regular(vault, path, MAX_ASSET_BYTES)
        except (OSError, ValueError) as error:
            log('%s: skipped, %s' % (path, error))
    exported_assets = {p for p in export if p.startswith(ASSETS + '/')}

    if SIDECAR in files and exported_assets:
        try:
            filtered = filter_sidecar(read_regular(vault, SIDECAR, MAX_SIDECAR_BYTES), exported_assets)
        except (OSError, ValueError) as error:
            filtered = None
            log('%s: skipped, %s' % (SIDECAR, error))
        if filtered is None:
            log('%s: skipped, expected a JSON object keyed by asset path or a list of '
                'objects with "file"' % SIDECAR)
        else:
            export[SIDECAR] = (json.dumps(filtered, indent=2, ensure_ascii=False) + '\n').encode('utf-8')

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
    base = [rsync, '--recursive', '--times', '--delete', '-e', ssh]
    # The tree first, then the manifest that the VPS waits for.
    subprocess.run(base + [os.path.join(state, 'export') + '/', destination + ':tree/'],
                   check=True, timeout=1800)
    subprocess.run(base + [os.path.join(state, 'manifest.json'), destination + ':manifest.json'],
                   check=True, timeout=300)


def run(vault, state, destination, dry_run=False, rsync='rsync', allow_empty=False):
    with open(os.path.join(state, 'lock'), 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log('another run is in progress')
            return 'busy'
        export = build_export(vault)
        if not allow_empty and not any(path.endswith('.md') for path in export):
            # An empty or half-synced mirror must not blank the live site.
            log('no published notes found; keeping the last pushed snapshot')
            return 'empty'
        listing = manifest(export)
        digest = hashlib.sha256(listing).hexdigest()
        pushed = os.path.join(state, 'pushed.sha256')
        try:
            with open(pushed) as handle:
                if handle.read().strip() == digest:
                    return 'unchanged'
        except FileNotFoundError:
            pass
        write_tree(os.path.join(state, 'export'), export)
        replace_file(os.path.join(state, 'manifest.json'), listing)
        if dry_run:
            log('dry run: %d files, manifest %s' % (len(export), digest))
            return 'dry-run'
        push(state, destination, rsync)
        replace_file(pushed, (digest + '\n').encode())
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
    args = parser.parse_args(argv)
    os.umask(0o022)
    try:
        run(args.vault, args.state, args.destination, args.dry_run, allow_empty=args.allow_empty)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        log('failed: %s' % error)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
