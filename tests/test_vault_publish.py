"""Vault publishing: the NAS export allowlist and the VPS snapshot receiver."""
import contextlib
import datetime
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import textwrap
import threading
import unittest

MODULE = Path(__file__).resolve().parents[1] / 'modules/shared/vault-publish'
sys.path.insert(0, str(MODULE))
import publisher  # noqa: E402
import receiver  # noqa: E402

# Stands in for rsync over SSH: copies `src` to `<remote root>/<path>` for a
# `host:path` destination, mirroring --recursive --delete for directories.
FAKE_RSYNC = textwrap.dedent('''\
    #!{python}
    import os, shutil, sys
    remote = os.environ['FAKE_REMOTE']
    with open(os.path.join(remote, '..', 'rsync-calls'), 'a') as log:
        log.write(' '.join(sys.argv[1:]) + '\\n')
    source, target = sys.argv[-2], sys.argv[-1].split(':', 1)[1]
    target = os.path.join(remote, target)
    if source.endswith('/'):
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(source, target)
    else:
        shutil.copy(source, target)
''')


def note(publish='true', body=''):
    head = '' if publish is None else 'publish: %s\n' % publish
    return '---\ntitle: A note\n%stags:\n  - x\n---\n%s\n' % (head, body)


class Vault:
    def __init__(self, root):
        self.root = Path(root)

    def write(self, path, content):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode())
        return target


class Publisher(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.vault = Vault(self.base / 'vault')
        self.vault.root.mkdir()

    def export(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = publisher.build_export(str(self.vault.root))
        self.log = stderr.getvalue()
        return result

    def test_only_published_notes_under_site_are_exported(self):
        self.vault.write('site/posts/hello.md', note('true'))
        self.vault.write('journal/secret.md', note('true'))
        self.vault.write('secret.md', note('true'))
        self.vault.write('site/posts/draft.md', note('false'))
        self.vault.write('site/posts/unset.md', note(None))
        self.vault.write('site/posts/no-frontmatter.md', 'publish: true\n')
        self.vault.write('site/posts/quoted.md', note('"true"'))
        self.assertEqual(set(self.export()), {'site/posts/hello.md'})

    def test_unparsable_or_ambiguous_frontmatter_is_skipped_and_logged(self):
        self.vault.write('site/unclosed.md', '---\npublish: true\nbody\n')
        self.vault.write('site/garbage.md', '---\npublish: true\n{not: yaml\n---\n')
        self.vault.write('site/twice.md', '---\npublish: true\npublish: false\n---\n')
        self.assertEqual(self.export(), {})
        for name in ('unclosed', 'garbage', 'twice'):
            self.assertIn('site/%s.md: skipped, unparsable frontmatter' % name, self.log)

    def media(self, *files):
        self.vault.write('site/assets/media.json', json.dumps({
            'version': 1,
            'files': [{'id': i + 1, 'file': name, 'alt': name} for i, name in enumerate(files)],
        }))

    def test_only_assets_listed_in_the_media_index_are_exported(self):
        self.vault.write('site/posts/hello.md', note(body='![[photo.jpg]] ![[private.png]]'))
        for name in ('photo.jpg', 'logo.svg', 'font.woff2', 'private.png'):
            self.vault.write('site/assets/' + name, b'data ' + name.encode())
        self.vault.write('private/elsewhere.png', b'private')
        self.media('photo.jpg', 'logo.svg', 'font.woff2')
        export = self.export()
        self.assertEqual(set(export), {
            'site/posts/hello.md', 'site/assets/media.json', 'site/assets/photo.jpg',
            'site/assets/logo.svg', 'site/assets/font.woff2'})

    def test_media_index_entries_cannot_escape_the_assets_folder(self):
        self.vault.write('private/scan.png', b'private')
        self.vault.write('site/scan.png', b'beside notes, not an asset')
        self.vault.write('site/assets/sub/deep.png', b'nested')
        self.vault.write('site/assets/ok.png', b'ok')
        self.media('../../private/scan.png', '../scan.png', 'sub/deep.png', '..', 'ok.png')
        export = self.export()
        self.assertEqual(set(export), {'site/assets/media.json', 'site/assets/ok.png'})
        self.assertEqual([f['file'] for f in json.loads(export['site/assets/media.json'])['files']],
                         ['ok.png'])

    def test_symlinks_are_never_followed(self):
        secret = self.vault.write('private/secret.md', note('true', 'secret'))
        picture = self.vault.write('private/secret.png', b'secret')
        self.vault.write('site/posts/hello.md', note())
        self.vault.write('site/assets/real.png', b'real')
        (self.vault.root / 'site/posts/linked.md').symlink_to(secret)
        (self.vault.root / 'site/assets/linked.png').symlink_to(picture)
        (self.vault.root / 'site/private').symlink_to(self.vault.root / 'private')
        self.media('linked.png', 'real.png')
        self.assertEqual(set(self.export()), {
            'site/posts/hello.md', 'site/assets/media.json', 'site/assets/real.png'})
        self.assertIn('skip symlink site/posts/linked.md', self.log)

    def test_symlinked_site_folder_exports_nothing(self):
        self.vault.write('private/site/hello.md', note())
        (self.vault.root / 'site').symlink_to(self.vault.root / 'private/site')
        self.assertEqual(self.export(), {})

    def test_hidden_and_disallowed_files_are_ignored(self):
        self.vault.write('site/.obsidian/workspace.md', note())
        self.vault.write('site/.hidden.md', note())
        self.vault.write('site/posts/hello.md', note())
        for name in ('run.sh', 'page.html', 'noextension'):
            self.vault.write('site/assets/' + name, b'x')
        self.media('run.sh', 'page.html', 'noextension')
        export = self.export()
        self.assertEqual(set(export), {'site/posts/hello.md', 'site/assets/media.json'})
        self.assertEqual(json.loads(export['site/assets/media.json'])['files'], [])

    def test_media_index_keeps_other_fields_and_drops_unexported_entries(self):
        self.vault.write('site/assets/a.png', b'a')
        self.vault.write('site/assets/media.json', json.dumps({'version': 1, 'files': [
            {'id': 1, 'file': 'a.png', 'alt': 'A', 'folder': 'Logos'},
            {'id': 2, 'file': 'gone.png', 'alt': 'Where I live'}]}))
        index = json.loads(self.export()['site/assets/media.json'])
        self.assertEqual(index, {'version': 1, 'files': [
            {'id': 1, 'file': 'a.png', 'alt': 'A', 'folder': 'Logos'}]})

    def test_unrecognized_media_index_exports_no_assets(self):
        self.vault.write('site/posts/hello.md', note())
        self.vault.write('site/assets/a.png', b'a')
        self.vault.write('site/assets/media.json', '"private.png has my address"')
        self.assertEqual(set(self.export()), {'site/posts/hello.md'})
        self.assertIn('media.json: not exported', self.log)


class Receiver(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'content'
        for path in ('incoming', 'snapshots'):
            (self.root / path).mkdir(parents=True)
        self.stamp = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)

    def stage(self, files, manifest=None):
        tree = self.root / 'incoming/tree'
        if tree.exists():
            import shutil
            shutil.rmtree(tree)
        tree.mkdir()
        for path, data in files.items():
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).write_bytes(data)
        listing = manifest if manifest is not None else publisher.manifest(files)
        (self.root / 'incoming/manifest.json').write_bytes(listing)

    def accept(self):
        self.stamp += datetime.timedelta(minutes=1)
        with contextlib.redirect_stderr(io.StringIO()):
            return receiver.accept(str(self.root), keep=3, now=self.stamp)

    def current(self):
        return os.readlink(self.root / 'current')

    def test_accepts_a_matching_snapshot_read_only(self):
        self.stage({'site/posts/a.md': b'# A', 'site/assets/a.png': b'png'})
        name = self.accept()
        self.assertEqual(self.current(), 'snapshots/' + name)
        current = self.root / 'current'
        self.assertEqual((current / 'site/posts/a.md').read_bytes(), b'# A')
        mode = (current / 'site/assets/a.png').stat().st_mode
        self.assertEqual(stat.S_IMODE(mode), 0o644)
        self.assertIsNone(self.accept(), 'an unchanged manifest is not a new snapshot')

    def assertRejected(self, files, manifest=None, setup=None):
        if not os.path.lexists(self.root / 'current'):
            self.stage({'site/ok.md': b'ok'})
            self.accept()
        before = self.root / self.current()
        self.stage(files, manifest)
        if setup:
            setup(self.root / 'incoming/tree')
        with self.assertRaises((receiver.Rejected, OSError)):
            self.accept()
        self.assertEqual(self.current(), 'snapshots/' + before.name)
        self.assertEqual(sorted(p.name for p in (self.root / 'snapshots').iterdir()), [before.name])

    def test_rejects_symlinks_in_the_tree(self):
        def link(tree):
            (tree / 'site/evil.md').symlink_to('/etc/passwd')
        self.assertRejected({'site/a.md': b'a'}, setup=link)

    def test_rejects_a_symlinked_site_folder(self):
        def link(tree):
            (tree / 'site').rename(tree / 'real')
            (tree / 'site').symlink_to(tree / 'real')
        self.assertRejected({'site/a.md': b'a'}, setup=link)

    def test_rejects_content_that_differs_from_the_manifest(self):
        listing = publisher.manifest({'site/a.md': b'original'})
        self.assertRejected({'site/a.md': b'tampered'}, listing)

    def test_rejects_files_missing_from_the_manifest(self):
        listing = publisher.manifest({'site/a.md': b'a'})
        self.assertRejected({'site/a.md': b'a', 'site/b.md': b'b'}, listing)

    def test_rejects_paths_outside_the_policy(self):
        for path in ('notes/a.md', 'site/../a.md', 'site/a.html', 'site/assets/x.html',
                     'site/assets/run.sh', 'site/.hidden.md', 'site/data.json', '/site/a.md'):
            with self.subTest(path=path):
                listing = json.dumps({'version': 1, 'files': [{
                    'path': path, 'size': 1, 'sha256': hashlib.sha256(b'a').hexdigest()}]})
                self.assertRejected({'site/a.md': b'a'}, listing.encode())

    def test_rejects_oversized_files(self):
        big = b'x' * (receiver.MAX_NOTE_BYTES + 1)
        self.assertRejected({'site/big.md': big})

    def test_rejects_invalid_utf8_notes_and_sidecar(self):
        self.assertRejected({'site/a.md': b'\xff\xfe'})
        self.assertRejected({'site/assets/media.json': b'{broken'})

    def test_keeps_a_bounded_history(self):
        for index in range(5):
            self.stage({'site/a.md': str(index).encode()})
            self.accept()
        names = sorted(p.name for p in (self.root / 'snapshots').iterdir())
        self.assertEqual(len(names), 3)
        self.assertEqual(self.current(), 'snapshots/' + names[-1])

    def test_waits_for_an_unfinished_transfer(self):
        self.stage({'site/a.md': b'a'})
        (self.root / 'incoming/tree/site/.b.md.XyZ123').write_bytes(b'partial')
        with self.assertRaises(receiver.InProgress):
            self.accept()
        self.assertFalse(os.path.lexists(self.root / 'current'))

    def test_policy_matches_the_publisher(self):
        for name in ('ASSET_EXTENSIONS', 'MAX_NOTE_BYTES', 'MAX_ASSET_BYTES', 'MAX_SIDECAR_BYTES',
                     'MAX_FILES', 'MAX_TOTAL_BYTES', 'SIDECAR', 'ASSETS', 'SITE'):
            self.assertEqual(getattr(publisher, name), getattr(receiver, name), name)


class EndToEnd(unittest.TestCase):
    """Publisher → fake rsync → receiver CLI → site refresh."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.vault = Vault(base / 'vault')
        self.state = base / 'state'
        self.state.mkdir()
        self.root = base / 'content'
        for path in ('incoming', 'snapshots'):
            (self.root / path).mkdir(parents=True)
        self.rsync = base / 'rsync'
        self.rsync.write_text(FAKE_RSYNC.format(python=sys.executable))
        self.rsync.chmod(0o755)
        self.secret = base / 'secret'
        self.secret.write_text('s3cret\n')
        os.environ['FAKE_REMOTE'] = str(self.root / 'incoming')
        self.addCleanup(os.environ.pop, 'FAKE_REMOTE')

        self.requests = []
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                test.requests.append((self.path, self.headers.get('Authorization')))
                self.send_response(202)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def publish(self):
        with contextlib.redirect_stderr(io.StringIO()):
            return publisher.run(str(self.vault.root), str(self.state), 'site-content@vps',
                                 rsync=str(self.rsync))

    def receive(self):
        url = 'http://127.0.0.1:%d/api/refresh' % self.server.server_port
        with contextlib.redirect_stderr(io.StringIO()):
            return receiver.main(['--root', str(self.root), '--refresh-url', url,
                                  '--refresh-secret-file', str(self.secret)])

    def test_publish_receive_and_refresh(self):
        self.vault.write('site/hello.md', note(body='![[a.png]]'))
        self.vault.write('site/assets/a.png', b'a')
        self.vault.write('site/assets/media.json', json.dumps(
            {'version': 1, 'files': [{'id': 1, 'file': 'a.png'}]}))
        self.vault.write('diary/today.md', note())
        self.assertEqual(self.publish(), 'pushed')
        self.assertEqual(self.receive(), 0)
        published = sorted(str(p.relative_to(self.root / 'current'))
                           for p in (self.root / 'current').rglob('*') if p.is_file())
        self.assertEqual(published, ['manifest.json', 'site/assets/a.png',
                                     'site/assets/media.json', 'site/hello.md'])
        self.assertEqual(self.requests, [('/api/refresh', 'Bearer s3cret')])

        self.assertEqual(self.publish(), 'unchanged')
        calls = (self.root / 'rsync-calls').read_text().splitlines()
        self.assertEqual(len(calls), 2, 'an unchanged export is not pushed again')

        self.vault.write('site/hello.md', note('false'))
        self.assertEqual(self.publish(), 'empty', 'unpublishing everything needs --allow-empty')
        self.assertEqual(self.receive(), 0)
        self.assertEqual(len(self.requests), 1, 'nothing new, no refresh')


if __name__ == '__main__':
    unittest.main()
