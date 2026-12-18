"""Tests for server.py: python3 -m unittest test_server (from this folder)."""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import server

TOKEN = 'x' * 40


class VaultTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = self.dir.name
        self.vault = server.Vault(self.root)
        self.put('daily/2026-12-14.md', '- [ ] Workout\n- [x] Groceries\n')
        self.put('notes/Ana.md', '#person\nMet at FEUP. Likes climbing.\n')
        self.put('inbox/Ideas.md', '- Fully agentic OS\n')
        self.put('.obsidian/app.json', '{}')

    def tearDown(self):
        self.dir.cleanup()

    def put(self, rel, text):
        full = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write(text)

    def get(self, rel):
        with open(os.path.join(self.root, rel)) as f:
            return f.read()

    def call(self, name, **args):
        out = server.handle(self.vault, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                         'params': {'name': name, 'arguments': args}})
        return out['result']

    def test_reads_stay_inside_the_vault(self):
        os.symlink('/etc', os.path.join(self.root, 'notes', 'etc'))
        for path in ('../secret.md', '/etc/passwd', '.obsidian/app.json', 'notes/../../x.md', 'notes/etc/hosts'):
            self.assertTrue(self.call('read_note', path=path)['isError'], path)
        self.assertIn('climbing', self.call('read_note', path='notes/Ana.md')['structuredContent']['text'])

    def test_search_matches_all_words_and_skips_hidden_files(self):
        hits = self.call('search_notes', query='likes FEUP')['structuredContent']
        self.assertEqual([r['path'] for r in hits['results']], ['notes/Ana.md'])
        self.assertEqual(self.call('search_notes', query='{}')['structuredContent']['total'], 0)

    def test_daily_notes_in_a_range(self):
        out = self.call('read_daily_notes', start='2026-12-13', end='2026-12-15')['structuredContent']
        self.assertEqual([n['date'] for n in out['notes']], ['2026-12-14'])

    def test_inbox_appends_to_an_inbox_note_and_creates_new_ones(self):
        self.call('add_to_inbox', text='- Paper notebook OS', note='Ideas')
        self.assertEqual(self.get('inbox/Ideas.md'), '- Fully agentic OS\n- Paper notebook OS\n')
        made = self.call('add_to_inbox', text='Call the bank about the card.\nbefore Friday')['structuredContent']
        self.assertEqual(made['path'], 'inbox/Call the bank about the card.md')
        again = self.call('add_to_inbox', text='Call the bank about the card.')['structuredContent']
        self.assertNotEqual(again['path'], made['path'])
        self.assertEqual(self.get(made['path']), 'Call the bank about the card.\nbefore Friday\n')

    def test_quarters_read_and_add_goal(self):
        self.put('quarters/2027-Q1.md', '- [x] Muscle up\n- [ ] Handstand\n')
        yr = self.call('read_quarters', year=2027)['structuredContent']
        self.assertEqual(yr['year'], 2027)
        self.assertEqual(len(yr['quarters']), 4)
        self.assertEqual((yr['quarters'][0]['done'], yr['quarters'][0]['total']), (1, 2))
        self.assertFalse(yr['quarters'][1]['exists'])

        # Creates a missing quarter note and formats as a task.
        made = self.call('add_quarter_goal', year=2027, quarter=2, goal='Reach 2k stars on OpenPost')['structuredContent']
        self.assertEqual(made['path'], 'quarters/2027-Q2.md')
        self.assertTrue(made['created'])
        self.assertEqual(self.get('quarters/2027-Q2.md'), '- [ ] Reach 2k stars on OpenPost\n')

        # Appends cleanly and skips case-insensitive duplicates.
        dup = self.call('add_quarter_goal', year=2027, quarter=2, goal='- [ ] reach 2k stars on openpost')['structuredContent']
        self.assertTrue(dup['already_present'])
        self.assertEqual(self.get('quarters/2027-Q2.md'), '- [ ] Reach 2k stars on OpenPost\n')

        more = self.call('add_quarter_goal', year=2027, quarter=2, goal='Run a half marathon')['structuredContent']
        self.assertTrue(more['appended'])
        self.assertEqual(self.get('quarters/2027-Q2.md'), '- [ ] Reach 2k stars on OpenPost\n- [ ] Run a half marathon\n')

        self.assertTrue(self.call('add_quarter_goal', year=2027, quarter=5, goal='nope')['isError'])

    def test_add_daily_entry_and_focus(self):
        # Appends to existing daily note and tags #focus when requested.
        added = self.call('add_daily_entry', date='2026-12-14', text='Ship release', focus=True)['structuredContent']
        self.assertTrue(added['appended'])
        self.assertEqual(added['entry'], '- [ ] Ship release #focus')
        self.assertIn('- [ ] Ship release #focus\n', self.get('daily/2026-12-14.md'))

        # Deduplicates ignoring checkbox state.
        dup = self.call('add_daily_entry', date='2026-12-14', text='Groceries')['structuredContent']
        self.assertTrue(dup['already_present'])

        # Creates missing daily note as plain line when task=False.
        note = self.call('add_daily_entry', date='2026-12-20', text='Dinner with Ana', task=False)['structuredContent']
        self.assertTrue(note['created'])
        self.assertEqual(self.get('daily/2026-12-20.md'), 'Dinner with Ana\n')

    def test_inbox_cannot_reach_outside_the_inbox(self):
        self.assertTrue(self.call('add_to_inbox', text='x', note='../notes/Ana')['isError'])
        self.assertEqual(self.get('notes/Ana.md'), '#person\nMet at FEUP. Likes climbing.\n')

    def test_replace_changes_one_exact_passage(self):
        self.call('replace_in_note', path='notes/Ana.md', old_text='climbing', new_text='bouldering')
        self.assertEqual(self.get('notes/Ana.md'), '#person\nMet at FEUP. Likes bouldering.\n')
        self.assertTrue(self.call('replace_in_note', path='notes/Ana.md', old_text='nowhere', new_text='x')['isError'])

    def test_replace_refuses_to_rewrite_most_of_a_long_note(self):
        body = 'line of my own words\n' * 40
        self.put('notes/Long.md', body)
        out = self.call('replace_in_note', path='notes/Long.md', old_text=body[:-21], new_text='summary')
        self.assertTrue(out['isError'])
        self.assertEqual(self.get('notes/Long.md'), body)

    def test_create_never_overwrites_and_only_writes_markdown(self):
        self.assertTrue(self.call('create_note', path='notes/Ana.md', text='gone')['isError'])
        self.assertTrue(self.call('create_note', path='.obsidian/x.md', text='x')['isError'])
        self.assertTrue(self.call('create_note', path='notes/x.json', text='x')['isError'])
        self.call('create_note', path='notes/Porto trip.md', text='#trip')
        self.assertEqual(self.get('notes/Porto trip.md'), '#trip\n')

    def test_editing_tools_are_marked_for_confirmation(self):
        tools = {t['name']: t for t in server.handle(self.vault, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})['result']['tools']}
        for name in ('add_quarter_goal', 'add_daily_entry', 'append_to_note', 'replace_in_note', 'create_note'):
            self.assertTrue(tools[name]['annotations']['destructiveHint'], name)
        self.assertFalse(tools['add_to_inbox']['annotations']['destructiveHint'])
        self.assertNotIn('delete', ' '.join(tools))


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(cls.dir.name, 'notes'))
        with open(os.path.join(cls.dir.name, 'notes', 'A.md'), 'w') as f:
            f.write('hello\n')
        cls.httpd = ThreadingHTTPServer(('127.0.0.1', 0), server.make_handler(server.Vault(cls.dir.name), TOKEN))
        cls.base = 'http://127.0.0.1:%d' % cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.dir.cleanup()

    def post(self, path, message, headers=None):
        req = urllib.request.Request(self.base + path, json.dumps(message).encode(),
                                     {'Content-Type': 'application/json', **(headers or {})})
        try:
            with urllib.request.urlopen(req) as r:
                body = r.read()
                return r.status, json.loads(body) if body else None
        except urllib.error.HTTPError as e:
            return e.code, None

    def test_token_in_path_or_header(self):
        init = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}}
        status, body = self.post('/%s/mcp' % TOKEN, init)
        self.assertEqual(status, 200)
        self.assertEqual(body['result']['protocolVersion'], '2025-06-18')
        self.assertEqual(self.post('/mcp', init, {'Authorization': 'Bearer ' + TOKEN})[0], 200)
        self.assertEqual(self.post('/%s/mcp' % ('y' * 40), init)[0], 401)
        self.assertEqual(self.post('/mcp', init)[0], 401)
        self.assertEqual(self.post('/other', init)[0], 404)

    def test_notification_gets_202(self):
        status, _ = self.post('/%s/mcp' % TOKEN, {'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        self.assertEqual(status, 202)


if __name__ == '__main__':
    unittest.main()
