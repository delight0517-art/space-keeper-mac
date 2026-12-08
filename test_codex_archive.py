import contextlib,json,pathlib,sqlite3,tempfile,unittest
from unittest.mock import patch
import codex_archive

class ArchiveTests(unittest.TestCase):
    def fixture(self,d):
        home=pathlib.Path(d).resolve(); root=home/'.codex/archived_sessions'; root.mkdir(parents=True)
        name='rollout-2026-10-01T00-00-00-00000000-0000-0000-0000-000000000001.jsonl'
        source=root/name; original=(b'{"type":"event_msg","payload":{"message":"fixture only"}}\n'*10000); source.write_bytes(original)
        with contextlib.closing(sqlite3.connect(home/'.codex/state_5.sqlite')) as c, c:
            c.execute('CREATE TABLE threads(id TEXT, archived INT, rollout_path TEXT)')
            c.execute('INSERT INTO threads VALUES(?,?,?)',('00000000-0000-0000-0000-000000000001',1,str(source)))
        return codex_archive.Archive(home),source,original

    def test_prepare_requires_no_content_loss_and_activation_requires_optin(self):
        with tempfile.TemporaryDirectory() as d,patch('verified_recovery.unused'):
            a,source,original=self.fixture(d); status=a.prepare()
            self.assertEqual(source.read_bytes(),original)
            self.assertLess(status['projectedAllocatedBytes'],status['quarterTargetBytes'])
            with self.assertRaises(ValueError): a.activate()
            self.assertTrue(source.exists())
            status=a.activate(True); self.assertTrue(status['quarterMet']); self.assertFalse(source.exists())
            result=a.restore(source.name); self.assertTrue(result['warmProtected']); self.assertEqual(source.read_bytes(),original)
            a.prepare(); self.assertEqual(a.read()['items'][source.name]['status'],'restored')

    def test_changed_source_and_corrupted_archive_preserve_original(self):
        with tempfile.TemporaryDirectory() as d,patch('verified_recovery.unused'):
            a,source,original=self.fixture(d); a.prepare(); source.write_bytes(original+b'new')
            with self.assertRaises(ValueError): a.activate(True)
            self.assertTrue(source.exists())
        with tempfile.TemporaryDirectory() as d,patch('verified_recovery.unused'):
            a,source,original=self.fixture(d); a.prepare(); item=a.read()['items'][source.name]; pathlib.Path(item['packed']).write_bytes(b'corrupt')
            with self.assertRaises(ValueError): a.activate(True)
            self.assertEqual(source.read_bytes(),original)

    def test_published_archive_is_recoverable_after_interruption(self):
        with tempfile.TemporaryDirectory() as d,patch('verified_recovery.unused'):
            a,source,original=self.fixture(d); a.prepare(); m=a.read(); item=m['items'][source.name]
            packed=pathlib.Path(item['packed']); published=a.root/(source.name+'.zst'); packed.replace(published)
            item.update(status='archive-published',packed=str(published)); codex_archive.atomic(a.manifest,m)
            a.activate(True); self.assertFalse(source.exists()); a.restore(source.name); self.assertEqual(source.read_bytes(),original)

    def test_active_thread_is_never_compacted(self):
        with tempfile.TemporaryDirectory() as d,patch('verified_recovery.unused'):
            a,source,original=self.fixture(d)
            with contextlib.closing(sqlite3.connect(a.database)) as c, c: c.execute('UPDATE threads SET archived=0')
            self.assertEqual(a.prepare()['items'],[]); self.assertEqual(source.read_bytes(),original)

    def test_restore_rejects_path_traversal_and_existing_original(self):
        with tempfile.TemporaryDirectory() as d,patch('verified_recovery.unused'):
            a,source,original=self.fixture(d); a.prepare(); a.activate(True)
            with self.assertRaises(ValueError): a.restore('../escape')
            source.write_bytes(b'user change')
            with self.assertRaises(ValueError): a.restore(source.name)
            self.assertEqual(source.read_bytes(),b'user change')
