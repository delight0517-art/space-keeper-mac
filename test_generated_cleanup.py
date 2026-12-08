import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch
import generated_cleanup as g

class GeneratedCleanupTests(unittest.TestCase):
    def test_inventory_deadline_does_not_stat_remaining_cloud_anchors(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve(); state = home / 'state'; state.mkdir()
            cloud = home / 'slow-cloud-path'
            with patch.object(g, 'HOME', home), patch.object(g, 'STATE', state), \
                    patch.object(g.time, 'monotonic', side_effect=[0, 31]):
                result = g.refresh_inventory([str(cloud)])
            self.assertTrue(result['incomplete'])
            self.assertEqual(result['failedAnchorCount'], 1)
            self.assertEqual(result['failedAnchors'], [str(cloud)])

    def test_inventory_skips_a_timed_out_repository_and_reports_partial_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve(); state = home / 'state'; state.mkdir()
            slow, good = home / 'slow', home / 'good'
            slow.mkdir(); good.mkdir()
            calls = []
            def command(args, timeout=20):
                calls.append(args)
                if args[-1] == '--git-common-dir' and str(slow) in args:
                    raise subprocess.TimeoutExpired(args, timeout)
                if args[-1] == '--git-common-dir':
                    return subprocess.CompletedProcess(args, 0, str(good / '.git') + '\n', '')
                return subprocess.CompletedProcess(args, 0, 'worktree ' + str(good) + '\0', '')
            with patch.object(g, 'HOME', home), patch.object(g, 'STATE', state), \
                    patch.object(g, 'command', side_effect=command), patch.object(g.time, 'monotonic', side_effect=[0, 1, 2]):
                result = g.refresh_inventory([str(slow), str(good)])
            self.assertTrue(result['incomplete'])
            self.assertEqual(result['failedAnchors'], [str(slow)])
            self.assertEqual(result['failedAnchorCount'], 1)
            self.assertEqual(result['items'], [{'path': str(good)}])
            self.assertEqual([call[-1] for call in calls], ['--git-common-dir', '--git-common-dir', '-z'])

    def test_inventory_ignores_an_ordinary_non_git_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve(); state = home / 'state'; state.mkdir()
            anchor = home / 'not-a-repository'; anchor.mkdir()
            def command(args, timeout=20):
                return subprocess.CompletedProcess(args, 128, '', 'not a git repository')
            with patch.object(g, 'HOME', home), patch.object(g, 'STATE', state), \
                    patch.object(g, 'command', side_effect=command):
                result = g.refresh_inventory([str(anchor)])
            self.assertFalse(result['incomplete'])
            self.assertEqual(result['failedAnchors'], [])
            self.assertEqual(result['failedAnchorCount'], 0)

    def test_source_and_replaced_content_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / 'output'
            path.mkdir()
            (path / '.git').mkdir()
            with self.assertRaises(ValueError): g.fingerprint(path)
            (path / '.git').rmdir()
            report = {'created': g.time.time(), 'items': [{'path': str(path), 'identity': g.fingerprint(path)}]}
            (path / 'new-source.txt').write_text('changed')
            with patch.object(g, 'candidates', return_value={path: None}), patch.object(g, 'available'):
                with self.assertRaises(ValueError): g.apply(str(path), report, {'status': 'ok', 'items': []})
            self.assertTrue(path.exists())

    def test_expired_and_unlisted_plan_are_refused(self):
        with self.assertRaises(ValueError): g.apply('/tmp/no-source', {'created': 0}, {'status': 'ok', 'items': []})
        with patch.object(g, 'candidates', return_value={}):
            with self.assertRaises(ValueError): g.apply('/tmp/no-source', {'created': g.time.time(), 'items': []}, {'status': 'ok', 'items': []})

    def test_disposable_fixture_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            state = home / 'state'; state.mkdir()
            path = home / 'generated'; path.mkdir(); (path / 'cache').write_bytes(b'x' * 128)
            report = {'created': g.time.time(), 'items': [{'path': str(path), 'identity': g.fingerprint(path)}]}
            with patch.object(g, 'HOME', home), patch.object(g, 'STATE', state), patch.object(g, 'candidates', return_value={path: None}), patch.object(g, 'available'):
                self.assertEqual(g.apply(str(path), report, {'status': 'ok', 'items': []})['status'], 'deleted')
                self.assertFalse(path.exists())
                self.assertEqual(list((home / 'Desktop/삭제할 파일/SpaceSteward-generated').iterdir()), [])

    def test_clone_location_outside_system_temp_is_refused(self):
        import subprocess
        with patch.object(g, 'command', return_value=subprocess.CompletedProcess([], 0, '/tmp/source/T', '')):
            self.assertEqual(g.clone_candidates(), {})

    def test_open_files_prevent_cleanup(self):
        import subprocess
        def result(args, timeout=20):
            if args[0] == '/usr/sbin/lsof':
                return subprocess.CompletedProcess(args, 0, 'open-file', '')
            return subprocess.CompletedProcess(args, 0, '', '')
        with patch.object(g, 'command', side_effect=result):
            with self.assertRaises(ValueError): g.available(Path('/tmp/example'), None)

    def test_open_task_repo_protects_project_cache_and_unknown_repo_fails_closed(self):
        with self.assertRaisesRegex(ValueError, '미완료 작업의 저장소와 겹쳐'):
            g.available(Path('/workspace/repo/node_modules'), Path('/workspace/repo'), opened=[],
                        tasks={'status': 'ok', 'items': [{'repo': '/workspace/repo'}]})
        with patch.object(g, 'command', return_value=subprocess.CompletedProcess([], 0, '', '')):
            g.available(Path('/workspace/other/node_modules'), Path('/workspace/other'), opened=[],
                        tasks={'status': 'ok', 'items': [{'task': 'windows-task', 'title': 'Windows review', 'repo': ''}]})
        with self.assertRaisesRegex(ValueError, '저장소 경로가 없어'):
            g.available(Path('/workspace/repo/node_modules'), Path('/workspace/repo'), opened=[],
                        tasks={'status': 'ok', 'items': [{'task': 'task-1', 'title': 'repo cleanup pending', 'repo': ''}]})
        with self.assertRaisesRegex(ValueError, '저장소 경로가 없어'):
            g.available(Path('/workspace/repo/node_modules'), Path('/workspace/repo'), opened=[],
                        tasks={'status': 'ok', 'items': [{'repo': ''}]})
        with self.assertRaisesRegex(ValueError, '작업 목록'):
            g.available(Path('/workspace/repo/node_modules'), Path('/workspace/repo'), opened=[],
                        tasks={'status': 'unavailable', 'items': []})

    def test_open_task_repo_is_rechecked_at_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / 'generated'; path.mkdir()
            report = {'created': g.time.time(), 'items': [{'path': str(path), 'identity': g.fingerprint(path)}]}
            with patch.object(g, 'candidates', return_value={path: path.parent}):
                with self.assertRaisesRegex(ValueError, '미완료 작업의 저장소와 겹쳐'):
                    g.apply(str(path), report, {'status': 'ok', 'items': [{'repo': str(path.parent)}]})
            self.assertTrue(path.exists())

    def test_task_owned_mozilla_objdir_is_previewed_as_backup_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve(); state = home / 'state'; state.mkdir()
            root = home / 'appDev/gecko'; root.mkdir(parents=True)
            (root / 'mach').write_text('')
            (root / 'moz.configure').write_text('')
            path = root / 'obj-native'; path.mkdir()
            (path / '.mozconfig.json').write_text('{}')
            (path / 'config.status').write_text('')
            tasks = {'status': 'ok', 'items': [{'repo': str(root), 'task': 'blocked-build'}]}
            def command(args, timeout=20):
                if args[0] == '/usr/bin/du':
                    return subprocess.CompletedProcess(args, 0, '1\t' + str(path), '')
                return subprocess.CompletedProcess(args, 0, '', '')
            with patch.object(g, 'HOME', home), patch.object(g, 'STATE', state), \
                    patch.object(g, 'candidates', return_value={path: root}), \
                    patch.object(g, 'open_files', return_value=[]), \
                    patch.object(g, 'command', side_effect=command):
                report = g.review(tasks)
            self.assertEqual(len(report['items']), 1)
            self.assertTrue(report['items'][0]['backupRequired'])

    def test_task_owned_cleanup_requires_exact_verified_backup(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve(); state = home / 'state'; state.mkdir()
            root = home / 'appDev/gecko'; root.mkdir(parents=True)
            (root / 'mach').write_text('')
            (root / 'moz.configure').write_text('')
            path = root / 'obj-native'; path.mkdir()
            (path / '.mozconfig.json').write_text('{}')
            (path / 'config.status').write_text('')
            identity = g.fingerprint(path)
            row = {'path': str(path), 'identity': identity, 'backupRequired': True}
            report = {'created': g.time.time(), 'items': [row]}
            tasks = {'status': 'ok', 'items': [{'repo': str(root), 'task': 'blocked-build'}]}
            with patch.object(g, 'HOME', home), patch.object(g, 'STATE', state), \
                    patch.object(g, 'candidates', return_value={path: root}), \
                    patch.object(g, 'open_files', return_value=[]), \
                    patch.object(g, 'command', return_value=subprocess.CompletedProcess([], 0, '', '')):
                with self.assertRaisesRegex(ValueError, '검증된 Space Keeper 백업 후에만'):
                    g.apply(str(path), report, tasks)
                receipt = {'remote': 'spacekeeper_backup_file', 'path': 'Space Keeper Backups a/AI cleanup b/obj-native.tar.gz',
                           'sourcePath': str(path), 'sourceIdentity': identity, 'bytes': 1,
                           'sha256': 'a' * 64, 'verified': True}
                (state / 'generated-backups.json').write_text(json.dumps([receipt]))
                self.assertTrue(g.verified_backup_receipt(path, identity, receipt))
                self.assertFalse(g.verified_backup_receipt(path, 'wrong', receipt))
                result = g.apply(str(path), report, tasks, backup_receipt=receipt)
            self.assertEqual(result['status'], 'deleted')
            self.assertFalse(path.exists())

    def test_safety_summary_separates_overlap_from_missing_repo_holds(self):
        tasks = {'status': 'ok', 'items': [{'repo': '/workspace/active'}, {'repo': ''}, {'repo': 'relative'}]}
        preserved = [
            {'reason': '미완료 작업의 저장소와 겹쳐 관련 캐시를 보존합니다.'},
            {'reason': '미완료 작업 기록에 저장소 경로가 없어 관련 캐시를 보존합니다.'},
        ]
        self.assertEqual(g.safety_summary(tasks, preserved),
                         {'openTaskCount': 3, 'missingRepoTaskCount': 2,
                          'overlapPreservedCount': 1, 'missingRepoPreservedCount': 1})

    def test_clone_hardlink_alias_does_not_block_unrelated_entry(self):
        import subprocess
        path = Path('/private/var/folders/example/X/com.google.Chrome.code_sign_clone/code_sign_clone.old')
        with patch.object(g, 'command', return_value=subprocess.CompletedProcess([], 0, '', '')):
            g.available(path, None, opened=['/private/var/folders/example/X/com.google.Chrome.code_sign_clone/code_sign_clone.active/Chrome'])
            with self.assertRaises(ValueError): g.available(path, None, opened=[str(path) + '/Chrome'])

    def test_unrelated_build_does_not_block_idle_repository_cache(self):
        import subprocess
        root = Path('/workspace/idle')
        def result(args, timeout=20):
            if args[0] == '/bin/ps':
                return subprocess.CompletedProcess(args, 0, '123 /usr/bin/gradle\n', '')
            if args[0] == '/usr/sbin/lsof':
                return subprocess.CompletedProcess(args, 0, 'p123\nn/workspace/other\n', '')
            return subprocess.CompletedProcess(args, 0, '', '')
        with patch.object(g, 'command', side_effect=result):
            g.available(root / 'build/app/intermediates', root, opened=[])
            with self.assertRaises(ValueError):
                g.available(Path('/workspace/other/build/app/intermediates'), Path('/workspace/other'), opened=[])

    def test_nested_module_caches_are_found_but_app_bundle_contents_are_not(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve(); root = home / 'repo'; state = home / 'state'; state.mkdir()
            cache = root / 'ios/build/Native/SDKExplicitPrecompiledModules'; cache.mkdir(parents=True)
            app_cache = root / 'ios/build/Runner.app/ModuleCache.noindex'; app_cache.mkdir(parents=True)
            (state / 'worktrees.json').write_text(json.dumps({'items': [{'path': str(root)}]}))
            with patch.object(g, 'HOME', home), patch.object(g, 'STATE', state), patch.object(g, 'clone_candidates', return_value={}):
                paths = g.candidates()
            self.assertIn(cache, paths)
            self.assertNotIn(app_cache, paths)

    def test_mozilla_objdirs_are_candidates_only_beside_checkout_markers(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve(); state = home / 'state'; state.mkdir()
            root = home / 'appDev/gecko'; root.mkdir(parents=True)
            (root / 'mach').write_text('#!/usr/bin/env python3\n')
            (root / 'moz.configure').write_text('')
            objdir = root / 'obj-native'; objdir.mkdir()
            (objdir / '.mozconfig.json').write_text('{}')
            (objdir / 'config.status').write_text('')
            impostor = root / 'obj-user-data'; impostor.mkdir()
            ordinary = root / 'build'; ordinary.mkdir()
            (state / 'candidate-roots.json').write_text(json.dumps({'items': [{'path': str(root)}]}))
            with patch.object(g, 'HOME', home), patch.object(g, 'STATE', state), \
                    patch.object(g, '_discover_repo_outputs', return_value={}), \
                    patch.object(g, 'clone_candidates', return_value={}):
                paths = g.candidates()
            self.assertIn(objdir, paths)
            self.assertNotIn(impostor, paths)
            self.assertNotIn(ordinary, paths)

    def test_objdirs_without_both_mozilla_checkout_markers_are_not_candidates(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve(); state = home / 'state'; state.mkdir()
            root = home / 'appDev/project'; root.mkdir(parents=True)
            (root / 'mach').write_text('')
            objdir = root / 'obj-native'; objdir.mkdir()
            (objdir / '.mozconfig.json').write_text('{}')
            (objdir / 'config.status').write_text('')
            (state / 'candidate-roots.json').write_text(json.dumps({'items': [{'path': str(root)}]}))
            with patch.object(g, 'HOME', home), patch.object(g, 'STATE', state), \
                    patch.object(g, '_discover_repo_outputs', return_value={}), \
                    patch.object(g, 'clone_candidates', return_value={}):
                paths = g.candidates()
            self.assertNotIn(objdir, paths)

    def test_exited_compiler_does_not_block_cleanup_forever(self):
        import subprocess
        def result(args, timeout=20):
            if args[0] == '/bin/ps':
                return subprocess.CompletedProcess(args, 0, '123 /usr/bin/gradle\n', '')
            if args[0] == '/usr/sbin/lsof':
                return subprocess.CompletedProcess(args, 1, '', '')
            return subprocess.CompletedProcess(args, 0, '', '')
        with patch.object(g, 'command', side_effect=result), patch.object(g.os, 'kill', side_effect=ProcessLookupError):
            g.available(Path('/workspace/idle/build/app/intermediates'), Path('/workspace/idle'), opened=[])

    def test_rust_build_preserves_cargo_but_not_gradle_transforms(self):
        import subprocess
        with patch.object(g, 'command', side_effect=lambda args, timeout=20: subprocess.CompletedProcess(args, 0, '123 /usr/bin/cargo\n' if args[0] == '/bin/ps' else '', '')):
            g.available(g.HOME / '.gradle/caches/8.14/transforms', None, opened=[])
            with self.assertRaises(ValueError):
                g.available(g.HOME / '.cargo/registry/cache', None, opened=[])

    def test_global_xcode_discovery_preserves_products_and_archives(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve(); state = home / 'state'; state.mkdir()
            (state / 'worktrees.json').write_text(json.dumps({'items': []}))
            project = home / 'Library/Developer/Xcode/DerivedData/Example'
            cache = project / 'Build/Intermediates.noindex'; cache.mkdir(parents=True)
            products = project / 'Build/Products'; products.mkdir()
            with patch.object(g, 'HOME', home), patch.object(g, 'STATE', state), patch.object(g, 'clone_candidates', return_value={}):
                paths = g.candidates()
            self.assertIn(cache, paths)
            self.assertNotIn(products, paths)

    def test_active_npx_and_npx_cli_preserve_npm_cache_and_repo_node_modules(self):
        npm_cache = g.HOME / '.npm/_cacache'
        cargo_cache = g.HOME / '.cargo/registry/cache'

        # 1) Direct npx executable blocks ~/.npm/_cacache but not ~/.cargo/registry/cache
        def direct_npx(args, timeout=20):
            if args[0] == '/bin/ps' and 'pid=,comm=' in args:
                return subprocess.CompletedProcess(args, 0, '301 /opt/homebrew/bin/npx\n', '')
            return subprocess.CompletedProcess(args, 0, '', '')

        with patch.object(g, 'command', side_effect=direct_npx):
            with self.assertRaisesRegex(ValueError, '공유 캐시'):
                g.available(npm_cache, None, opened=[])
            g.available(cargo_cache, None, opened=[])

        # 2) node invoking npx-cli.js or /bin/npx blocks ~/.npm/_cacache; ordinary node server does not
        for node_args, should_block in (
            ('node /opt/homebrew/lib/node_modules/npm/bin/npx-cli.js -y antigravity-cli', True),
            ('node /opt/homebrew/bin/npx -y antigravity-cli', True),
            ('npx -y antigravity-cli', True),
            ('node /Users/example/app/server.js --port 8899', False),
        ):
            def node_proc(args, timeout=20, current_args=node_args):
                if args[0] == '/bin/ps' and 'pid=,comm=' in args:
                    return subprocess.CompletedProcess(args, 0, '302 /opt/homebrew/bin/node\n', '')
                if args[0] == '/bin/ps' and 'args=' in args:
                    return subprocess.CompletedProcess(args, 0, current_args + '\n', '')
                return subprocess.CompletedProcess(args, 0, '', '')

            with self.subTest(node_args=node_args), patch.object(g, 'command', side_effect=node_proc):
                if should_block:
                    with self.assertRaisesRegex(ValueError, '공유 캐시'):
                        g.available(npm_cache, None, opened=[])
                else:
                    g.available(npm_cache, None, opened=[])

        # 3) Active npx inside an active repo preserves that repo's node_modules but not an idle repo
        def repo_npx(args, timeout=20):
            if args[0] == '/bin/ps' and 'pid=,comm=' in args:
                return subprocess.CompletedProcess(args, 0, '303 /opt/homebrew/bin/npx\n', '')
            if args[0] == '/usr/sbin/lsof':
                return subprocess.CompletedProcess(args, 0, 'p303\nn/workspace/active\n', '')
            return subprocess.CompletedProcess(args, 0, '', '')

        with patch.object(g, 'command', side_effect=repo_npx):
            g.available(Path('/workspace/idle/node_modules'), Path('/workspace/idle'), opened=[])
            with self.assertRaisesRegex(ValueError, '이 저장소의 빌드가 진행 중'):
                g.available(Path('/workspace/active/node_modules'), Path('/workspace/active'), opened=[])

    def test_review_only_paths_refreshes_approved_canonical_paths_and_apply_raises_pre_execution_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            npm_cache = home / '.npm/_cacache'
            other_cache = home / '.cargo/registry/cache'
            unlisted = home / 'unlisted'
            npm_cache.mkdir(parents=True)
            other_cache.mkdir(parents=True)
            unlisted.mkdir(parents=True)
            (npm_cache / 'index-v5').write_bytes(b'a' * 128)
            (other_cache / 'crate').write_bytes(b'b' * 128)
            alias = home / 'npm-alias'
            alias.symlink_to(npm_cache)

            def fake_du(args, timeout=20):
                if args[0] == '/usr/bin/du':
                    return subprocess.CompletedProcess(args, 0, '16\t' + args[-1] + '\n', '')
                return subprocess.CompletedProcess(args, 0, '', '')

            tasks = {'status': 'ok', 'items': []}
            with patch.object(g, 'HOME', home), \
                 patch.object(g, 'open_files', return_value=[]), \
                 patch.object(g, 'candidates', return_value={npm_cache: None, other_cache: None}), \
                 patch.object(g, 'available'), \
                 patch.object(g, 'command', side_effect=fake_du):
                first = g.review(tasks, only_paths=[str(npm_cache), str(alias), str(unlisted)])
                self.assertEqual([row['path'] for row in first['items']], [str(npm_cache)])
                self.assertEqual({row['path'] for row in first['preserved']}, {str(alias), str(unlisted)})

                # Simulate provider-induced 1,658-byte npm metadata mutation
                (npm_cache / 'index-v5-new').write_bytes(b'x' * 1658)
                with self.assertRaises(g.PreExecutionRefusalError):
                    g.apply(str(npm_cache), first, tasks)
                self.assertTrue(npm_cache.exists())

                refreshed = g.review(tasks, only_paths=[str(npm_cache)])
                self.assertEqual([row['path'] for row in refreshed['items']], [str(npm_cache)])
                self.assertNotEqual(refreshed['items'][0]['identity'], first['items'][0]['identity'])
