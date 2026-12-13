#!/usr/bin/python3
"""Dump the vault's CouchDB database to a dated, gzipped JSON file.

Runs on rgo-nas (DSM Python 3.8, standard library only) from cron, as the
vault-sync user, with the read-only nas-mirror credentials from the LiveSync
settings file. Each run writes

  <dir>/secondbrain-<UTC time>.json.gz

holding `_all_docs?include_docs=true&attachments=true&conflicts=true`: every
live document with its current revision, including LiveSync's chunk documents,
which is what a restore through `_bulk_docs` with `new_edits: false` needs.
The dump is written to a temporary name and kept only when it parses and holds
at least one document, so a failing CouchDB never rotates out good dumps. The
newest KEEP dumps are kept. See README.md for restoring.
"""
import argparse
import base64
import datetime
import gzip
import json
import os
import re
import shutil
import sys
import urllib.parse
import urllib.request

SETTINGS = '/volume1/docker/vault-mirror/secrets/settings.json'
DIRECTORY = '/volume1/docker/vault-mirror/backups'
KEEP = 14
DUMP = re.compile(r'^(?P<db>.+)-\d{8}T\d{6}Z\.json\.gz$')


def log(message):
    print('vault-backup: ' + message, file=sys.stderr)


def fetch(settings, destination, timeout=600):
    """Stream the dump into a gzip file at destination."""
    uri = settings['couchDB_URI'].rstrip('/')
    database = urllib.parse.quote(settings['couchDB_DBNAME'], safe='')
    url = '%s/%s/_all_docs?include_docs=true&attachments=true&conflicts=true' % (uri, database)
    credentials = '%s:%s' % (settings['couchDB_USER'], settings['couchDB_PASSWORD'])
    request = urllib.request.Request(url, headers={
        'Accept': 'application/json',
        'Authorization': 'Basic ' + base64.b64encode(credentials.encode()).decode(),
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as raw, gzip.GzipFile(fileobj=raw, mode='wb') as handle:
            shutil.copyfileobj(response, handle, 1024 * 1024)
            handle.flush()
        with open(destination, 'rb') as written:
            os.fsync(written.fileno())


def check(path):
    """Number of documents in a dump; raise ValueError if it is not one."""
    with gzip.open(path, 'rt', encoding='utf-8') as handle:
        document = json.load(handle)
    rows = document.get('rows') if isinstance(document, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) and 'doc' in row for row in rows):
        raise ValueError('not an _all_docs response with documents')
    if not rows:
        raise ValueError('the database returned no documents')
    return len(rows)


def prune(directory, database, keep):
    dumps = sorted(name for name in os.listdir(directory)
                   if DUMP.match(name) and DUMP.match(name).group('db') == database)
    for name in dumps[:-keep]:
        os.unlink(os.path.join(directory, name))
    for name in os.listdir(directory):
        if name.startswith('.tmp-'):
            os.unlink(os.path.join(directory, name))


def run(settings_path, directory, keep=KEEP, now=None):
    with open(settings_path) as handle:
        settings = json.load(handle)
    database = settings['couchDB_DBNAME']
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).strftime('%Y%m%dT%H%M%SZ')
    name = '%s-%s.json.gz' % (database, stamp)
    temporary = os.path.join(directory, '.tmp-' + name)
    try:
        fetch(settings, temporary)
        count = check(temporary)
        os.replace(temporary, os.path.join(directory, name))
    except BaseException:
        if os.path.lexists(temporary):
            os.unlink(temporary)
        raise
    prune(directory, database, max(keep, 1))
    log('wrote %s (%d documents)' % (name, count))
    return name


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--settings', default=SETTINGS)
    parser.add_argument('--dir', default=DIRECTORY)
    parser.add_argument('--keep', type=int, default=KEEP)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        run(args.settings, args.dir, args.keep)
    except (OSError, ValueError, KeyError) as error:
        log('failed, older dumps kept: %s' % error)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
