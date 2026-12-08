"""Read-only inventory of top-level installed macOS applications."""
import datetime
import hashlib
import json
import os
import plistlib
import stat
import time
from pathlib import Path, PurePosixPath
import subprocess
from concurrent.futures import ThreadPoolExecutor
from xml.parsers import expat


# Space Keeper-signed apps retain their existing review path. Other signing
# teams require a valid, team-matched uninstall contract embedded in the app.
TRUSTED_DEVELOPER_TEAM_ID = 'V3J8MR637G'
SPACE_KEEPER_OWNERSHIP_EVIDENCE = 'verified-space-keeper-developer-team'
APP_CONTRACT_OWNERSHIP_EVIDENCE = 'verified-app-signed-uninstall-contract'
UNVERIFIED_OWNERSHIP_EVIDENCE = 'signature-unverified-or-no-app-contract'
UNINSTALL_CONTRACT_RELATIVE_PATH = PurePosixPath('Contents/Resources/SpaceKeeper/UninstallContract.json')
MAX_UNINSTALL_CONTRACT_BYTES = 32 * 1024
MAX_UNINSTALL_COMPONENTS = 32
MAX_REVIEWED_APPS = 500


def _sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _date(value):
    value = value.strip()
    if not value or value in ("(null)", "null"):
        return None
    try:
        # mdls emits a local timestamp without a timezone.
        try:
            parsed = datetime.datetime.fromisoformat(value.replace(" ", "T", 1))
        except ValueError:
            parsed = datetime.datetime.strptime(value, "%Y-%m-%d %H:%M:%S %z")
        return parsed.astimezone().isoformat()
    except ValueError:
        return None


def _verified_team_id(path):
    """Return a team ID only when the bundle's complete signature verifies."""
    try:
        verified = subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(path)],
                                  capture_output=True, text=True, timeout=15)
        if verified.returncode != 0:
            return None
        details = subprocess.run(['/usr/bin/codesign', '-dv', '--verbose=4', str(path)],
                                 capture_output=True, text=True, timeout=10)
        if details.returncode != 0:
            return None
        output = details.stdout + '\n' + details.stderr
        for line in output.splitlines():
            if line.startswith('TeamIdentifier='):
                value = line.partition('=')[2].strip()
                return value if value and value != 'not set' else None
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None


def _uninstall_contract(app_path, bundle_id, team_id):
    """Read an app-signed declaration of owned resources; never performs removal."""
    app_path = Path(app_path)
    contract_path = app_path.joinpath(*UNINSTALL_CONTRACT_RELATIVE_PATH.parts)
    missing = {'status': 'missing', 'componentCount': 0, 'components': [], 'digest': None}
    if not contract_path.exists() and not contract_path.is_symlink():
        return missing
    try:
        app_root = app_path.resolve(strict=True)
        if app_path.is_symlink() or contract_path.is_symlink() or not contract_path.is_file():
            raise ValueError('unsafe-file')
        resolved = contract_path.resolve(strict=True)
        if not resolved.is_relative_to(app_root):
            raise ValueError('outside-app-bundle')
        stat = contract_path.lstat()
        if stat.st_size > MAX_UNINSTALL_CONTRACT_BYTES:
            raise ValueError('too-large')
        raw = contract_path.read_bytes()
        if len(raw) > MAX_UNINSTALL_CONTRACT_BYTES:
            raise ValueError('too-large')
        document = json.loads(raw)
        if not isinstance(document, dict) or set(document) != {'schemaVersion', 'bundleId', 'teamId', 'components'}:
            raise ValueError('invalid-schema')
        if (document.get('schemaVersion') != 1 or not bundle_id or not team_id
                or document.get('bundleId') != bundle_id or document.get('teamId') != team_id):
            raise ValueError('identity-mismatch')
        components = document.get('components')
        if not isinstance(components, list) or len(components) > MAX_UNINSTALL_COMPONENTS:
            raise ValueError('invalid-components')
        normalized = []
        seen = set()
        for component in components:
            if (not isinstance(component, dict)
                    or set(component) not in ({'kind', 'identifier', 'path', 'cleanupPolicy'},
                                               {'kind', 'identifier', 'path', 'cleanupPolicy', 'sha256'})):
                raise ValueError('invalid-component')
            kind, identifier, path_value, policy = (component.get('kind'), component.get('identifier'),
                                                      component.get('path'), component.get('cleanupPolicy'))
            if (not all(isinstance(value, str) and value and not any(ord(ch) < 32 for ch in value)
                        for value in (kind, identifier, policy))):
                raise ValueError('invalid-component')
            if '/' in identifier or '\\' in identifier or identifier in ('.', '..'):
                raise ValueError('invalid-identifier')
            if not isinstance(path_value, str) or '\\' in path_value or '\x00' in path_value:
                raise ValueError('invalid-path')
            relative = PurePosixPath(path_value)
            if relative.is_absolute() or relative.as_posix() != path_value or any(
                    part in ('', '.', '..') for part in relative.parts):
                raise ValueError('invalid-path')
            if kind == 'launchAgent':
                valid = (identifier.startswith(bundle_id + '.')
                         and path_value == f'Library/LaunchAgents/{identifier}.plist'
                         and policy in ('review-only', 'quarantine-on-remove'))
            elif kind == 'helper':
                valid = (identifier.startswith(bundle_id + '.')
                         and path_value.startswith(f'Library/Application Support/{bundle_id}/Helpers/')
                         and len(relative.parts) >= 5
                         and policy in ('review-only', 'quarantine-on-remove')
                         and (policy == 'review-only' and 'sha256' not in component
                              or set(component) == {'kind', 'identifier', 'path', 'cleanupPolicy', 'sha256'}
                              and isinstance(component.get('sha256'), str)
                              and len(component['sha256']) == 64
                              and all(ch in '0123456789abcdef' for ch in component['sha256'])))
            elif kind == 'systemExtension':
                valid = (identifier.startswith(bundle_id + '.')
                         and path_value == f'SystemExtensions/{identifier}'
                         and policy == 'os-managed-review-only')
            elif kind == 'userData':
                roots = (f'Library/Application Support/{bundle_id}', f'Library/Caches/{bundle_id}',
                         f'Library/Logs/{bundle_id}')
                preference = path_value == f'Library/Preferences/{bundle_id}.plist'
                space_keeper_legacy_state = (bundle_id == 'com.rogan.spacesteward'
                                             and path_value == 'Library/Application Support/SpaceSteward')
                valid = ((preference or space_keeper_legacy_state
                          or any(path_value == root or path_value.startswith(root + '/') for root in roots))
                         and policy in ('preserve', 'delete-after-confirmation'))
            else:
                valid = False
            if not valid:
                raise ValueError('unsupported-or-unscoped-component')
            key = (kind, identifier, path_value)
            if key in seen:
                raise ValueError('duplicate-component')
            seen.add(key)
            normalized_component = {'kind': kind, 'identifier': identifier,
                                    'path': path_value, 'cleanupPolicy': policy}
            if kind == 'helper' and 'sha256' in component:
                normalized_component['sha256'] = component['sha256']
            normalized.append(normalized_component)
        digest = hashlib.sha256(raw).hexdigest()
        return {'status': 'valid-declaration', 'teamId': team_id, 'componentCount': len(normalized),
                'components': normalized, 'digest': digest,
                'evidence': 'code-signed-app-resource; declaration is not independently verified'}
    except (OSError, ValueError, TypeError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc) in {
            'unsafe-file', 'outside-app-bundle', 'too-large', 'invalid-schema', 'identity-mismatch',
            'invalid-components', 'invalid-component', 'invalid-identifier', 'invalid-path',
            'unsupported-or-unscoped-component', 'duplicate-component'} else 'unreadable-or-invalid'
        return {'status': 'invalid', 'componentCount': 0, 'components': [], 'digest': None,
                'reason': reason}


def _launch_agent_runtime_status(components, home):
    """Read plist presence and current-user launchd state for declared labels only."""
    agents = [item for item in components if item.get('kind') == 'launchAgent']
    if not agents:
        return {}
    labels = {item['identifier'] for item in agents}
    try:
        result = subprocess.run(['/bin/launchctl', 'list'], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        result = None
    launchd_available = result is not None and result.returncode == 0
    loaded = {}
    if launchd_available:
        for line in result.stdout.splitlines():
            fields = line.split(None, 2)
            if len(fields) != 3 or fields[2] not in labels:
                continue
            loaded[fields[2]] = int(fields[0]) if fields[0].isdigit() else None

    home = Path(home)
    statuses = {}
    for label in labels:
        plist_path = home / 'Library' / 'LaunchAgents' / f'{label}.plist'
        plist_status = 'valid'
        try:
            if os.path.lexists(plist_path) and (plist_path.is_symlink() or not plist_path.is_file()):
                plist_status = 'unverified'
            elif not os.path.lexists(plist_path):
                plist_status = 'missing'
            else:
                resolved_home = home.resolve(strict=True)
                if not plist_path.resolve(strict=True).is_relative_to(resolved_home):
                    plist_status = 'unverified'
                elif plist_path.stat().st_size > 128 * 1024:
                    plist_status = 'unverified'
                else:
                    with plist_path.open('rb') as source:
                        plist = plistlib.load(source)
                    if not isinstance(plist, dict) or plist.get('Label') != label:
                        plist_status = 'unverified'
        except (OSError, ValueError, plistlib.InvalidFileException, expat.ExpatError):
            plist_status = 'unverified'

        pid = loaded.get(label)
        if not launchd_available:
            state = 'launchd-unavailable'
        elif label in loaded:
            state = 'loaded' if plist_status == 'valid' else 'stale-loaded'
        elif plist_status == 'missing':
            state = 'plist-missing'
        elif plist_status == 'unverified':
            state = 'plist-unverified'
        else:
            state = 'not-loaded'
        statuses[label] = {'status': state, 'plistStatus': plist_status, 'pid': pid}
    return statuses


def _has_reviewable_app_signature(row):
    evidence = row.get('ownershipEvidence')
    if evidence == SPACE_KEEPER_OWNERSHIP_EVIDENCE:
        return True
    contract = row.get('uninstallContract', {})
    return (evidence == APP_CONTRACT_OWNERSHIP_EVIDENCE
            and contract.get('status') == 'valid-declaration'
            and contract.get('teamId') == row.get('developerTeamId')
            and bool(row.get('developerTeamId')))


def _read_running_process_snapshot():
    try:
        result = subprocess.run(['/bin/ps', '-axo', 'pid=,comm='], capture_output=True,
                                text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    processes = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) == 2 and fields[0].isdigit() and fields[1].startswith('/'):
            pid, path = int(fields[0]), fields[1]
        elif len(fields) == 1 and fields[0].startswith('/'):
            # Keep path-only process output fail-closed for older ps variants
            # and test doubles; precise UI details are omitted without a PID.
            pid, path = None, fields[0]
        else:
            continue
        processes.append({'pid': pid, 'path': os.path.realpath(path),
                          'executable': Path(path).name})
    return processes


def _read_running_process_paths():
    snapshot = _read_running_process_snapshot()
    return None if snapshot is None else {process['path'] for process in snapshot}


def _running_process_details(snapshot, app_path, executable):
    """Return minimal local evidence for processes that keep this app in use."""
    if snapshot is None:
        return None
    matches = [
        {'pid': process['pid'], 'executable': process['executable']}
        for process in snapshot
        if process['path'] == os.path.realpath(executable)
        or _process_is_inside_bundle(process['path'], app_path)
    ]
    return sorted(matches, key=lambda item: item['pid'])


def _process_is_inside_bundle(process_path, app_path):
    process = os.path.realpath(process_path)
    bundle = os.path.realpath(app_path)
    try:
        return os.path.commonpath((process, bundle)) == bundle
    except ValueError:
        return False


def inventory(home=None, roots=None):
    home = Path(home or Path.home())
    roots = [Path(p) for p in (roots or [Path('/Applications'), home / 'Applications'])]
    process_snapshot = _read_running_process_snapshot()
    running_paths = None if process_snapshot is None else {process['path'] for process in process_snapshot}
    apps, seen = [], set()
    for root in roots:
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for app in entries:
            if app.suffix != '.app' or app.is_symlink() or not app.is_dir():
                continue
            real = os.path.realpath(app)
            if real in seen:
                continue
            seen.add(real)
            info = app / 'Contents/Info.plist'
            try:
                with info.open('rb') as source:
                    plist = plistlib.load(source)
                if not isinstance(plist, dict):
                    continue
                bundle = plist.get('CFBundleIdentifier', '')
                executable_name = plist.get('CFBundleExecutable', '')
                if not isinstance(bundle, str) or not isinstance(executable_name, str):
                    continue
                exe = app / 'Contents/MacOS' / executable_name
                st = app.stat()
                identity = bundle or real
                selection_id = hashlib.sha256((identity + '\0' + real).encode()).hexdigest()
                apps.append({
                    'id': identity,
                    'selectionId': selection_id,
                    'name': app.stem,
                    'bundleId': bundle or None,
                    'location': 'Mac Applications' if root == Path('/Applications') else 'User Applications',
                    'version': plist.get('CFBundleShortVersionString'),
                    'developerTeamId': None,
                    'ownershipEvidence': 'signature-unverified',
                    'path': str(app),
                    '_executable': os.path.realpath(exe),
                    '_identityStat': (st.st_dev, st.st_ino, st.st_mtime_ns),
                    'allocatedBytesEstimate': None,
                    'sizeMethod': 'unavailable',
                    'lastUsedAt': None,
                    'lastUsedEvidence': 'unknown',
                    'running': (None if running_paths is None else
                                os.path.realpath(exe) in running_paths or
                                any(_process_is_inside_bundle(process, app) for process in running_paths)),
                    'runningEvidence': 'unavailable' if running_paths is None else 'verified-process-paths',
                    'runningProcesses': _running_process_details(process_snapshot, app, exe),
                    'modifiedAt': datetime.datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(),
                    'recommendationEligible': False
                })
            except (OSError, ValueError, plistlib.InvalidFileException,
                    expat.ExpatError, subprocess.TimeoutExpired):
                continue
    # One bounded allocation scan for all app bundles, then metadata lookups only
    # for the largest 40; unknown indexing never becomes evidence of non-use.
    try:
        sized = subprocess.run(['/usr/bin/du', '-sk', *[row['path'] for row in apps]],
                               capture_output=True, text=True, timeout=90)
        if sized.returncode == 0:
            size_by_path = {}
            for line in sized.stdout.splitlines():
                value, path = line.split('\t', 1)
                size_by_path[os.path.realpath(path)] = int(value) * 1024
            for row in apps:
                row['allocatedBytesEstimate'] = size_by_path.get(os.path.realpath(row['path']))
                if row['allocatedBytesEstimate'] is not None:
                    row['sizeMethod'] = 'du -sk allocated estimate'
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    apps.sort(key=lambda x: x['allocatedBytesEstimate'] or 0, reverse=True)
    reviewed_apps = apps[:MAX_REVIEWED_APPS]
    # Review every app that can be returned to the UI. Keep per-bundle signature
    # checks bounded and parallel so one damaged app cannot block the inventory.
    with ThreadPoolExecutor(max_workers=8) as pool:
        team_ids = list(pool.map(_verified_team_id, [row['path'] for row in reviewed_apps]))
    for row, team_id in zip(reviewed_apps, team_ids):
        row['developerTeamId'] = team_id
        row['uninstallContract'] = _uninstall_contract(row['path'], row.get('bundleId'), team_id)
        contract = row['uninstallContract']
        if team_id == TRUSTED_DEVELOPER_TEAM_ID:
            row['ownershipEvidence'] = SPACE_KEEPER_OWNERSHIP_EVIDENCE
        elif (team_id and contract.get('status') == 'valid-declaration'
              and contract.get('teamId') == team_id):
            row['ownershipEvidence'] = APP_CONTRACT_OWNERSHIP_EVIDENCE
        else:
            row['ownershipEvidence'] = UNVERIFIED_OWNERSHIP_EVIDENCE
        if contract.get('status') == 'valid-declaration':
            statuses = _launch_agent_runtime_status(contract['components'], home)
            for component in contract['components']:
                if component['kind'] == 'launchAgent':
                    component['runtimeStatus'] = statuses.get(component['identifier'], {
                        'status': 'launchd-unavailable', 'plistStatus': 'unknown', 'pid': None})
    for row in apps[MAX_REVIEWED_APPS:]:
        row['ownershipEvidence'] = 'not-reviewed-outside-preview-limit'
        row['uninstallContract'] = {'status': 'not-reviewed', 'componentCount': 0,
                                    'components': [], 'digest': None}
    for row in apps:
        try:
            current = os.stat(row['path'], follow_symlinks=False)
            if (current.st_dev, current.st_ino, current.st_mtime_ns) == row['_identityStat']:
                team_id = row['developerTeamId']
                contract_digest = row.get('uninstallContract', {}).get('digest')
                token_data = [row['selectionId'], row['id'], row['version'], team_id, current.st_dev,
                              current.st_ino, current.st_mtime_ns, row['allocatedBytesEstimate'],
                              contract_digest]
                row['identityToken'] = hashlib.sha256(json.dumps(token_data, separators=(',', ':')).encode()).hexdigest()
                row['recommendationEligible'] = bool(
                    len(apps) <= MAX_REVIEWED_APPS and
                    row['allocatedBytesEstimate'] and row['allocatedBytesEstimate'] >= 400_000_000 and
                    row.get('runningEvidence') == 'verified-process-paths' and row['running'] is False and
                    _has_reviewable_app_signature(row))
            else:
                row['identityToken'] = None
                row['recommendationEligible'] = False
        except OSError:
            row['identityToken'] = None
            row['recommendationEligible'] = False
    def last_used(row):
        try:
            last = subprocess.run(['/usr/bin/mdls', '-raw', '-name', 'kMDItemLastUsedDate', row['path']],
                                  capture_output=True, text=True, timeout=3)
            last_used = _date(last.stdout) if last.returncode == 0 else None
            row['lastUsedAt'] = last_used
            row['lastUsedEvidence'] = 'Spotlight kMDItemLastUsedDate' if last_used else 'unknown'
            row['recommendationEligible'] = bool(row['allocatedBytesEstimate'] and
                                                  len(apps) <= MAX_REVIEWED_APPS and
                                                  row['allocatedBytesEstimate'] >= 400_000_000 and
                                                  row.get('runningEvidence') == 'verified-process-paths' and
                                                  row['running'] is False and
                                                  _has_reviewable_app_signature(row))
        except (OSError, subprocess.TimeoutExpired):
            row['lastUsedEvidence'] = 'unknown'
    # Spotlight metadata is informational; keep it to the largest 40 so the
    # full signature and contract review remains responsive.
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(last_used, apps[:40]))
    for row in apps:
        row.pop('_executable', None)
        row.pop('_identityStat', None)
    return {'observedAt': datetime.datetime.now().astimezone().isoformat(),
            'status': 'ok' if len(apps) <= MAX_REVIEWED_APPS else 'partial',
            'readOnly': True, 'totalCount': len(apps), 'reviewedCount': len(reviewed_apps),
            'items': apps[:MAX_REVIEWED_APPS]}


def _current_app_identity(path):
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        raise ValueError('선택한 앱 묶음이 바뀌었거나 사라져 이동하지 않았습니다.')
    with (path / 'Contents/Info.plist').open('rb') as source:
        plist = plistlib.load(source)
    bundle = plist.get('CFBundleIdentifier', '')
    version = plist.get('CFBundleShortVersionString')
    executable = path / 'Contents/MacOS' / plist.get('CFBundleExecutable', '')
    st = os.stat(path, follow_symlinks=False)
    team_id = _verified_team_id(path)
    return bundle, version, os.path.realpath(executable), st, team_id


def _assert_not_running(app_path, executable):
    running_paths = _read_running_process_paths()
    if running_paths is None:
        raise ValueError('실행 중인지 확인하지 못해 앱을 보존했습니다.')
    if (os.path.realpath(executable) in running_paths or
            any(_process_is_inside_bundle(process, app_path) for process in running_paths)):
        raise ValueError('앱 또는 앱 묶음의 보조 프로세스가 실행 중이어서 이동하지 않았습니다. 앱을 종료하고 목록을 새로 확인하세요.')
    try:
        opened = subprocess.run(['/usr/sbin/lsof', '-t', executable], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError('앱 파일 사용 상태를 확인하지 못해 보존했습니다.') from exc
    if opened.returncode == 0 and opened.stdout.strip():
        raise ValueError('앱 파일을 사용 중인 프로세스가 있어 이동하지 않았습니다.')
    if opened.returncode != 1 or opened.stdout.strip():
        raise ValueError('앱 파일 사용 상태를 확인하지 못해 보존했습니다.')


def _verify_removal_outcome(app_path, trash_path, row, home, helpers):
    """Read back the immediate post-move state without claiming reboot durability."""
    checks = {'originalPathAbsent': not os.path.lexists(app_path)}
    try:
        bundle, version, _, _, team_id = _current_app_identity(trash_path)
        checks['trashBundleIdentityMatches'] = (
            bundle == row.get('bundleId') and version == row.get('version')
            and team_id == row.get('developerTeamId')
            and _has_reviewable_app_signature(row))
    except (OSError, ValueError, KeyError, plistlib.InvalidFileException,
            expat.ExpatError, subprocess.TimeoutExpired):
        checks['trashBundleIdentityMatches'] = False

    running_paths = _read_running_process_paths()
    if running_paths is None:
        checks['processScanAvailable'] = False
        checks['appProcessesAbsent'] = False
        checks['helperProcessesAbsent'] = False
    else:
        checks['processScanAvailable'] = True
        checks['appProcessesAbsent'] = not any(
            _process_is_inside_bundle(process, app_path)
            or _process_is_inside_bundle(process, trash_path)
            for process in running_paths)
        helper_paths = [Path(home) / '.Trash' / item['trashName'] for item in helpers]
        checks['helperProcessesAbsent'] = not any(
            os.path.realpath(process) == os.path.realpath(helper)
            for process in running_paths for helper in helper_paths)
    helpers_quarantined = True
    for item in helpers:
        quarantined_path = Path(home) / '.Trash' / item['trashName']
        try:
            if (os.path.lexists(item['path']) or quarantined_path.is_symlink()
                    or not quarantined_path.is_file()
                    or _sha256_file(quarantined_path) != item['sha256']
                    or _verified_team_id(quarantined_path) != row.get('developerTeamId')):
                helpers_quarantined = False
                break
        except (OSError, KeyError, subprocess.TimeoutExpired):
            helpers_quarantined = False
            break
    checks['helpersQuarantined'] = helpers_quarantined

    declared_agents = [component for component in
                       row.get('uninstallContract', {}).get('components', [])
                       if component.get('kind') == 'launchAgent']
    if not declared_agents:
        checks['launchAgentsAbsentAndUnloaded'] = True
    else:
        states = _launch_agent_runtime_status(declared_agents, home)
        checks['launchAgentsAbsentAndUnloaded'] = all(
            states.get(item['identifier'], {}).get('status') == 'plist-missing'
            and states.get(item['identifier'], {}).get('plistStatus') == 'missing'
            for item in declared_agents)

    failed_labels = {
        'originalPathAbsent': '원래 설치 경로가 비어 있음',
        'trashBundleIdentityMatches': '휴지통 앱의 bundle·버전·서명 신원',
        'processScanAvailable': '프로세스 목록 조회',
        'appProcessesAbsent': '앱 프로세스 잔여 여부',
        'helperProcessesAbsent': 'helper 프로세스 잔여 여부',
        'helpersQuarantined': 'helper 경로·서명·해시 격리 상태',
        'launchAgentsAbsentAndUnloaded': 'LaunchAgent plist 부재 및 미로드 상태',
    }
    failed = [failed_labels[name] for name, passed in checks.items() if passed is not True]
    return {
        'status': 'verified' if not failed else 'incomplete',
        'scope': 'immediate-post-move-only',
        'checkedAt': datetime.datetime.now().astimezone().isoformat(),
        'checks': checks,
        'failedChecks': failed,
    }


def _rollback_multi_app_removals(receipts, targets, home):
    """Restore every app already moved by a multi-selection when a later item fails."""
    by_selection = {row['id']: (row, path, original_stat)
                    for row, path, _, original_stat in targets}
    failed = []
    for receipt in reversed(receipts):
        row, path, original_stat = by_selection[receipt['id']]
        destination = Path(home) / '.Trash' / receipt['trashName']
        try:
            if os.path.lexists(path) or destination.is_symlink() or not destination.is_dir():
                raise ValueError('원래 경로 또는 휴지통 앱 경로가 예상과 달라 복구하지 않았습니다.')
            current = destination.lstat()
            if (current.st_dev, current.st_ino) != original_stat[:2]:
                raise ValueError('휴지통 앱의 파일 식별자가 이동 전과 달라 복구하지 않았습니다.')
            bundle, version, _, _, team_id = _current_app_identity(destination)
            if (bundle != row.get('bundleId') or version != row.get('version')
                    or team_id != row.get('developerTeamId')):
                raise ValueError('휴지통 앱의 bundle·버전·서명이 달라 복구하지 않았습니다.')
            os.rename(destination, path)
            restored = path.lstat()
            if (restored.st_dev, restored.st_ino) != original_stat[:2] or os.path.lexists(destination):
                raise ValueError('복구 뒤 원래 경로와 휴지통 상태를 확인하지 못했습니다.')
            receipt['status'] = 'restored-to-original-location'
            receipt['restoredPath'] = str(path)
            receipt['verification'] = {
                'status': 'rolled-back', 'scope': 'multi-selection-rollback',
                'checks': {'originalPathMatchesMovedBundle': True, 'trashPathAbsent': True},
                'failedChecks': []}
        except Exception as exc:
            receipt['status'] = 'rollback-incomplete'
            receipt['rollbackError'] = str(exc)
            receipt['verification']['status'] = 'incomplete'
            receipt['verification'].setdefault('failedChecks', []).append('다중 선택 중단 후 원래 경로 복구')
            failed.append(receipt['name'])
    return failed


def _retire_apps_atomic(targets, destinations, home):
    """Apply a sidecar-free multi-app selection as one recoverable bundle move."""
    receipts = []

    def verify_unchanged(row, path, executable, original_stat):
        bundle, version, current_executable, st, team_id = _current_app_identity(path)
        contract = row.get('uninstallContract', {})
        latest_contract = _uninstall_contract(path, bundle, team_id)
        token_data = [row['selectionId'], row['id'], row['version'], team_id, st.st_dev,
                      st.st_ino, st.st_mtime_ns, row['allocatedBytesEstimate'], contract.get('digest')]
        token = hashlib.sha256(json.dumps(token_data, separators=(',', ':')).encode()).hexdigest()
        if ((st.st_dev, st.st_ino, st.st_mtime_ns) != original_stat
                or bundle != row.get('bundleId') or version != row.get('version')
                or current_executable != executable or team_id != row.get('developerTeamId')
                or not _has_reviewable_app_signature(row) or token != row.get('identityToken')
                or latest_contract.get('status') != 'valid-declaration'
                or latest_contract.get('digest') != contract.get('digest')):
            raise ValueError(f"{row['name']}의 신원, 파일 상태 또는 제거 계약이 바뀌어 이동하지 않았습니다.")
        _assert_not_running(path, executable)

    try:
        # Check the whole selection before making the first change.
        for row, path, executable, original_stat in targets:
            verify_unchanged(row, path, executable, original_stat)

        for (row, path, executable, original_stat), destination in zip(targets, destinations):
            # Recheck immediately before each atomic same-volume rename.
            verify_unchanged(row, path, executable, original_stat)
            if os.path.lexists(destination):
                raise ValueError(f"{row['name']}의 휴지통 대상 경로가 새로 생겨 이동하지 않았습니다.")
            os.rename(path, destination)
            receipt = {'id': row['id'], 'name': row['name'], 'version': row.get('version'),
                       'allocatedBytesEstimate': row['allocatedBytesEstimate'],
                       'status': 'moved-to-trash', 'trashName': destination.name,
                       'verification': {'status': 'pending', 'failedChecks': []},
                       'launchAgents': [], 'helpers': [], 'userData': [],
                       'note': '다중 선택 제거를 원자적으로 처리 중입니다.'}
            receipts.append(receipt)
            receipt['verification'] = _verify_removal_outcome(path, destination, row, home, [])
            if receipt['verification'].get('status') != 'verified':
                raise ValueError(f"{row['name']} 이동 직후 확인에 실패해 다중 선택 전체를 복구합니다.")
    except Exception as exc:
        if not receipts:
            raise
        rollback_failures = _rollback_multi_app_removals(receipts, targets, home)
        if rollback_failures:
            return {'status': 'partial', 'readOnly': False, 'items': receipts,
                    'note': f"다중 선택 제거를 중단했습니다: {exc} 복구가 끝나지 않은 앱: {', '.join(rollback_failures)}. 각 휴지통 경로와 rollbackError를 확인하세요."}
        return {'status': 'rolled-back', 'readOnly': False, 'items': receipts,
                'note': f"다중 선택 제거를 중단했습니다: {exc} 선택한 앱 {len(receipts)}개를 모두 원래 설치 위치로 복구하고 경로를 확인했습니다."}

    return {'status': 'ok', 'readOnly': False, 'items': receipts,
            'note': '선택한 앱 묶음을 모두 휴지통으로 옮기고 각 이동 직후 상태를 확인했습니다.'}


def _loaded_launch_agents(labels):
    try:
        result = subprocess.run(['/bin/launchctl', 'list'], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError('현재 사용자 launchd 상태를 확인하지 못해 앱과 서비스를 보존했습니다.') from exc
    if result.returncode != 0:
        raise ValueError('현재 사용자 launchd 상태를 확인하지 못해 앱과 서비스를 보존했습니다.')
    loaded = {}
    for line in result.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) == 3 and fields[2] in labels:
            loaded[fields[2]] = int(fields[0]) if fields[0].isdigit() else None
    return loaded


def _pid_exists(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _restore_launch_agents(changes):
    errors = []
    for change in reversed(changes):
        source, destination = change['path'], change.get('trashPath')
        try:
            if destination and destination.exists() and not source.exists():
                os.rename(destination, source)
            if change['wasLoaded']:
                if change['label'] in _loaded_launch_agents({change['label']}):
                    continue
                if _pid_exists(change.get('pid')):
                    errors.append(change['label'])
                    continue
                restored = subprocess.run(['/bin/launchctl', 'bootstrap', f'gui/{os.getuid()}', str(source)],
                                          capture_output=True, text=True, timeout=8)
                if restored.returncode != 0 or change['label'] not in _loaded_launch_agents({change['label']}):
                    errors.append(change['label'])
        except (OSError, subprocess.TimeoutExpired):
            errors.append(change['label'])
    return errors


def _declared_user_data_targets(row, home):
    """Resolve only signed-contract userData paths explicitly approved for cleanup."""
    contract = row.get('uninstallContract', {})
    declared = [component for component in contract.get('components', [])
                if component.get('kind') == 'userData']
    targets = []
    declared_paths = []
    home = Path(home).resolve(strict=True)
    for component in declared:
        relative = PurePosixPath(component['path'])
        candidate = home.joinpath(*relative.parts)
        if any(candidate == other or candidate in other.parents or other in candidate.parents
               for other in declared_paths):
            raise ValueError('앱 사용자 데이터 계약에 겹치는 경로가 있어 데이터를 보존했습니다.')
        declared_paths.append(candidate)
        if component.get('cleanupPolicy') != 'delete-after-confirmation':
            continue
        current = home
        for part in relative.parts:
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                current = None
                break
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"{component['path']} 경로에 심볼릭 링크가 있어 사용자 데이터를 보존했습니다.")
        if current is None:
            targets.append((component, None, None))
            continue
        resolved = candidate.resolve(strict=True)
        if resolved != candidate or not resolved.is_relative_to(home):
            raise ValueError(f"{component['path']} 경로가 사용자 홈 내부의 정확한 경로가 아니어서 보존했습니다.")
        info = candidate.lstat()
        if info.st_uid != os.getuid() or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError(f"{component['path']} 소유자 또는 파일 형식을 확인하지 못해 보존했습니다.")
        trash = home / '.Trash'
        trash_info = trash.lstat()
        if (trash.is_symlink() or not stat.S_ISDIR(trash_info.st_mode)
                or trash_info.st_uid != os.getuid() or trash_info.st_dev != info.st_dev):
            raise ValueError(f"{component['path']}와 같은 볼륨의 사용자 휴지통을 확인하지 못해 보존했습니다.")
        targets.append((component, candidate, info))
    return targets


def _quarantine_user_data(targets, home, bundle_id):
    changes = []
    trash = Path(home) / '.Trash'
    try:
        for component, source, original in targets:
            if source is None:
                changes.append({'path': component['path'], 'status': 'already-absent'})
                continue
            latest = source.lstat()
            if ((latest.st_dev, latest.st_ino, latest.st_mtime_ns) !=
                    (original.st_dev, original.st_ino, original.st_mtime_ns)):
                raise ValueError(f"{component['path']}가 확인 후 바뀌어 사용자 데이터를 보존했습니다.")
            base = f"{bundle_id}-{source.name}"
            destination = trash / base
            suffix = 1
            while _path_entry_exists(destination):
                destination = trash / f"{base} ({suffix})"
                suffix += 1
            os.rename(source, destination)
            changes.append({'path': component['path'], 'source': source,
                            'trashPath': destination, 'trashName': destination.name,
                            'status': 'quarantined-to-trash'})
    except (OSError, ValueError) as exc:
        errors = _restore_user_data(changes)
        suffix = f" 복구 실패: {', '.join(errors)}." if errors else ' 이미 옮긴 항목은 원래 위치로 복구했습니다.'
        raise ValueError(f'{exc}{suffix}') from exc
    return changes


def _path_entry_exists(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _restore_user_data(changes):
    errors = []
    for change in reversed(changes):
        source, destination = change.get('source'), change.get('trashPath')
        if not source or not destination or not _path_entry_exists(destination):
            continue
        try:
            if _path_entry_exists(source):
                raise FileExistsError(f"원래 경로가 이미 존재함: {source}")
            os.rename(destination, source)
        except OSError as exc:
            errors.append(f"{source}: {exc}")
    return errors


def _launch_agent_targets_bundle(plist_path, app_path, components=(), home=None):
    try:
        with Path(plist_path).open('rb') as source:
            document = plistlib.load(source)
        program = document.get('Program')
        arguments = document.get('ProgramArguments')
        argument_program = arguments[0] if isinstance(arguments, list) and arguments else None
        targets = [value for value in (program, argument_program) if value is not None]
        if not targets or any(not isinstance(value, str) or not Path(value).is_absolute() for value in targets):
            return False
        app_root = Path(app_path).resolve(strict=True)
        resolved = []
        for target in targets:
            executable = Path(target)
            if executable.is_symlink() or not executable.is_file():
                return False
            resolved.append(executable.resolve(strict=True))
        if all(path.is_relative_to(app_root) for path in resolved):
            return True
        home = Path(home or Path.home()).resolve(strict=True)
        helpers = {str(home.joinpath(*PurePosixPath(component['path']).parts)): component
                   for component in components if component.get('kind') == 'helper'}
        return all(path.is_relative_to(app_root) or any(
            path == Path(home_path).resolve(strict=True)
            and _sha256_file(path) == component['sha256']
            and _verified_team_id(path) == _verified_team_id(app_path)
            for home_path, component in helpers.items()) for path in resolved)
    except (OSError, ValueError, plistlib.InvalidFileException, expat.ExpatError):
        return False


def _quarantine_launch_agents(row, home):
    components = row.get('uninstallContract', {}).get('components', [])
    declared_agents = [item for item in components if item.get('kind') == 'launchAgent']
    if any(item.get('kind') == 'systemExtension' for item in components):
        raise ValueError(f"{row['name']}은 시스템 확장이 선언되어 있어 전체 제거를 아직 안전하게 완료할 수 없습니다.")
    if any(item.get('kind') == 'helper' and item.get('cleanupPolicy') != 'quarantine-on-remove'
           for item in components):
        raise ValueError(f"{row['name']}의 helper가 검토 전용 계약이라 제거를 중단했습니다.")
    statuses = _launch_agent_runtime_status(declared_agents, home)
    agents = []
    for item in declared_agents:
        if item.get('cleanupPolicy') == 'quarantine-on-remove':
            agents.append(item)
            continue
        status = statuses.get(item['identifier'], {})
        if (item.get('cleanupPolicy') == 'review-only'
                and status.get('status') == 'plist-missing'
                and status.get('plistStatus') == 'missing'):
            continue
        raise ValueError(f"{row['name']}의 LaunchAgent 상태가 없거나 검토 전용입니다. 서비스가 완전히 없는 상태만 앱을 이동할 수 있습니다.")
    if not agents:
        return []
    trash = home / '.Trash'
    reserved = set()
    plan = []
    for item in agents:
        label = item['identifier']
        status = statuses.get(label, {})
        if status.get('status') not in ('loaded', 'not-loaded') or status.get('plistStatus') != 'valid':
            raise ValueError(f"{row['name']}의 LaunchAgent {label} 상태를 검증하지 못해 앱과 서비스를 보존했습니다.")
        path = home / 'Library' / 'LaunchAgents' / f'{label}.plist'
        st = path.lstat()
        if path.is_symlink() or not path.is_file() or st.st_uid != os.getuid():
            raise ValueError(f"{row['name']}의 LaunchAgent {label} 소유권을 확인하지 못해 보존했습니다.")
        if not _launch_agent_targets_bundle(path, row['path'], components, home):
            raise ValueError(f"{row['name']}의 LaunchAgent {label} 실행 파일이 앱 묶음 안에 있지 않아 보존했습니다.")
        destination = trash / path.name
        suffix = 1
        while destination.exists() or destination.name in reserved:
            destination = trash / f'{path.stem} ({suffix}){path.suffix}'
            suffix += 1
        reserved.add(destination.name)
        if st.st_dev != trash.stat().st_dev:
            raise ValueError(f"{row['name']}의 LaunchAgent를 같은 볼륨에서 격리할 수 없어 보존했습니다.")
        plan.append({'label': label, 'path': path, 'trashPath': destination,
                     'identity': (st.st_dev, st.st_ino, st.st_mtime_ns),
                     'wasLoaded': status['status'] == 'loaded', 'pid': status.get('pid')})

    changes = []
    try:
        for change in plan:
            label, path = change['label'], change['path']
            current = _launch_agent_runtime_status([{'kind': 'launchAgent', 'identifier': label}], home).get(label, {})
            st = path.lstat()
            if (current.get('status') not in ('loaded', 'not-loaded') or current.get('plistStatus') != 'valid'
                    or (st.st_dev, st.st_ino, st.st_mtime_ns) != change['identity']
                    or (current.get('status') == 'loaded') != change['wasLoaded']):
                raise ValueError(f"LaunchAgent {label}의 상태가 확인 후 바뀌어 앱과 서비스를 보존했습니다.")
            if change['wasLoaded']:
                result = subprocess.run(['/bin/launchctl', 'bootout', f'gui/{os.getuid()}', str(path)],
                                        capture_output=True, text=True, timeout=8)
                if result.returncode != 0:
                    if label not in _loaded_launch_agents({label}):
                        change['unloaded'] = True
                    raise ValueError(f"LaunchAgent {label} 정상 종료에 실패해 앱과 서비스를 보존했습니다.")
                change['unloaded'] = True
                deadline = time.monotonic() + 3
                while change['pid'] and _pid_exists(change['pid']) and time.monotonic() < deadline:
                    time.sleep(0.1)
                if change['pid'] and _pid_exists(change['pid']):
                    raise ValueError(f"LaunchAgent {label} 프로세스가 종료되지 않아 복구를 시도합니다.")
            if label in _loaded_launch_agents({label}):
                raise ValueError(f"LaunchAgent {label}이 아직 launchd에 남아 있어 복구를 시도합니다.")
            os.rename(path, change['trashPath'])
            changes.append(change)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        pending = [change for change in plan if change.get('unloaded') and change not in changes]
        restore_errors = _restore_launch_agents(changes + pending)
        suffix = f" 복구하지 못한 서비스: {', '.join(restore_errors)}." if restore_errors else ' 앱과 서비스는 원래 상태로 복구했습니다.'
        raise ValueError(f'{exc}{suffix}') from exc
    return [{'label': change['label'],
             'status': 'unloaded-and-quarantined' if change['wasLoaded'] else 'quarantined',
             'originalPath': str(change['path']), 'trashName': change['trashPath'].name,
             'previousPID': change['pid']} for change in changes]


def _quarantine_helpers(row, home):
    components = [item for item in row.get('uninstallContract', {}).get('components', [])
                  if item.get('kind') == 'helper']
    if not components:
        return []
    home = Path(home).resolve(strict=True)
    trash = home / '.Trash'
    running_paths = _read_running_process_paths()
    if running_paths is None:
        raise ValueError(f"{row['name']} helper 실행 상태를 확인하지 못해 앱을 보존했습니다.")
    plan = []
    reserved = set()
    for component in components:
        if component.get('cleanupPolicy') != 'quarantine-on-remove':
            raise ValueError(f"{row['name']} helper가 검토 전용 계약이라 앱을 보존했습니다.")
        relative = PurePosixPath(component['path'])
        source = home.joinpath(*relative.parts)
        current = home
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise ValueError(f"{row['name']} helper 경로에 심볼릭 링크가 있어 보존했습니다.")
        try:
            resolved = source.resolve(strict=True)
            info = source.lstat()
        except OSError as exc:
            raise ValueError(f"{row['name']} helper 경로를 확인하지 못해 앱을 보존했습니다.") from exc
        if (resolved != source or not resolved.is_relative_to(home) or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid() or _verified_team_id(source) != row.get('developerTeamId')
                or _sha256_file(source) != component.get('sha256')):
            raise ValueError(f"{row['name']} helper의 소유권·서명·해시가 계약과 일치하지 않아 보존했습니다.")
        if str(resolved) in running_paths:
            raise ValueError(f"{row['name']} helper 프로세스가 실행 중이어서 보존했습니다. 앱 전용 서비스를 정상 종료한 뒤 다시 확인하세요.")
        try:
            opened = subprocess.run(['/usr/sbin/lsof', '-t', str(source)], capture_output=True,
                                    text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"{row['name']} helper 사용 상태를 확인하지 못해 보존했습니다.") from exc
        if opened.returncode != 1 or opened.stdout.strip():
            raise ValueError(f"{row['name']} helper가 사용 중이거나 사용 상태를 확인하지 못해 보존했습니다.")
        if trash.is_symlink() or not trash.is_dir() or trash.stat().st_dev != info.st_dev:
            raise ValueError(f"{row['name']} helper를 같은 볼륨의 휴지통으로 격리할 수 없어 보존했습니다.")
        destination = trash / f"{row['bundleId']}-{source.name}"
        suffix = 1
        while _path_entry_exists(destination) or destination.name in reserved:
            destination = trash / f"{row['bundleId']}-{source.stem} ({suffix}){source.suffix}"
            suffix += 1
        reserved.add(destination.name)
        plan.append({'component': component, 'path': source, 'trashPath': destination,
                     'identity': (info.st_dev, info.st_ino, info.st_mtime_ns)})
    changes = []
    try:
        for change in plan:
            source = change['path']
            current = home
            for part in PurePosixPath(change['component']['path']).parts:
                current = current / part
                if current.is_symlink():
                    raise ValueError(f"{row['name']} helper 경로가 확인 뒤 심볼릭 링크로 바뀌어 보존했습니다.")
            info = source.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or source.resolve(strict=True) != source
                    or (info.st_dev, info.st_ino, info.st_mtime_ns) != change['identity']
                    or _sha256_file(source) != change['component']['sha256']
                    or _verified_team_id(source) != row.get('developerTeamId')):
                raise ValueError(f"{row['name']} helper가 확인 뒤 변경되어 보존했습니다.")
            latest_running = _read_running_process_paths()
            if latest_running is None or str(source.resolve(strict=True)) in latest_running:
                raise ValueError(f"{row['name']} helper 실행 상태가 확인 뒤 바뀌어 보존했습니다.")
            opened = subprocess.run(['/usr/sbin/lsof', '-t', str(source)], capture_output=True,
                                    text=True, timeout=10)
            if opened.returncode != 1 or opened.stdout.strip():
                raise ValueError(f"{row['name']} helper가 확인 뒤 사용 중이어서 보존했습니다.")
            os.rename(source, change['trashPath'])
            changes.append(change)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        errors = _restore_helpers(changes)
        suffix = f" helper 복구 실패: {', '.join(errors)}." if errors else ' 이미 격리한 helper는 원래 위치로 복구했습니다.'
        raise ValueError(f'{exc}{suffix}') from exc
    return [{'path': str(change['path']), 'trashName': change['trashPath'].name,
             'sha256': change['component']['sha256'], 'status': 'quarantined'} for change in changes]


def _restore_helpers(changes):
    errors = []
    for change in reversed(changes):
        source, destination = change['path'], change['trashPath']
        try:
            if _path_entry_exists(destination) and not _path_entry_exists(source):
                os.rename(destination, source)
            elif _path_entry_exists(destination):
                errors.append(str(source))
        except OSError:
            errors.append(str(source))
    return errors


def retire_apps(selections, confirmed=False, home=None, roots=None):
    """Move selected app bundles and contract-approved data to Trash."""
    if not confirmed:
        raise ValueError('선택한 앱 묶음 이동에 대한 별도 확인이 필요합니다.')
    if not isinstance(selections, list) or not selections or len(selections) > 20:
        raise ValueError('이동할 앱을 1~20개 선택하세요.')
    home = Path(home or Path.home())
    roots = [Path(p) for p in (roots or [Path('/Applications'), home / 'Applications'])]
    expected = {}
    for item in selections:
        if not isinstance(item, dict):
            raise ValueError('앱 선택 정보가 올바르지 않아 이동하지 않았습니다.')
        selection_id = item.get('selectionId')
        if not isinstance(selection_id, str) or not selection_id or selection_id in expected:
            raise ValueError('중복되거나 식별할 수 없는 앱 선택입니다.')
        if not all(isinstance(item.get(key), str) and item[key] for key in ('id', 'name', 'identityToken')):
            raise ValueError('앱 이름 또는 신원 확인값이 없어 이동하지 않았습니다.')
        expected[selection_id] = item

    current = inventory(home=home, roots=roots)['items']
    by_selection = {row['selectionId']: row for row in current}
    targets = []
    for selection_id, item in expected.items():
        row = by_selection.get(selection_id)
        if (not row or row.get('id') != item['id'] or row.get('name') != item['name']
                or row.get('version') != item.get('version')
                or row.get('identityToken') != item['identityToken']
                or row.get('allocatedBytesEstimate') != item.get('allocatedBytesEstimate')):
            raise ValueError(f"{item['name']}의 정보가 확인 후 바뀌었습니다. 목록을 새로 확인하세요.")
        if row.get('runningEvidence') != 'verified-process-paths':
            raise ValueError('실행 프로세스 조회를 확인할 수 없어 앱을 보존했습니다.')
        if not row.get('recommendationEligible') or row.get('running') is not False:
            raise ValueError(f"{row['name']}은 크기를 확인할 수 없거나 실행 중이어서 이동할 수 없습니다.")
        contract = row.get('uninstallContract', {})
        if contract.get('status') != 'valid-declaration':
            raise ValueError(f"{row['name']}은 검증된 앱별 제거 계약이 없어 서비스 소유 범위를 확인할 수 없습니다. 앱을 보존했습니다.")
        components = contract.get('components', [])
        if any(component.get('kind') == 'userData'
               and component.get('cleanupPolicy') not in ('preserve', 'delete-after-confirmation')
               for component in components):
            raise ValueError(f"{row['name']}의 사용자 데이터 정책이 불명확해 앱을 보존했습니다.")
        if any(component.get('kind') == 'systemExtension' for component in components):
            raise ValueError(f"{row['name']}은 시스템 확장이 선언되어 앱을 보존했습니다.")
        if any(component.get('kind') == 'helper' and component.get('cleanupPolicy') != 'quarantine-on-remove'
               for component in components):
            raise ValueError(f"{row['name']} helper가 검토 전용 계약이라 앱을 보존했습니다.")
        if any(component.get('kind') == 'launchAgent'
               and component.get('cleanupPolicy') != 'quarantine-on-remove'
               and not (component.get('cleanupPolicy') == 'review-only'
                        and (component.get('runtimeStatus') or {}).get('status') == 'plist-missing'
                        and (component.get('runtimeStatus') or {}).get('plistStatus') == 'missing')
               for component in components):
            raise ValueError(f"{row['name']}의 LaunchAgent가 검토 전용 계약이라 앱을 보존했습니다.")
        if not row.get('bundleId') or row['bundleId'].startswith('com.apple.'):
            raise ValueError('Apple 시스템 앱은 이 기능으로 이동하지 않습니다.')
        if (item.get('developerTeamId') != row.get('developerTeamId')
                or not _has_reviewable_app_signature(row)):
            raise ValueError('Space Keeper 팀 서명 또는 앱 서명과 일치하는 제거 계약을 확인하지 못해 앱을 보존했습니다.')
        path = Path(row['path'])
        allowed_roots = [root.resolve(strict=True) for root in roots if root.exists()]
        if path.is_symlink() or path.parent.resolve(strict=True) not in allowed_roots:
            raise ValueError('앱이 허용된 Applications 폴더 바로 아래에 없어 이동하지 않았습니다.')
        bundle, version, executable, st, team_id = _current_app_identity(path)
        if (bundle != row['bundleId'] or version != row.get('version')
                or team_id != row.get('developerTeamId')):
            raise ValueError(f"{row['name']}의 앱 신원이 바뀌었습니다. 이동하지 않았습니다.")
        trash = home / '.Trash'
        trash.mkdir(mode=0o700, exist_ok=True)
        trash_stat = trash.lstat()
        if (trash.is_symlink() or not trash.is_dir() or trash_stat.st_uid != os.getuid()
                or trash_stat.st_dev != st.st_dev):
            raise ValueError('같은 볼륨의 사용자 휴지통을 확인하지 못해 앱을 보존했습니다.')
        targets.append((row, path, executable, (st.st_dev, st.st_ino, st.st_mtime_ns)))

    managed_services = [row for row, *_ in targets
                        if any(component.get('kind') in ('launchAgent', 'helper', 'systemExtension')
                               for component in row.get('uninstallContract', {}).get('components', []))]
    if managed_services and len(targets) > 1:
        raise ValueError('앱 소유 서비스가 포함된 앱은 부분 제거를 막기 위해 한 번에 하나씩 처리하세요.')
    delete_data = [row for row, *_ in targets if any(
        component.get('kind') == 'userData' and component.get('cleanupPolicy') == 'delete-after-confirmation'
        for component in row.get('uninstallContract', {}).get('components', []))]
    if delete_data and len(targets) > 1:
        raise ValueError('사용자 데이터 이동이 선언된 앱은 한 번에 하나씩 별도로 확인하고 처리하세요.')

    destinations = []
    reserved = set()
    for row, path, _, _ in targets:
        trash = home / '.Trash'
        destination = trash / path.name
        suffix = 1
        while os.path.lexists(destination) or destination.name in reserved:
            destination = trash / f'{path.stem} ({suffix}){path.suffix}'
            suffix += 1
        reserved.add(destination.name)
        destinations.append(destination)

    if len(targets) > 1:
        return _retire_apps_atomic(targets, destinations, home)

    receipts = []
    for (row, path, executable, original_stat), destination in zip(targets, destinations):
        bundle, version, latest_executable, st, team_id = _current_app_identity(path)
        contract_digest = row.get('uninstallContract', {}).get('digest')
        token_data = [row['selectionId'], row['id'], row['version'], team_id, st.st_dev, st.st_ino,
                      st.st_mtime_ns, row['allocatedBytesEstimate'], contract_digest]
        latest_token = hashlib.sha256(json.dumps(token_data, separators=(',', ':')).encode()).hexdigest()
        if ((st.st_dev, st.st_ino, st.st_mtime_ns) != original_stat or bundle != row['bundleId']
                or version != row.get('version') or latest_executable != executable
                or team_id != row.get('developerTeamId')
                or not _has_reviewable_app_signature(row)
                or latest_token != row['identityToken']):
            raise ValueError(f"{row['name']}의 신원이나 파일 상태가 달라져 이동하지 않았습니다.")
        _assert_not_running(path, executable)
        latest_contract = _uninstall_contract(path, bundle, team_id)
        if latest_contract.get('digest') != contract_digest:
            raise ValueError(f"{row['name']}의 제거 계약이 확인 뒤 바뀌어 이동하지 않았습니다.")
        data_targets = _declared_user_data_targets(row, home)
        service_receipts = _quarantine_launch_agents(row, home)
        try:
            helper_receipts = _quarantine_helpers(row, home)
        except ValueError as exc:
            restore_errors = _restore_launch_agents([
                {'label': item['label'], 'path': Path(item['originalPath']),
                 'trashPath': home / '.Trash' / item['trashName'],
                 'wasLoaded': item['status'] == 'unloaded-and-quarantined', 'pid': item.get('previousPID')}
                for item in service_receipts
            ])
            suffix = f" LaunchAgent 복구 실패: {', '.join(restore_errors)}." if restore_errors else ''
            raise ValueError(f'{exc}{suffix}') from exc
        try:
            data_receipts = _quarantine_user_data(data_targets, home, row['bundleId'])
        except ValueError as exc:
            helper_restore_errors = _restore_helpers([
                {'path': Path(item['path']), 'trashPath': home / '.Trash' / item['trashName']}
                for item in helper_receipts
            ])
            restore_errors = _restore_launch_agents([
                {'label': item['label'], 'path': Path(item['originalPath']),
                 'trashPath': home / '.Trash' / item['trashName'],
                 'wasLoaded': item['status'] == 'unloaded-and-quarantined', 'pid': item.get('previousPID')}
                for item in service_receipts
            ])
            suffix = f" helper 복구 실패: {', '.join(helper_restore_errors)}." if helper_restore_errors else ''
            suffix += f" LaunchAgent 복구 실패: {', '.join(restore_errors)}." if restore_errors else ''
            raise ValueError(f'{exc}{suffix}') from exc
        try:
            os.rename(path, destination)
        except OSError as exc:
            data_restore_errors = _restore_user_data(data_receipts)
            helper_restore_errors = _restore_helpers([
                {'path': Path(item['path']), 'trashPath': home / '.Trash' / item['trashName']}
                for item in helper_receipts
            ])
            restore_errors = _restore_launch_agents([
                {'label': item['label'], 'path': Path(item['originalPath']),
                 'trashPath': home / '.Trash' / item['trashName'],
                 'wasLoaded': item['status'] == 'unloaded-and-quarantined', 'pid': item.get('previousPID')}
                for item in service_receipts
            ])
            restore_parts = []
            restore_parts.append(f"helper 복구 실패: {', '.join(helper_restore_errors)}." if helper_restore_errors
                                 else 'helper를 원래 위치로 복구했습니다.')
            restore_parts.append(f"LaunchAgent 복구 실패: {', '.join(restore_errors)}." if restore_errors
                                 else 'LaunchAgent를 원래 위치로 복구했습니다.')
            restore_parts.append(f"사용자 데이터 복구 실패: {', '.join(data_restore_errors)}." if data_restore_errors
                                 else '사용자 데이터는 원래 위치로 복구했습니다.')
            suffix = ' ' + ' '.join(restore_parts)
            raise ValueError(f"{row['name']}을 사용자 휴지통으로 옮기지 못했습니다. 앱은 원래 위치에 있습니다.{suffix}") from exc
        verification = _verify_removal_outcome(path, destination, row, home, helper_receipts)
        receipts.append({'id': row['id'], 'name': row['name'], 'version': row.get('version'),
                         'allocatedBytesEstimate': row['allocatedBytesEstimate'],
                         'status': 'moved-to-trash', 'trashName': destination.name,
                         'verification': verification,
                         'launchAgents': service_receipts,
                         'helpers': helper_receipts,
                         'userData': [{'path': change['path'], 'status': change['status'],
                                       **({'trashName': change['trashName']} if change.get('trashName') else {})}
                                      for change in data_receipts],
                         'note': '앱 묶음과 계약에 따라 승인된 LaunchAgent 및 사용자 데이터 경로만 사용자 휴지통으로 이동했습니다. preserve로 선언된 데이터는 보존됩니다.'})
    verification_incomplete = any(
        item.get('verification', {}).get('status') != 'verified' for item in receipts)
    return {'status': 'partial' if verification_incomplete else 'ok',
            'readOnly': False, 'items': receipts,
            'note': '사용자가 이번에 선택·승인한 앱 묶음과 계약에서 delete-after-confirmation으로 선언된 정확한 사용자 데이터 경로만 휴지통으로 이동했습니다.'}


if __name__ == '__main__':
    print(json.dumps(inventory(), ensure_ascii=False))
