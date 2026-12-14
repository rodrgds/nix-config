#!/usr/bin/env python3
"""Accept a vault snapshot that rgo-nas pushed into the incoming directory.

The NAS key can only write into <root>/incoming (rrsync -wo), so everything
there is untrusted. A snapshot is accepted only when incoming/tree holds
exactly the regular files listed in incoming/manifest.json, with matching sizes
and SHA-256 digests, and every path passes the content policy. Accepted files
are copied (not moved) into a new root-owned snapshot, so the NAS cannot change
them afterwards; then <root>/current is swapped atomically and the site is
asked to refresh. Any failure leaves `current` untouched.

Layout under <root>:
  incoming/tree/site/...       written by the NAS
  incoming/manifest.json       written by the NAS after the tree
  snapshots/<time>-<digest>/   accepted snapshots: manifest.json and site/
  current -> snapshots/<...>   what the site reads (CONTENT_DIR)
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
import urllib.request

KEEP = 5
SITE = 'site'
ASSETS = 'site/assets'
SIDECAR = 'site/assets/media.json'
# Keep these in step with the NAS publisher (tests assert they match).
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
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_DEPTH = 32
# A mismatch in a tree changed this recently is a transfer still running.
SETTLE_SECONDS = 300
SNAPSHOT = re.compile(r'^\d{8}T\d{6}Z-[0-9a-f]{12}$')
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, 'O_NONBLOCK', 0)


class Rejected(Exception):
    pass


class Mismatch(Rejected):
    """The tree and the manifest disagree, which is normal mid-transfer."""


class InProgress(Exception):
    """rsync is still writing; the manifest that follows triggers a new run."""


def log(message):
    print('personal-site-content: ' + message, file=sys.stderr)


def safe_component(name):
    return (0 < len(name.encode('utf-8', 'surrogateescape')) <= MAX_COMPONENT
            and name not in ('.', '..') and not name.startswith('.')
            and '/' not in name and '\\' not in name
            and not any(ord(c) < 32 or ord(c) == 127 for c in name))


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


def check_path(path):
    """Raise unless path is allowed in a snapshot; return its size limit."""
    if not isinstance(path, str):
        raise Rejected('path is not a string')
    try:
        encoded = path.encode('utf-8')
    except UnicodeEncodeError:
        raise Rejected('path is not UTF-8: %r' % path)
    parts = path.split('/')
    if (len(encoded) > MAX_PATH or len(parts) > MAX_DEPTH or parts[0] != SITE
            or len(parts) < 2 or not all(safe_component(p) for p in parts)):
        raise Rejected('path not allowed: %r' % path)
    extension = os.path.splitext(path)[1].lower()
    if path == SIDECAR:
        return MAX_SIDECAR_BYTES
    if path.startswith(ASSETS + '/'):
        if extension not in ASSET_EXTENSIONS:
            raise Rejected('asset type not allowed: %r' % path)
        return MAX_ASSET_BYTES
    if path.endswith('.canvas'):
        return MAX_CANVAS_BYTES
    if extension != '.md':
        raise Rejected('only Markdown notes and canvases are allowed outside site/assets: %r'
                       % path)
    return MAX_NOTE_BYTES


def read_manifest(incoming_fd):
    fd = os.open('manifest.json', FILE, dir_fd=incoming_fd)
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise Rejected('manifest is not a regular file')
        raw = handle.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise Rejected('manifest too large')
    try:
        document = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise Rejected('manifest is not JSON')
    if not isinstance(document, dict) or document.get('version') != 1 or not isinstance(document.get('files'), list):
        raise Rejected('manifest has the wrong shape')
    entries = document['files']
    if len(entries) > MAX_FILES:
        raise Rejected('too many files')
    files = {}
    total = 0
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {'path', 'size', 'sha256'}:
            raise Rejected('manifest entry has the wrong shape')
        path, size, digest = entry['path'], entry['size'], entry['sha256']
        limit = check_path(path)
        if type(size) is not int or not 0 <= size <= limit:
            raise Rejected('size not allowed for %r' % path)
        if not isinstance(digest, str) or not re.match(r'^[0-9a-f]{64}$', digest):
            raise Rejected('bad digest for %r' % path)
        if path in files:
            raise Rejected('duplicate path %r' % path)
        files[path] = (size, digest)
        total += size
    if total > MAX_TOTAL_BYTES:
        raise Rejected('snapshot too large')
    directories = {path.rsplit('/', i)[0] for path in files for i in range(1, path.count('/') + 1)}
    if directories & set(files):
        raise Rejected('a file path is also a directory')
    return raw, files


def scan(tree_fd, prefix=SITE, depth=1):
    """Every regular file under tree/site, rejecting links and special files."""
    found = set()
    if depth > MAX_DEPTH:
        raise Rejected('tree too deep')
    for name in os.listdir(tree_fd):
        path = prefix + '/' + name
        if name.startswith('.'):
            # rsync's temporary names; the next push's --delete removes leftovers.
            raise InProgress('temporary file %r' % path)
        if not safe_component(name):
            raise Rejected('unexpected entry %r' % path)
        mode = os.stat(name, dir_fd=tree_fd, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            child = os.open(name, DIRECTORY, dir_fd=tree_fd)
            try:
                found |= scan(child, path, depth + 1)
            finally:
                os.close(child)
        elif stat.S_ISREG(mode):
            found.add(path)
        else:
            raise Rejected('not a regular file or directory: %r' % path)
        if len(found) > MAX_FILES:
            raise Rejected('too many files in tree')
    return found


def open_beneath(root_fd, path, flags=DIRECTORY):
    """Open root_fd/path without following a link at any component."""
    parts = path.split('/')
    fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return os.open(parts[-1], flags, dir_fd=fd)
    finally:
        os.close(fd)


def copy_verified(tree_fd, path, size, digest, destination):
    source = open_beneath(tree_fd, path, FILE)
    with os.fdopen(source, 'rb') as reader:
        if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode):
            raise Rejected('not a regular file: %r' % path)
        os.makedirs(os.path.dirname(destination), 0o755, exist_ok=True)
        hasher = hashlib.sha256()
        copied = 0
        with open(destination, 'xb') as writer:
            while True:
                chunk = reader.read(min(1024 * 1024, size + 1 - copied))
                if not chunk:
                    break
                copied += len(chunk)
                if copied > size:
                    raise Mismatch('%r is larger than its manifest entry' % path)
                hasher.update(chunk)
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
    os.chmod(destination, 0o644)
    if copied != size or hasher.hexdigest() != digest:
        raise Mismatch('%r does not match its manifest entry' % path)
    if path.endswith(('.md', '.canvas')) or path == SIDECAR:
        with open(destination, 'rb') as handle:
            data = handle.read()
        try:
            text = data.decode('utf-8')
            if path == SIDECAR:
                json.loads(text)
            elif path.endswith('.canvas'):
                problem = canvas_problem(json.loads(text))
                if problem:
                    raise Rejected('%r is not a valid canvas: %s' % (path, problem))
        except (UnicodeDecodeError, ValueError):
            raise Rejected('%r is not valid UTF-8%s'
                           % (path, ' JSON' if path == SIDECAR or path.endswith('.canvas') else ''))


def current_manifest(root):
    try:
        with open(os.path.join(root, 'current', 'manifest.json'), 'rb') as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def prune(root, keep):
    snapshots = os.path.join(root, 'snapshots')
    try:
        active = os.path.basename(os.readlink(os.path.join(root, 'current')))
    except FileNotFoundError:
        active = None
    names = sorted(name for name in os.listdir(snapshots) if SNAPSHOT.match(name))
    for name in os.listdir(snapshots):
        if name.startswith('.tmp-'):
            shutil.rmtree(os.path.join(snapshots, name))
    for name in names[:-keep] if keep else names:
        if name != active:
            shutil.rmtree(os.path.join(snapshots, name))


def refresh(url, secret_file):
    with open(secret_file) as handle:
        secret = handle.read().strip()
    request = urllib.request.Request(url, method='POST', data=b'',
                                     headers={'Authorization': 'Bearer ' + secret})
    with urllib.request.urlopen(request, timeout=15) as response:
        if response.status >= 300:
            raise OSError('refresh returned HTTP %d' % response.status)


def last_change(incoming):
    """The latest ctime under incoming (rsync sets mtimes, never ctimes)."""
    newest = 0.0
    for directory, names, files in os.walk(incoming):
        for name in [''] + names + files:
            try:
                newest = max(newest, os.lstat(os.path.join(directory, name)).st_ctime)
            except FileNotFoundError:
                continue
    return newest


def accept(root, keep=KEEP, now=None, settle=SETTLE_SECONDS):
    """Validate incoming and swap `current`. Returns the snapshot name or None.

    A tree that does not match its manifest is rejected, unless incoming
    changed in the last `settle` seconds: then a push is still running (the
    timer can fire mid-transfer) and its manifest will start another run.
    """
    try:
        return _accept(root, keep, now)
    except Mismatch as error:
        if time.time() - last_change(os.path.join(root, 'incoming')) < settle:
            raise InProgress(str(error))
        raise


def _accept(root, keep, now):
    incoming = os.open(os.path.join(root, 'incoming'), DIRECTORY)
    try:
        try:
            raw, files = read_manifest(incoming)
        except FileNotFoundError:
            log('no manifest yet')
            return None
        if raw == current_manifest(root):
            log('unchanged')
            return None
        tree = os.open('tree', DIRECTORY, dir_fd=incoming)
        try:
            try:
                site = os.open(SITE, DIRECTORY, dir_fd=tree)
            except FileNotFoundError:
                present = set()
            else:
                try:
                    present = scan(site)
                finally:
                    os.close(site)
            if set(os.listdir(tree)) - {SITE}:
                raise Rejected('unexpected entries beside site/ in the tree')
            if present != set(files):
                missing = sorted(set(files) - present)[:5]
                extra = sorted(present - set(files))[:5]
                raise Mismatch('tree does not match manifest (missing %s, extra %s)' % (missing, extra))

            digest = hashlib.sha256(raw).hexdigest()
            stamp = (now or datetime.datetime.now(datetime.timezone.utc)).strftime('%Y%m%dT%H%M%SZ')
            name = '%s-%s' % (stamp, digest[:12])
            snapshots = os.path.join(root, 'snapshots')
            staging = os.path.join(snapshots, '.tmp-' + name)
            os.mkdir(staging, 0o755)
            try:
                os.mkdir(os.path.join(staging, SITE), 0o755)
                for path, (size, file_digest) in sorted(files.items()):
                    copy_verified(tree, path, size, file_digest, os.path.join(staging, path))
                with open(os.path.join(staging, 'manifest.json'), 'xb') as handle:
                    handle.write(raw)
                os.chmod(os.path.join(staging, 'manifest.json'), 0o644)
                for directory, _, _ in os.walk(staging):
                    os.chmod(directory, 0o755)
                os.rename(staging, os.path.join(snapshots, name))
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise
        finally:
            os.close(tree)
    finally:
        os.close(incoming)

    link = os.path.join(root, '.current.tmp')
    if os.path.lexists(link):
        os.unlink(link)
    os.symlink('snapshots/' + name, link)
    os.replace(link, os.path.join(root, 'current'))
    root_fd = os.open(root, DIRECTORY)
    try:
        os.fsync(root_fd)
    finally:
        os.close(root_fd)
    prune(root, keep)
    log('accepted %s (%d files)' % (name, len(files)))
    return name


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--root', required=True)
    parser.add_argument('--keep', type=int, default=KEEP)
    parser.add_argument('--refresh-url')
    parser.add_argument('--refresh-secret-file')
    args = parser.parse_args(argv)
    os.umask(0o022)
    with open(os.path.join(args.root, '.lock'), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            accepted = accept(args.root, max(args.keep, 1))
        except InProgress as error:
            log('transfer in progress, waiting for its manifest: %s' % error)
            return 0
        except (Rejected, OSError) as error:
            log('rejected incoming snapshot, current left unchanged: %s' % error)
            return 1
    if accepted and args.refresh_url:
        try:
            refresh(args.refresh_url, args.refresh_secret_file)
        except OSError as error:
            log('snapshot is live but the site refresh failed: %s' % error)
            return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
