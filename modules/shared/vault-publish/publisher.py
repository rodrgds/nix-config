#!/usr/bin/python3
"""Export the publishable part of the NAS vault mirror and push it to rgo-vps.

Runs on rgo-nas (DSM Python 3.8, standard library only) from cron. Each run:

1. builds an allowlisted export: Markdown notes under site/ whose frontmatter
   says `publish: true`, the files directly in site/assets/ that the media
   index (site/assets/media.json, see docs/vault-content.md in the website
   repository) lists, and that index limited to those files. Listing a file
   in the index is what makes it public, as the website spec defines;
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

VAULT = '/volume1/docker/obsidian-livesync/vault'
STATE = '/volume1/docker/obsidian-livesync/publisher'
# The public address: SSH from rgo-nas to rgo-vps (Hermes's, as of December
# 2026) arrives from the home WAN, not the tailnet. known_hosts pins the key.
DESTINATION = 'site-content@46.224.132.97'

SITE = 'site'
ASSETS = 'site/assets'
# The media index: {"version": 1, "files": [{"id": ..., "file": "<name>", ...}]}.
SIDECAR = 'site/assets/media.json'

# Keep these in step with the VPS receiver (tests assert they match).
ASSET_EXTENSIONS = frozenset({
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.avif', '.svg',
    '.pdf', '.mp3', '.m4a', '.ogg', '.mp4', '.webm', '.woff', '.woff2',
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


def build_export(vault):
    """Return {relative path: bytes} for the allowlisted export."""
    files = walk(vault, SITE)

    export = {}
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
        if published:
            export[path] = data

    if SIDECAR not in files:
        log('%s: missing, no assets exported' % SIDECAR)
    else:
        try:
            parsed = media_index(read_regular(vault, SIDECAR, MAX_SIDECAR_BYTES))
        except (OSError, ValueError) as error:
            parsed = None
            log('%s: skipped, %s' % (SIDECAR, error))
        if parsed is None:
            log('%s: not exported, expected {"files": [{"file": ...}, ...]}' % SIDECAR)
        else:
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
