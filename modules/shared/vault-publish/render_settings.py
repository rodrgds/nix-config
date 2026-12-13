#!/usr/bin/python3
"""Write the LiveSync CLI settings with the nas-mirror credentials.

Merges livesync-settings.json (reviewed, no secrets) with the CouchDB password
and the vault's shared document ID key, read from files, into a 0600 settings
file. Mirrors what modules/apps/obsidian does for workstations. LiveSync only
accepts the ID key in its encrypted form (encryptedIdDerivationKey), which is
the obsidian_livesync_id_key_encrypted sops secret.

  python3 -I render_settings.py --password-file PASSWORD --id-key-file ENCRYPTED_ID_KEY \\
      [--couchdb-uri URI] --out /volume1/docker/vault-mirror/secrets/settings.json
"""
import argparse
import json
import os
import urllib.parse

TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'livesync-settings.json')


def render(template, password, id_key, couchdb_uri=None):
    settings = dict(template)
    if couchdb_uri:
        settings['couchDB_URI'] = couchdb_uri
    uri = urllib.parse.urlsplit(settings['couchDB_URI'])
    user = settings['couchDB_USER']
    remote = settings['activeConfigurationId']
    settings.update({
        'couchDB_PASSWORD': password,
        'encryptedIdDerivationKey': id_key,
        'remoteConfigurations': {
            remote: {
                'id': remote,
                'name': 'CouchDB %s' % uri.netloc,
                'uri': 'sls+%s://%s:%s@%s/?db=%s' % (
                    uri.scheme, urllib.parse.quote(user, safe=''),
                    urllib.parse.quote(password, safe=''), uri.netloc,
                    urllib.parse.quote(settings['couchDB_DBNAME'], safe='')),
                'isEncrypted': False,
            },
        },
    })
    return settings


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--password-file', required=True)
    parser.add_argument('--id-key-file', required=True)
    parser.add_argument('--couchdb-uri')
    parser.add_argument('--out', required=True)
    args = parser.parse_args()
    with open(TEMPLATE) as handle:
        template = json.load(handle)
    with open(args.password_file) as handle:
        password = handle.read().strip()
    with open(args.id_key_file) as handle:
        id_key = handle.read().strip()
    settings = render(template, password, id_key, args.couchdb_uri)
    temporary = args.out + '.tmp'
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as handle:
        json.dump(settings, handle, indent=2)
        handle.write('\n')
    os.replace(temporary, args.out)


if __name__ == '__main__':
    main()
