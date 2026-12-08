import tempfile
import unittest
from pathlib import Path
import space_watchdog


class SpaceWatchdogTests(unittest.TestCase):
    def test_anomaly_thresholds_with_mocked_measure(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / 'state'
            buckets = [
                {'id': 'emptied', 'label': '4VPN Diagnostics', 'path': '/tmp/fake-emptied', 'emptiedBaseline': True},
                {'id': 'surge', 'label': 'QEMUWorkspaces', 'path': '/tmp/fake-surge', 'emptiedBaseline': False},
            ]
            sizes = {'/tmp/fake-emptied': 10 * 1024 * 1024, '/tmp/fake-surge': 100 * 1024 * 1024}
            orig = space_watchdog.measure_bytes
            space_watchdog.measure_bytes = lambda p, timeout=8: sizes.get(str(p), 0)
            try:
                space_watchdog.record_emptied(state_dir, '/tmp/fake-emptied', label='4VPN Diagnostics', measured_bytes=10 * 1024 * 1024)
                first = space_watchdog.observe(state_dir, buckets=buckets)
                self.assertEqual(first['status'], 'ok')

                # Regrow emptied path by +600 MiB and surge other path by +1.2 GiB
                sizes['/tmp/fake-emptied'] = 610 * 1024 * 1024
                sizes['/tmp/fake-surge'] = 1324 * 1024 * 1024
                second = space_watchdog.observe(state_dir, buckets=buckets)
                self.assertEqual(second['status'], 'anomaly')
                self.assertEqual(second['anomalyCount'], 2)
                labels = {row['label']: row['severity'] for row in second['anomalies']}
                self.assertEqual(labels['4VPN Diagnostics'], 'critical')
                self.assertEqual(labels['QEMUWorkspaces'], 'critical')
            finally:
                space_watchdog.measure_bytes = orig


if __name__ == '__main__':
    unittest.main()
