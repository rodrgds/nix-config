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
import backup_couchdb  # noqa: E402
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


def canvas(text='hello', **extra):
    document = {'nodes': [
        {'id': 'a', 'type': 'text', 'text': text, 'x': 0, 'y': 0, 'width': 100, 'height': 50},
        {'id': 'b', 'type': 'file', 'file': 'x.md', 'x': 200, 'y': 0, 'width': 100.5, 'height': 50},
    ], 'edges': [{'id': 'e', 'fromNode': 'a', 'toNode': 'b'}]}
    document.update(extra)
    return json.dumps(document)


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
        try:
            with contextlib.redirect_stderr(stderr):
                return publisher.build_export(str(self.vault.root))
        finally:
            self.log = stderr.getvalue()

    def test_only_published_notes_under_site_are_exported(self):
        self.vault.write('site/posts/hello.md', note('true'))
        self.vault.write('journal/secret.md', note('true'))
        self.vault.write('secret.md', note('true'))
        self.vault.write('site/posts/draft.md', note('false'))
        self.vault.write('site/posts/unset.md', note(None))
        self.vault.write('site/posts/no-frontmatter.md', 'publish: true\n')
        self.vault.write('site/posts/quoted.md', note('"true"'))
        self.assertEqual(set(self.export()), {'site/posts/hello.md'})

    def test_unparsable_frontmatter_fails_the_whole_export(self):
        self.vault.write('site/posts/hello.md', note())
        self.vault.write('site/unclosed.md', '---\npublish: true\nbody\n')
        self.vault.write('site/garbage.md', '---\npublish: true\n{not: yaml\n---\n')
        self.vault.write('site/twice.md', '---\npublish: true\npublish: false\n---\n')
        with self.assertRaises(publisher.Incomplete):
            self.export()
        for name in ('unclosed', 'garbage', 'twice'):
            self.assertIn('site/%s.md: unparsable frontmatter' % name, self.log)

    def test_unreadable_note_fails_the_whole_export(self):
        self.vault.write('site/posts/hello.md', note())
        self.vault.write('site/posts/locked.md', note()).chmod(0)
        with self.assertRaises(publisher.Incomplete):
            self.export()
        self.assertIn('site/posts/locked.md: unreadable', self.log)

    def test_frontmatter_a_yaml_parser_could_read_differently_is_unparsable(self):
        unparsable = {
            'colon in value': 'publish: true\ntitle: Paris: a guide\n',
            'value ending in a colon': 'publish: true\ntitle: Notes:\n',
            'unclosed double quote': 'publish: true\ntitle: "Paris\n',
            'unclosed single quote': "publish: true\ntitle: 'it''s\n",
            'text after a quote': 'publish: true\ntitle: "a" b\n',
            'flow mapping': 'publish: true\nmeta: {a: 1}\n',
            'nested flow sequence': 'publish: true\ntags: [a, [b]]\n',
            'unclosed flow sequence': 'publish: true\ntags: [a, b\n',
            'mapping inside a flow sequence': 'publish: true\ntags: [a: b]\n',
            'document end marker': 'publish: true\n...\n',
            'duplicate key': 'publish: true\ntitle: a\ntitle: b\n',
            'anchor': 'publish: &x true\n',
            'tab indentation': 'publish: true\ntags:\n\t- a\n',
            'multi-line plain scalar': 'publish: true\ntitle: a\n  b\n',
            'mapping in a list item': 'publish: true\ntags:\n  - a: b\n',
        }
        for name, block in unparsable.items():
            with self.subTest(name):
                self.assertIsNone(publisher.frontmatter_publishes('---\n%s---\nbody\n' % block))
        parsable = {
            'nested list': ('publish: true\ntags:\n  - x\n  - "y: z"\n', True),
            'flow list': ('publish: true\ntags: [a, "b c"]\n', True),
            'block scalar': ('publish: true\nsummary: |\n  a: b\n  # text\n', True),
            'comment': ('publish: true # live\ntitle: C# notes\n', True),
            'quoted true': ('publish: "true"\n', False),
            'nested mapping': ('publish: false\ncover:\n  file: a.png\n', False),
        }
        for name, (block, expected) in parsable.items():
            with self.subTest(name):
                self.assertIs(publisher.frontmatter_publishes('---\n%s---\nbody\n' % block),
                              expected)

    def test_comments_are_stripped_from_published_notes(self):
        body = textwrap.dedent('''\
            Intro %%private aside%% text <!-- hidden --> end.
            %%
            A multi-line private note.
            %%
            Before <!-- spans
            lines --> after.
            Code `%%kept%%` and ``<!-- kept -->``.
            ```
            %%kept in a fence%%
            <!-- kept too -->
            ```
            Tail %%unclosed runs to the end
            secret
            ''')
        self.vault.write('site/a.md', note(body=body))
        published = self.export()['site/a.md'].decode()
        self.assertTrue(published.startswith('---\ntitle: A note\npublish: true\n'))
        for secret in ('private aside', 'hidden', 'multi-line private', 'spans', 'secret',
                       'unclosed'):
            self.assertNotIn(secret, published)
        for kept in ('Intro ', ' text ', ' end.', 'Before ', ' after.', '`%%kept%%`',
                     '``<!-- kept -->``', '%%kept in a fence%%', '<!-- kept too -->', 'Tail '):
            self.assertIn(kept, published)

    def snapshot(self, path, text, **override):
        data = {'version': 1, 'publishedAt': '2026-12-14T10:00:00Z', 'text': text}
        data.update(override)
        self.vault.write(path[:-3] + '.published.json', json.dumps(data))

    def test_snapshot_is_exported_instead_of_the_edited_note(self):
        self.vault.write('site/posts/a.md', note('true', 'edited later'))
        self.snapshot('site/posts/a.md', note('true', 'as published'))
        export = self.export()
        self.assertEqual(set(export), {'site/posts/a.md'})
        self.assertIn('as published', export['site/posts/a.md'].decode())
        self.assertNotIn('edited later', export['site/posts/a.md'].decode())

    def test_snapshot_exports_without_publish_key_and_ignores_broken_live_note(self):
        self.vault.write('site/posts/a.md', '---\npublish: true\n{not: yaml\n---\nmid-edit\n')
        self.snapshot('site/posts/a.md', note(None, 'snapshot body'))
        self.vault.write('site/posts/b.md', note(None, 'live b'))
        self.snapshot('site/posts/b.md', note('false', 'snapshot b'))
        export = self.export()
        self.assertEqual(set(export), {'site/posts/a.md', 'site/posts/b.md'})
        self.assertIn('snapshot body', export['site/posts/a.md'].decode())
        self.assertIn('snapshot b', export['site/posts/b.md'].decode())

    def test_snapshot_without_its_note_is_ignored(self):
        self.vault.write('site/posts/kept.md', note('true'))
        self.snapshot('site/posts/gone.md', note('true', 'deleted note'))
        self.assertEqual(set(self.export()), {'site/posts/kept.md'})
        self.assertIn('deleting a note unpublishes it', self.log)

    def test_malformed_snapshot_fails_the_whole_export(self):
        self.vault.write('site/posts/ok.md', note('true'))
        self.vault.write('site/posts/a.md', note('true'))
        bad = {
            'bad json': lambda: self.vault.write('site/posts/a.published.json', '{nope'),
            'not utf-8': lambda: self.vault.write('site/posts/a.published.json', b'\xff\xfe'),
            'version 2': lambda: self.snapshot('site/posts/a.md', note(), version=2),
            'text not a string': lambda: self.vault.write(
                'site/posts/a.published.json',
                json.dumps({'version': 1, 'publishedAt': 'x', 'text': 5})),
            'publishedAt missing': lambda: self.snapshot('site/posts/a.md', note(),
                                                         publishedAt=None),
            'not an object': lambda: self.vault.write('site/posts/a.published.json', '[]'),
            'unparsable frontmatter': lambda: self.snapshot('site/posts/a.md',
                                                            '---\npublish: true\nbody\n'),
        }
        for name, make in bad.items():
            with self.subTest(name):
                make()
                with self.assertRaises(publisher.Incomplete):
                    self.export()
                self.assertIn('site/posts/a.published.json', self.log)

    def test_legacy_published_note_still_exports_and_drafts_do_not(self):
        self.vault.write('site/posts/legacy.md', note('true'))
        self.vault.write('site/posts/draft.md', note('false'))
        self.vault.write('site/posts/unset.md', note(None))
        self.assertEqual(set(self.export()), {'site/posts/legacy.md'})

    def test_snapshot_files_are_never_exported(self):
        self.vault.write('site/posts/a.md', note('true'))
        self.snapshot('site/posts/a.md', note('true'))
        self.snapshot('site/posts/orphan.md', note('true'))
        self.assertFalse([p for p in self.export() if p.endswith('.published.json')])

    def test_comments_are_stripped_from_snapshot_text(self):
        self.vault.write('site/a.md', note('true', 'live'))
        self.snapshot('site/a.md', note('true', 'Keep %%private%% this <!-- hidden --> end'))
        published = self.export()['site/a.md'].decode()
        self.assertIn('Keep  this  end', published)
        self.assertNotIn('private', published)
        self.assertNotIn('hidden', published)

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

    def test_valid_canvas_under_site_is_exported_with_comments_stripped(self):
        self.vault.write('site/pages/edu.canvas', canvas('keep%%secret%%<!-- hidden --> this'))
        self.vault.write('canvases/other.canvas', canvas())
        self.vault.write('site/assets/in-assets.canvas', canvas())
        self.vault.write('site/pages/hello.md', note())
        export = self.export()
        self.assertEqual(set(export), {'site/pages/edu.canvas', 'site/pages/hello.md'})
        data = export['site/pages/edu.canvas']
        self.assertTrue(data.endswith(b'}\n'))
        document = json.loads(data.decode('utf-8'))
        self.assertEqual(document['nodes'][0]['text'], 'keep this')
        self.assertEqual(document['nodes'][1]['file'], 'x.md')
        self.assertIn(b'\n\t"nodes"', data)

    def test_malformed_canvas_fails_the_whole_export(self):
        self.vault.write('site/pages/hello.md', note())
        bad = {
            'not json': '{broken',
            'not utf-8': b'\xff\xfe',
            'missing node id': json.dumps({'nodes': [
                {'type': 'text', 'text': 'x', 'x': 0, 'y': 0, 'width': 1, 'height': 1}]}),
            'unknown edge node': canvas(edges=[{'id': 'e', 'fromNode': 'a', 'toNode': 'zzz'}]),
            'oversized': canvas('x' * publisher.MAX_CANVAS_BYTES),
        }
        for name, content in bad.items():
            with self.subTest(name=name):
                self.vault.write('site/pages/edu.canvas', content)
                with self.assertRaises(publisher.Incomplete):
                    self.export()
                self.assertIn('site/pages/edu.canvas: unreadable or malformed canvas', self.log)

    def test_symlinked_canvas_is_not_exported(self):
        secret = self.vault.write('private/secret.canvas', canvas())
        self.vault.write('site/pages/hello.md', note())
        (self.vault.root / 'site/pages/linked.canvas').symlink_to(secret)
        self.assertEqual(set(self.export()), {'site/pages/hello.md'})
        self.assertIn('skip symlink site/pages/linked.canvas', self.log)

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
            return receiver.accept(str(self.root), keep=3, now=self.stamp, settle=0)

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

    def test_accepts_a_canvas(self):
        self.stage({'site/pages/edu.canvas': canvas().encode()})
        self.accept()
        self.assertEqual((self.root / 'current/site/pages/edu.canvas').read_bytes(),
                         canvas().encode())

    def test_rejects_bad_canvases_and_other_extensions(self):
        self.assertRejected({'site/pages/edu.canvas': b'{broken'})
        self.assertRejected({'site/pages/edu.canvas': b'\xff\xfe'})
        self.assertRejected({'site/pages/edu.canvas': b'[]'})
        self.assertRejected({'site/pages/edu.canvas': json.dumps({'nodes': [{'id': 'a'}]}).encode()})
        for path in ('site/pages/x.json', 'site/x.html', 'site/x.CANVAS'):
            with self.subTest(path=path):
                self.assertRejected({path: canvas().encode()})

    def test_rejects_an_oversized_canvas(self):
        big = canvas('x' * receiver.MAX_CANVAS_BYTES).encode()
        self.assertRejected({'site/pages/edu.canvas': big})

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

    def test_a_fresh_mismatch_is_a_transfer_in_progress_and_a_stale_one_alerts(self):
        listing = publisher.manifest({'site/a.md': b'new', 'site/b.md': b'b'})
        self.stage({'site/a.md': b'old'}, listing)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(receiver.InProgress):
                receiver.accept(str(self.root), settle=300)
            self.assertEqual(receiver.main(['--root', str(self.root)]), 0,
                             'a push still running does not fail the unit')
            with self.assertRaises(receiver.Mismatch):
                receiver.accept(str(self.root), settle=0)
        self.assertFalse(os.path.lexists(self.root / 'current'))
        self.assertEqual(list((self.root / 'snapshots').iterdir()), [])

    def test_policy_matches_the_publisher(self):
        for name in ('ASSET_EXTENSIONS', 'MAX_NOTE_BYTES', 'MAX_CANVAS_BYTES', 'MAX_ASSET_BYTES', 'MAX_SIDECAR_BYTES',
                     'MAX_FILES', 'MAX_TOTAL_BYTES', 'SIDECAR', 'ASSETS', 'SITE'):
            self.assertEqual(getattr(publisher, name), getattr(receiver, name), name)

    def test_canvas_validation_matches_the_publisher(self):
        node = {'id': 'a', 'type': 'text', 'text': 't', 'x': 0, 'y': 0, 'width': 1, 'height': 1}
        samples = [
            {}, {'nodes': [], 'edges': []}, {'nodes': [node]},
            {'nodes': [node], 'edges': [{'id': 'e', 'fromNode': 'a', 'toNode': 'a'}]},
            [], 'x', {'nodes': {}}, {'edges': 'x'}, {'nodes': ['x']},
            {'nodes': [dict(node, x=True)]}, {'nodes': [dict(node, width='1')]},
            {'nodes': [dict(node, id=1)]}, {'nodes': [dict(node, text=None)]},
            {'nodes': [node, node]},
            {'nodes': [node], 'edges': [{'id': 'e', 'fromNode': 'a', 'toNode': 'z'}]},
            {'nodes': [node], 'edges': [{'fromNode': 'a', 'toNode': 'a'}]},
            {'nodes': [dict(node, x=float('nan'))]}, {'nodes': [dict(node, y=float('inf'))]},
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertEqual(publisher.canvas_problem(sample), receiver.canvas_problem(sample))
        self.assertIsNone(publisher.canvas_problem(samples[2]))
        self.assertIsNone(publisher.canvas_problem(samples[0]))
        for sample in samples[4:]:
            self.assertIsNotNone(publisher.canvas_problem(sample))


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

    def publish(self, settle=0):
        with contextlib.redirect_stderr(io.StringIO()):
            return publisher.run(str(self.vault.root), str(self.state), 'site-content@vps',
                                 rsync=str(self.rsync), settle=settle)

    def pushes(self):
        calls = self.root / 'rsync-calls'
        return len(calls.read_text().splitlines()) if calls.exists() else 0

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

    def test_waits_until_site_is_quiet(self):
        self.vault.write('site/hello.md', note())
        self.assertEqual(self.publish(settle=30), 'settling')
        self.assertEqual(self.pushes(), 0)
        self.assertEqual(self.publish(settle=0), 'pushed')

    def test_losing_the_media_index_after_a_push_pushes_nothing(self):
        self.vault.write('site/hello.md', note())
        self.vault.write('site/assets/a.png', b'a')
        self.vault.write('site/assets/media.json', json.dumps(
            {'version': 1, 'files': [{'id': 1, 'file': 'a.png'}]}))
        self.assertEqual(self.publish(), 'pushed')
        self.assertEqual(self.pushes(), 2)
        for broken in (b'{"version": 1, "fil', b'\xff', None):
            with self.subTest(broken=broken):
                if broken is None:
                    (self.vault.root / 'site/assets/media.json').unlink()
                else:
                    self.vault.write('site/assets/media.json', broken)
                with self.assertRaises(publisher.Incomplete):
                    self.publish()
                self.assertEqual(self.pushes(), 2)

    def test_a_note_that_stops_parsing_after_a_push_pushes_nothing(self):
        self.vault.write('site/hello.md', note())
        self.vault.write('site/other.md', note())
        self.assertEqual(self.publish(), 'pushed')
        self.vault.write('site/other.md', '---\npublish: true\ntitle: half: written\n')
        with self.assertRaises(publisher.Incomplete):
            self.publish()
        self.assertEqual(self.pushes(), 2)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(publisher.main([
                '--vault', str(self.vault.root), '--state', str(self.state), '--settle', '0',
                '--dry-run']), 1)


class Backup(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.dumps = self.base / 'backups'
        self.dumps.mkdir()
        self.response = (200, {'total_rows': 1, 'rows': [
            {'id': 'a', 'doc': {'_id': 'a', '_rev': '1-x', 'data': 'note'}}]})
        self.requests = []
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                test.requests.append((self.path, self.headers.get('Authorization')))
                status, body = test.response
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.settings = self.base / 'settings.json'
        self.settings.write_text(json.dumps({
            'couchDB_URI': 'http://127.0.0.1:%d' % server.server_port, 'couchDB_USER': 'nas-mirror',
            'couchDB_PASSWORD': 'pw', 'couchDB_DBNAME': 'secondbrain'}))
        self.day = datetime.datetime(2026, 12, 1, 3, 0, tzinfo=datetime.timezone.utc)

    def backup(self):
        self.day += datetime.timedelta(days=1)
        with contextlib.redirect_stderr(io.StringIO()):
            return backup_couchdb.run(str(self.settings), str(self.dumps), keep=3, now=self.day)

    def test_dumps_every_document_and_keeps_the_newest(self):
        import base64
        import gzip
        names = [self.backup() for _ in range(5)]
        self.assertEqual(sorted(p.name for p in self.dumps.iterdir()), names[-3:])
        with gzip.open(self.dumps / names[-1]) as handle:
            self.assertEqual(json.load(handle)['rows'][0]['doc']['data'], 'note')
        path, authorization = self.requests[0]
        self.assertEqual(path, '/secondbrain/_all_docs?include_docs=true&attachments=true&conflicts=true')
        self.assertEqual(authorization, 'Basic ' + base64.b64encode(b'nas-mirror:pw').decode())

    def test_a_failed_or_empty_dump_keeps_older_dumps(self):
        first = self.backup()
        for response in ((500, {'error': 'boom'}), (200, {'total_rows': 0, 'rows': []})):
            self.response = response
            with self.assertRaises((OSError, ValueError)):
                self.backup()
        self.assertEqual([p.name for p in self.dumps.iterdir()], [first])


if __name__ == '__main__':
    unittest.main()
