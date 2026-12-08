import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import recovery_scan as r


class RecoveryTests(unittest.TestCase):
    def test_drive_provider_scan_stops_at_budget_and_marks_partial_result_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drive_root = root / 'GoogleDrive-test' / 'My Drive'
            first, second = drive_root / 'Backup One', drive_root / 'Backup Two'
            first.mkdir(parents=True)
            second.mkdir()
            clock = {'now': 10.0}

            def inspect(path):
                clock['now'] += r.DRIVE_SCAN_BUDGET_SECONDS + 1
                return {'ok': True}

            with patch.object(r, '_cloud_storage_root', return_value=root), \
                    patch.object(r, 'allocated', return_value=1024), \
                    patch.object(r, '_capture_drive_target_snapshot', return_value={'boundedComplete': True}), \
                    patch.object(r, 'inspect_drive_provider_item', side_effect=inspect), \
                    patch.object(r.time, 'monotonic', side_effect=lambda: clock['now']):
                items, incomplete = r.collect_drive_candidates()

        self.assertEqual(len(items), 1)
        self.assertTrue(incomplete)

    def test_provider_bridge_timeout_is_not_reported_as_complete_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / 'GoogleDrive-test' / 'My Drive' / 'Backup One'
            folder.mkdir(parents=True)
            with patch.object(r, '_cloud_storage_root', return_value=root), \
                    patch.object(r, 'allocated', return_value=1024), \
                    patch.object(r, '_capture_drive_target_snapshot', return_value={'boundedComplete': True}), \
                    patch.object(r, 'inspect_drive_provider_item', return_value={
                        'ok': False, 'errorCode': 'provider_bridge_timeout'
                    }):
                items, incomplete = r.collect_drive_candidates()

        self.assertEqual(len(items), 1)
        self.assertTrue(incomplete)
        self.assertFalse(items[0]['provider']['evictable'])

    def test_interrupted_drive_mount_scan_keeps_local_inventory_and_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / 'Library/CloudStorage/GoogleDrive-test/My Drive'
            root.mkdir(parents=True)
            original_iterdir = Path.iterdir
            def iterdir(path):
                if path == root:
                    raise InterruptedError('mount refreshed')
                return original_iterdir(path)
            with patch.object(r, 'HOME', home), patch.object(r, 'inventory', return_value=({}, {})), \
                    patch.object(Path, 'iterdir', iterdir):
                result = r.scan(refresh=True)
        self.assertEqual(result['devices'], [])
        self.assertEqual(result['drive'], [])
        self.assertTrue(result['incomplete'])

    def test_cached_scan_does_not_repeat_inventory(self):
        prior={'scannedAt':time.time(),'devices':[]}
        with patch.object(r,'collect') as collect:
            self.assertTrue(r.scan(prior)['reused']);collect.assert_not_called()

    def test_refresh_records_growth_without_reading_file_contents(self):
        with patch.object(r,'collect',return_value={'drive':[{'path':'backup','bytes':2*r.GIB}],'devices':[],'runtimes':[]}):
            result=r.scan({'drive':[{'path':'backup','bytes':r.GIB}]},refresh=True)
        self.assertEqual(result['growth'][0]['bytes'],r.GIB)

    def test_confirmation_expiry_and_unknown_ids_block_deletion(self):
        with patch.object(r,'command') as command:
            for plan,confirmed in [({},False),({'scannedAt':0},True),({'scannedAt':time.time(),'devices':[]},True)]:
                with self.assertRaises(ValueError):r.retire('id','device',plan,confirmed)
            command.assert_not_called()

    def test_running_or_changed_device_is_preserved(self):
        plan={'scannedAt':time.time(),'devices':[{'id':'id','name':'QA'}]}
        with patch.object(r,'inventory',return_value=({'runtime':[{'udid':'id','name':'QA','state':'Booted'}]},{})),patch.object(r,'resources_idle'):
            with self.assertRaises(ValueError):r.retire('id','device',plan,True)

    def test_runtime_preserved_while_any_device_exists(self):
        plan={'scannedAt':time.time(),'runtimes':[{'id':'runtime','name':'iOS','version':'26'}]}
        with patch.object(r,'inventory',return_value=({'ios':[{'udid':'keep'}]},{'runtime':{'version':'26','deletable':True}})),patch.object(r,'resources_idle'):
            with self.assertRaises(ValueError):r.retire('runtime','runtime',plan,True)

    def test_runtime_delete_rechecks_absence_and_records_actual_space(self):
        plan={'scannedAt':time.time(),'runtimes':[{'id':'runtime','name':'iOS','version':'26'}]}
        with tempfile.TemporaryDirectory() as tmp,patch.object(r,'STATE',Path(tmp)),patch.object(r,'resources_idle'),patch.object(r,'inventory',side_effect=[({}, {'runtime':{'version':'26','deletable':True}}),({}, {'runtime':{'version':'26','deletable':True}}),({}, {})]),patch.object(r,'command',return_value=type('Result',(),{'returncode':0,'stderr':''})()):
            result=r.retire('runtime','runtime',plan,True)
            self.assertTrue(result['verifiedAbsent'])
            self.assertTrue((Path(tmp)/'recovery-actions.jsonl').exists())

    def test_invalid_build_budget_never_runs_a_command(self):
        with patch.object(r,'command') as command:
            for number in [0,-1,float('nan'),float('inf'),1025]:
                with self.assertRaises(ValueError):r.build_check(number)
            command.assert_not_called()

    def test_failed_capacity_check_is_not_reported_as_passed(self):
        result=type('Result',(),{'returncode':1,'stdout':'{"ok":false,"freeGiB":21}'})()
        with patch.object(r,'command',return_value=result):
            self.assertFalse(r.build_check(4)['passed'])

    def test_open_device_files_block_deletion(self):
        plan={'scannedAt':time.time(),'devices':[{'id':'id','name':'QA'}]}
        groups={'ios':[{'udid':'id','name':'QA','state':'Shutdown'}]}
        with tempfile.TemporaryDirectory() as tmp,patch.object(r,'DEVICE_ROOT',Path(tmp)),patch.object(r,'STATE',Path(tmp)/'state'),patch.object(r,'inventory',return_value=(groups,{})),patch.object(r,'resources_idle'),patch('generated_cleanup.open_files',return_value=[str(Path(tmp)/'id/data/live')]),patch.object(r,'command') as command:
            device=Path(tmp)/'id';device.mkdir();(device/'device.plist').write_text('fixture')
            with self.assertRaisesRegex(ValueError,'사용 중'):r.retire('id','device',plan,True)
            command.assert_not_called()
            self.assertTrue(device.exists())

    def test_device_booted_after_handle_check_is_preserved(self):
        plan={'scannedAt':time.time(),'devices':[{'id':'id','name':'QA'}]}
        initial={'ios':[{'udid':'id','name':'QA','state':'Shutdown'}]}
        booted={'ios':[{'udid':'id','name':'QA','state':'Booted'}]}
        with tempfile.TemporaryDirectory() as tmp,patch.object(r,'DEVICE_ROOT',Path(tmp)),patch.object(r,'STATE',Path(tmp)/'state'),patch.object(r,'inventory',side_effect=[(initial,{}),(booted,{})]),patch.object(r,'resources_idle'),patch('generated_cleanup.open_files',return_value=[]),patch.object(r,'command') as command:
            device=Path(tmp)/'id';device.mkdir();(device/'device.plist').write_text('fixture')
            with self.assertRaisesRegex(ValueError,'직전'):r.retire('id','device',plan,True)
            command.assert_not_called()


if __name__=='__main__':unittest.main()
