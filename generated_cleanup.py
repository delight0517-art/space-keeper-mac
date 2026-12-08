"""On-demand cleanup of exact regenerable caches; never source or installed apps."""
import datetime
import hashlib
import json
import os
import plistlib
import re
from pathlib import Path
import shutil
import stat
import subprocess
import time

HOME = Path.home()
STATE = Path(os.environ.get('SPACEKEEPER_STATE_DIR', HOME / 'Library/Application Support/SpaceSteward')).expanduser()
RELATIVE = ('node_modules', 'frontend/node_modules', 'website/node_modules', 'sidecar/node_modules', 'mobile/node_modules', '.dart_tool/flutter_build', 'src-tauri/target/release/deps',
            'src-tauri/target/release/build', 'src-tauri/target/debug/incremental',
            'src-tauri/target/debug/deps', 'src-tauri/target/debug/build',
            'build/app/intermediates', 'build/macos/Build/Intermediates.noindex')
TASK_INDEPENDENT_CACHES = frozenset({
    'src-tauri/target/release/deps', 'src-tauri/target/release/build',
    'src-tauri/target/debug/incremental', 'src-tauri/target/debug/deps',
    'src-tauri/target/debug/build',
})
CACHES = ('.npm/_cacache', '.cargo/registry/cache', 'Library/Caches/Homebrew',
          'Library/Developer/Xcode/DerivedData/ModuleCache.noindex',
          'Library/Developer/Xcode/DerivedData/SDKExplicitPrecompiledModules')

LARGE_PATH_INVENTORY_MAX_AGE_SECONDS = 21600
CANDIDATE_INVENTORY_MAX_AGE_SECONDS = 21600
MAX_SCANNED_LARGE_PATH_ROOTS = 8
MAX_GIT_ROOT_DISCOVERY_DEPTH = 3
MAX_GIT_ROOT_DISCOVERY_ENTRIES = 25000
MAX_GIT_ROOT_DISCOVERY_SECONDS = 5.0
MAX_DISCOVERED_GIT_ANCHORS = 120
MAX_CANDIDATE_ROOTS = 3000
MAX_PROJECT_SCAN_DEPTH = 4
# Storage recovery is explicitly user-triggered. Allow a bounded second pass
# across larger workspaces so the AI can rank more generated outputs, while
# retaining a hard wall on both traversal cost and total entries.
MAX_PROJECT_SCAN_ENTRIES_PER_ROOT = 1_000_000
MAX_PROJECT_SCAN_TOTAL_ENTRIES = 1_000_000
MAX_PROJECT_SCAN_SECONDS = 60.0
MAX_DELIVERABLE_CHECK_DEPTH = 4
MAX_DELIVERABLE_CHECK_ENTRIES = 2000
AUTHORIZED_LARGE_PATH_ROOT_REL = (Path('appDev'), Path('Documents') / 'Codex')

NODE_LOCKFILES = ('package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'bun.lock', 'bun.lockb')
MOZILLA_OBJDIR_NAME = re.compile(r'^obj-[A-Za-z0-9._-]+$')
NEXT_CONFIG_FILES = ('next.config.js', 'next.config.mjs', 'next.config.ts', 'next.config.cjs')
WORKSPACE_MANIFEST_FILES = ('pnpm-workspace.yaml', 'turbo.json', 'lerna.json', 'nx.json')
CARGO_PROFILES = ('debug', 'release')
CARGO_INTERMEDIATE_SUBDIRS = ('deps', 'build', 'incremental')
SWIFTPM_BUILD_MARKERS = frozenset({
    'workspace-state.json', 'manifest.db', 'build.db', 'plugin-tools.yaml',
    'checkouts', 'repositories', 'artifacts', 'index-build',
    'debug', 'release', 'arm64-apple-macosx', 'x86_64-apple-macosx',
})
XCODE_CACHE_NAMES = frozenset({
    'Intermediates.noindex', 'ModuleCache.noindex',
    'SDKExplicitPrecompiledModules', 'Index.noindex',
})
RELEASE_DELIVERABLE_SUFFIXES = ('.app', '.xcarchive', '.pkg', '.dmg')
RELEASE_DELIVERABLE_SUFFIXES_LOWER = tuple(s.lower() for s in RELEASE_DELIVERABLE_SUFFIXES)
SKIP_BUNDLE_SUFFIXES = (
    '.app', '.xcarchive', '.framework', '.bundle', '.xcodeproj',
    '.xcworkspace', '.dSYM', '.appex', '.kext', '.pkg', '.dmg',
)
SKIP_BUNDLE_SUFFIXES_LOWER = tuple(s.lower() for s in SKIP_BUNDLE_SUFFIXES)
SKIP_DESCENT_DIRS = frozenset({
    '.git', 'node_modules', 'target', '.build', '.next', 'dist', 'out',
    'Pods', 'vendor', '.venv', 'venv', '__pycache__', '.gradle', '.cargo',
    '.npm', '.dart_tool', 'DerivedData', 'Products', 'retained', '.Trash', 'Library',
})
FORBIDDEN_HOME_SUBDIRS = frozenset({
    'Library', 'Desktop', 'Documents', 'Downloads',
    'Movies', 'Music', 'Pictures', 'Public', 'Applications',
})
FORBIDDEN_HOME_TREE_SUBDIRS = frozenset({
    'Library', 'Desktop', 'Downloads', 'Movies',
    'Music', 'Pictures', 'Public', 'Applications',
})
FORBIDDEN_PATH_PARTS = frozenset({'CloudStorage', 'Google Drive', 'GoogleDrive', '.Trash'})
FORBIDDEN_PATH_PARTS_LOWER = frozenset({
    'cloudstorage', 'google drive', 'googledrive', '.trash', 'mobile documents',
})
FORBIDDEN_SYSTEM_ROOTS = frozenset({
    '/', '/Users', '/System', '/Library', '/Applications',
    '/private', '/var', '/tmp', '/etc', '/opt', '/Volumes',
})
FORBIDDEN_SYSTEM_PREFIXES = (
    Path('/Volumes'), Path('/System'), Path('/Library'),
    Path('/Applications'), Path('/etc'), Path('/opt'),
)
MONITORED_BUILD_TOOLS = frozenset({
    'xcodebuild', 'cargo', 'rustc', 'dart', 'flutter', 'npm', 'npx', 'pnpm', 'yarn', 'bun',
    'swift', 'swift-build', 'swift-package', 'swiftc', 'swift-frontend',
    'clang', 'clang++', 'java', 'gradle', 'node',
})
TRUNCATION_REASON_PATTERN = re.compile(r'^[a-z][a-z0-9_]{0,63}$')


def _normalize_truncation_reasons(raw):
    if not isinstance(raw, (list, tuple)):
        return []
    reasons = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        code = item.strip()
        if not code or code in seen or not TRUNCATION_REASON_PATTERN.fullmatch(code):
            continue
        seen.add(code)
        reasons.append(code)
    return reasons


def _record_truncation_reason(reasons, code):
    if isinstance(code, str) and code and code not in reasons:
        reasons.append(code)


def _extend_truncation_reasons(reasons, extra):
    for code in _normalize_truncation_reasons(extra):
        if code not in reasons:
            reasons.append(code)


def _mark_budget_truncated(budget, code):
    budget['truncated'] = True
    reasons = budget.setdefault('reasons', [])
    _record_truncation_reason(reasons, code)


class PreExecutionRefusalError(ValueError):
    """Raised when apply() refuses a candidate strictly before modifying the filesystem."""


def command(args, timeout=20):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def _is_real_file(path):
    try:
        st = path.lstat()
        return stat.S_ISREG(st.st_mode)
    except OSError:
        return False


def _is_real_dir(path, expected_dev=None):
    try:
        st = path.lstat()
        if not stat.S_ISDIR(st.st_mode):
            return False
        if expected_dev is not None and st.st_dev != expected_dev:
            return False
        return path.resolve() == path
    except OSError:
        return False


def _is_fresh_timestamp(raw_timestamp, max_age_seconds, now=None):
    if not isinstance(raw_timestamp, str) or not raw_timestamp.strip():
        return False
    try:
        observed = datetime.datetime.fromisoformat(raw_timestamp)
    except ValueError:
        return False
    if observed.tzinfo is None:
        return False
    now_dt = now if isinstance(now, datetime.datetime) else datetime.datetime.now().astimezone()
    if now_dt.tzinfo is None:
        now_dt = now_dt.astimezone()
    return 0 <= (now_dt - observed).total_seconds() <= max_age_seconds


def _has_forbidden_path_component(path):
    for part in path.parts:
        lowered = part.lower()
        if lowered in FORBIDDEN_PATH_PARTS_LOWER or lowered.endswith(SKIP_BUNDLE_SUFFIXES_LOWER):
            return True
    return False


def _is_allowed_git_root(path):
    try:
        if not path.is_absolute() or path.is_symlink():
            return False
        st = path.lstat()
        if not stat.S_ISDIR(st.st_mode):
            return False
        resolved = path.resolve()
        if resolved != path:
            return False
        if str(resolved) in FORBIDDEN_SYSTEM_ROOTS:
            return False
        if any(resolved == prefix or resolved.is_relative_to(prefix) for prefix in FORBIDDEN_SYSTEM_PREFIXES):
            return False
        if _has_forbidden_path_component(resolved):
            return False
        home = HOME.resolve()
        if st.st_dev != home.lstat().st_dev:
            return False
        if resolved == home:
            return False
        if resolved.is_relative_to(home):
            rel_parts = resolved.relative_to(home).parts
            if not rel_parts:
                return False
            if len(rel_parts) == 1 and rel_parts[0] in FORBIDDEN_HOME_SUBDIRS:
                return False
            if rel_parts[0] in FORBIDDEN_HOME_TREE_SUBDIRS:
                return False
        return True
    except OSError:
        return False


def _is_allowed_large_path_root(path):
    if not _is_allowed_git_root(path):
        return False
    try:
        home = HOME.resolve()
        resolved = path.resolve()
        return any(
            resolved == (home / rel) or resolved.is_relative_to(home / rel)
            for rel in AUTHORIZED_LARGE_PATH_ROOT_REL
        )
    except OSError:
        return False


def _load_json_inventory(path):
    if path.is_symlink() or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _inventory_is_usable(data, max_age_seconds, *, require_observed_at=False, require_ok_status=False, now=None):
    if not isinstance(data, dict):
        return False, 'missing'
    if bool(data.get('stale', False)):
        return False, 'stale'
    raw_status = data.get('status')
    if require_ok_status:
        if raw_status != 'ok':
            return False, 'incomplete'
    elif raw_status is not None and raw_status != 'ok':
        return False, 'incomplete'
    if bool(data.get('incomplete', False)):
        return False, 'incomplete'
    issues = data.get('issues')
    if isinstance(issues, list) and len(issues) > 0:
        return False, 'incomplete'
    observed = data.get('observedAt')
    if require_observed_at or observed is not None:
        if not _is_fresh_timestamp(observed, max_age_seconds, now=now):
            return False, 'stale'
    return True, 'ok'


def _load_fresh_large_path_roots(now=None, meta=None):
    report = _load_json_inventory(STATE / 'paths.json')
    if report is None:
        return [], [], 'missing'
    usable, status = _inventory_is_usable(
        report,
        LARGE_PATH_INVENTORY_MAX_AGE_SECONDS,
        require_observed_at=True,
        require_ok_status=True,
        now=now,
    )
    if not usable:
        if status == 'incomplete' and meta is not None:
            _record_truncation_reason(meta.setdefault('truncationReasons', []), 'large_path_inventory_incomplete')
        return [], [], status
    if report.get('staysOnRootFilesystem') is not True:
        if meta is not None:
            _record_truncation_reason(meta.setdefault('truncationReasons', []), 'large_path_inventory_incomplete')
        return [], [], 'incomplete'
    raw_roots = report.get('roots')
    if not isinstance(raw_roots, list):
        if meta is not None:
            _record_truncation_reason(meta.setdefault('truncationReasons', []), 'large_path_inventory_incomplete')
        return [], [], 'incomplete'
    valid_roots = []
    seen_roots = set()
    roots_truncated = False
    for row in raw_roots:
        if not isinstance(row, dict) or row.get('status') != 'ok':
            continue
        raw_path = row.get('path')
        if not isinstance(raw_path, str) or not raw_path:
            continue
        candidate = Path(raw_path)
        if not _is_allowed_large_path_root(candidate):
            continue
        key = str(candidate)
        if key in seen_roots:
            continue
        if len(valid_roots) >= MAX_SCANNED_LARGE_PATH_ROOTS:
            roots_truncated = True
            break
        seen_roots.add(key)
        valid_roots.append(candidate)
    if not valid_roots:
        return [], [], 'no-valid-roots'

    root_devs = {}
    for root in valid_roots:
        try:
            root_devs[root] = root.lstat().st_dev
        except OSError:
            continue
    valid_roots = [root for root in valid_roots if root in root_devs]
    if not valid_roots:
        return [], [], 'no-valid-roots'

    valid_items = []
    seen_items = set()
    raw_items = report.get('items') if isinstance(report.get('items'), list) else []
    items_truncated = len(raw_items) > 200
    for row in raw_items[:200]:
        if not isinstance(row, dict):
            continue
        raw_path = row.get('path')
        if not isinstance(raw_path, str) or not raw_path:
            continue
        item_path = Path(raw_path)
        if not _is_allowed_large_path_root(item_path):
            continue
        try:
            item_dev = item_path.lstat().st_dev
        except OSError:
            continue
        owner_root = next(
            (root for root in valid_roots
             if (item_path == root or item_path.is_relative_to(root))
             and item_dev == root_devs[root]),
            None,
        )
        if owner_root is None:
            continue
        key = str(item_path)
        if key in seen_items:
            continue
        seen_items.add(key)
        valid_items.append((item_path, owner_root))
    if meta is not None:
        meta['truncated'] = bool(roots_truncated or items_truncated)
        reasons = meta.setdefault('truncationReasons', [])
        if roots_truncated:
            _record_truncation_reason(reasons, 'large_path_root_cap')
        if items_truncated:
            _record_truncation_reason(reasons, 'large_path_item_cap')
    return valid_roots, valid_items, 'ok'


def _has_git_marker(directory):
    marker = directory / '.git'
    try:
        st = marker.lstat()
        return stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)
    except OSError:
        return False


def _discover_large_path_git_anchors(now=None):
    load_meta = {'truncated': False, 'truncationReasons': []}
    roots, items, status = _load_fresh_large_path_roots(now=now, meta=load_meta)
    summary = {
        'status': status,
        'scannedRootCount': len(roots),
        'discoveredAnchorCount': 0,
        'truncated': False,
        'truncationReasons': [],
    }
    if status != 'ok' or not roots:
        _extend_truncation_reasons(summary['truncationReasons'], load_meta.get('truncationReasons'))
        return [], summary

    discovered = []
    seen = set()

    def record_anchor(path):
        key = str(path)
        if key in seen:
            return
        if not _is_allowed_large_path_root(path):
            return
        if len(discovered) >= MAX_DISCOVERED_GIT_ANCHORS:
            summary['truncated'] = True
            _record_truncation_reason(summary['truncationReasons'], 'large_path_anchor_cap')
            return
        seen.add(key)
        discovered.append(key)

    root_devs = {}
    for root in roots:
        try:
            root_devs[root] = root.lstat().st_dev
        except OSError:
            continue

    # First inspect scanned large-path items (and their immediate parent inside the scanned root).
    for item_path, owner_root in items:
        if summary['truncated']:
            break
        expected_dev = root_devs.get(owner_root)
        if expected_dev is None:
            continue
        check_paths = [item_path]
        if item_path.parent != owner_root and item_path.parent.is_relative_to(owner_root):
            check_paths.append(item_path.parent)
        for probe in check_paths:
            if _is_real_dir(probe, expected_dev=expected_dev) and _has_git_marker(probe):
                record_anchor(probe)

    deadline = time.monotonic() + MAX_GIT_ROOT_DISCOVERY_SECONDS
    visited_entries = 0

    def _on_walk_error(_exc):
        summary['truncated'] = True
        _record_truncation_reason(summary['truncationReasons'], 'large_path_walk_error')

    for root in roots:
        if summary['truncated']:
            break
        root_dev = root_devs.get(root)
        if root_dev is None:
            continue
        for directory, names, files in os.walk(root, followlinks=False, onerror=_on_walk_error):
            hit_time = time.monotonic() >= deadline
            hit_entries = visited_entries >= MAX_GIT_ROOT_DISCOVERY_ENTRIES
            hit_anchors = len(discovered) >= MAX_DISCOVERED_GIT_ANCHORS
            if hit_time or hit_entries or hit_anchors:
                summary['truncated'] = True
                if hit_time:
                    _record_truncation_reason(summary['truncationReasons'], 'large_path_time_budget')
                if hit_entries:
                    _record_truncation_reason(summary['truncationReasons'], 'large_path_entry_budget')
                if hit_anchors:
                    _record_truncation_reason(summary['truncationReasons'], 'large_path_anchor_cap')
                names[:] = []
                break
            current = Path(directory)
            if current != root:
                if not _is_real_dir(current, expected_dev=root_dev) or not current.is_relative_to(root):
                    names[:] = []
                    continue
            rel_parts = current.relative_to(root).parts
            depth = len(rel_parts)
            if depth > MAX_GIT_ROOT_DISCOVERY_DEPTH:
                names[:] = []
                continue
            names.sort()
            visited_entries += len(names) + len(files)
            hit_entries = visited_entries > MAX_GIT_ROOT_DISCOVERY_ENTRIES
            hit_time = time.monotonic() >= deadline
            if hit_entries or hit_time:
                summary['truncated'] = True
                if hit_entries:
                    _record_truncation_reason(summary['truncationReasons'], 'large_path_entry_budget')
                if hit_time:
                    _record_truncation_reason(summary['truncationReasons'], 'large_path_time_budget')
                names[:] = []
                break
            if _has_git_marker(current):
                record_anchor(current)
                names[:] = []
                continue
            if depth >= MAX_GIT_ROOT_DISCOVERY_DEPTH:
                names[:] = []
                continue
            kept = []
            for name in names:
                lowered = name.lower()
                if (name.startswith('.') or name in SKIP_DESCENT_DIRS
                        or lowered.endswith(SKIP_BUNDLE_SUFFIXES_LOWER)
                        or lowered in FORBIDDEN_PATH_PARTS_LOWER):
                    continue
                child = current / name
                try:
                    st = child.lstat()
                except OSError:
                    continue
                if not stat.S_ISDIR(st.st_mode) or st.st_dev != root_dev:
                    continue
                kept.append(name)
            names[:] = kept

    if load_meta['truncated']:
        summary['truncated'] = True
    _extend_truncation_reasons(summary['truncationReasons'], load_meta.get('truncationReasons'))
    if summary['truncated'] and summary['status'] == 'ok':
        summary['status'] = 'truncated'
    summary['discoveredAnchorCount'] = len(discovered)
    return discovered, summary


def _find_ancestor_file(start_dir, stop_root, filenames):
    current = start_dir
    while True:
        for name in filenames:
            candidate = current / name
            if _is_real_file(candidate):
                return candidate
        if current == stop_root or current.parent == current:
            break
        if not current.parent.is_relative_to(stop_root):
            break
        current = current.parent
    return None


def _read_bounded_json(path, max_bytes=262144):
    if not _is_real_file(path):
        return None
    try:
        if path.lstat().st_size > max_bytes:
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _package_json_has_workspaces(path):
    data = _read_bounded_json(path)
    return bool(data and data.get('workspaces'))


def _package_json_mentions_next(path):
    data = _read_bounded_json(path)
    if not data:
        return False
    for section in ('dependencies', 'devDependencies', 'peerDependencies', 'optionalDependencies'):
        deps = data.get(section)
        if isinstance(deps, dict) and 'next' in deps:
            return True
    return False


def _has_workspace_manifest(directory):
    if any(_is_real_file(directory / name) for name in WORKSPACE_MANIFEST_FILES):
        return True
    return _package_json_has_workspaces(directory / 'package.json')


def _find_node_lockfile(project_dir, repo_root, *, require_workspace_for_ancestor=True):
    for name in NODE_LOCKFILES:
        direct = project_dir / name
        if _is_real_file(direct):
            return direct, False
    if repo_root is None or not project_dir.is_relative_to(repo_root):
        return None, False
    current = project_dir.parent
    while current.is_relative_to(repo_root):
        if not require_workspace_for_ancestor or _has_workspace_manifest(current):
            for name in NODE_LOCKFILES:
                lock = current / name
                if _is_real_file(lock):
                    return lock, True
        if current == repo_root or current.parent == current:
            break
        current = current.parent
    return None, False


def _has_swiftpm_build_marker(build_dir):
    try:
        with os.scandir(build_dir) as entries:
            for index, entry in enumerate(entries):
                if index >= 128:
                    break
                if entry.name in SWIFTPM_BUILD_MARKERS:
                    return True
    except OSError:
        return False
    return False


def _contains_release_deliverable(
    path,
    max_depth=MAX_DELIVERABLE_CHECK_DEPTH,
    max_entries=MAX_DELIVERABLE_CHECK_ENTRIES,
    deadline=None,
    expected_dev=None,
):
    """Return True if path contains a release deliverable OR if bounded inspection is inconclusive (fail closed)."""
    if not _is_real_dir(path, expected_dev=expected_dev):
        return True
    try:
        root_dev = expected_dev if expected_dev is not None else path.lstat().st_dev
    except OSError:
        return True
    visited = 0
    walk_failed = False

    def _on_error(_exc):
        nonlocal walk_failed
        walk_failed = True

    for directory, names, files in os.walk(path, followlinks=False, onerror=_on_error):
        if walk_failed:
            return True
        if deadline is not None and time.monotonic() >= deadline:
            return True
        current = Path(directory)
        if current != path:
            try:
                st = current.lstat()
            except OSError:
                return True
            if not stat.S_ISDIR(st.st_mode) or st.st_dev != root_dev:
                return True
        depth = len(current.relative_to(path).parts)
        if depth > max_depth:
            return True
        names.sort()
        files.sort()
        for entry_name in (*names, *files):
            visited += 1
            if entry_name.lower().endswith(RELEASE_DELIVERABLE_SUFFIXES_LOWER):
                return True
            if visited >= max_entries:
                return True
        real_subdirs = []
        for name in names:
            child = current / name
            try:
                st = child.lstat()
            except OSError:
                return True
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_ISDIR(st.st_mode):
                if st.st_dev != root_dev:
                    return True
                real_subdirs.append(name)
        if depth >= max_depth and real_subdirs:
            return True
        names[:] = real_subdirs
    return walk_failed


def _discover_repo_outputs(root, budget):
    discovered = {}
    if not _is_allowed_git_root(root) or not _has_git_marker(root):
        return discovered
    try:
        root_dev = root.lstat().st_dev
    except OSError:
        return discovered

    root_entries = 0

    def _on_walk_error(_exc):
        _mark_budget_truncated(budget, 'candidate_walk_error')

    for directory, names, files in os.walk(root, followlinks=False, onerror=_on_walk_error):
        hit_time = time.monotonic() >= budget['deadline']
        hit_root_entries = root_entries >= MAX_PROJECT_SCAN_ENTRIES_PER_ROOT
        hit_total_entries = budget['total_entries'] >= MAX_PROJECT_SCAN_TOTAL_ENTRIES
        if hit_time or hit_root_entries or hit_total_entries:
            if hit_time:
                _mark_budget_truncated(budget, 'candidate_time_budget')
            if hit_root_entries:
                _mark_budget_truncated(budget, 'candidate_root_entry_budget')
            if hit_total_entries:
                _mark_budget_truncated(budget, 'candidate_total_entry_budget')
            names[:] = []
            break
        current = Path(directory)
        if current != root:
            if not _is_real_dir(current, expected_dev=root_dev) or not current.is_relative_to(root):
                names[:] = []
                continue
            if _has_git_marker(current):
                # Do not traverse into nested Git repositories or submodules from an outer repo.
                names[:] = []
                continue
        depth = len(current.relative_to(root).parts)
        if depth > MAX_PROJECT_SCAN_DEPTH:
            names[:] = []
            continue

        names.sort()
        entry_count = len(names) + len(files)
        root_entries += entry_count
        budget['total_entries'] += entry_count
        hit_time = time.monotonic() >= budget['deadline']
        hit_root_entries = root_entries > MAX_PROJECT_SCAN_ENTRIES_PER_ROOT
        hit_total_entries = budget['total_entries'] > MAX_PROJECT_SCAN_TOTAL_ENTRIES
        if hit_time or hit_root_entries or hit_total_entries:
            if hit_time:
                _mark_budget_truncated(budget, 'candidate_time_budget')
            if hit_root_entries:
                _mark_budget_truncated(budget, 'candidate_root_entry_budget')
            if hit_total_entries:
                _mark_budget_truncated(budget, 'candidate_total_entry_budget')
            names[:] = []
            break
        name_set = set(names)

        # 1) Root or nested Cargo compiler intermediates: target/{debug,release}/{deps,build,incremental}
        if 'target' in name_set and _is_real_file(current / 'Cargo.toml'):
            target_dir = current / 'target'
            if _is_real_dir(target_dir, expected_dev=root_dev):
                has_cargo_evidence = (
                    _find_ancestor_file(current, root, ('Cargo.lock',)) is not None
                    or _is_real_file(target_dir / 'CACHEDIR.TAG')
                    or _is_real_file(target_dir / '.rustc_info.json')
                )
                if has_cargo_evidence:
                    for profile in CARGO_PROFILES:
                        profile_dir = target_dir / profile
                        if not _is_real_dir(profile_dir, expected_dev=root_dev):
                            continue
                        for sub in CARGO_INTERMEDIATE_SUBDIRS:
                            if time.monotonic() >= budget['deadline']:
                                _mark_budget_truncated(budget, 'candidate_time_budget')
                                break
                            candidate = profile_dir / sub
                            if _is_real_dir(candidate, expected_dev=root_dev) and not _contains_release_deliverable(
                                candidate,
                                max_depth=MAX_DELIVERABLE_CHECK_DEPTH,
                                max_entries=MAX_DELIVERABLE_CHECK_ENTRIES,
                                deadline=budget['deadline'],
                                expected_dev=root_dev,
                            ):
                                discovered[candidate] = root

        # 2) SwiftPM build cache: .build adjacent to Package.swift
        if '.build' in name_set and _is_real_file(current / 'Package.swift'):
            swift_build = current / '.build'
            if _is_real_dir(swift_build, expected_dev=root_dev):
                has_swift_evidence = (
                    _find_ancestor_file(current, root, ('Package.resolved',)) is not None
                    or _has_swiftpm_build_marker(swift_build)
                )
                if has_swift_evidence and not _contains_release_deliverable(
                    swift_build,
                    max_depth=MAX_DELIVERABLE_CHECK_DEPTH,
                    max_entries=MAX_DELIVERABLE_CHECK_ENTRIES,
                    deadline=budget['deadline'],
                    expected_dev=root_dev,
                ):
                    discovered[swift_build] = root

        # 3) Next.js build cache: .next/cache (never .next root or .next/standalone)
        if '.next' in name_set and _is_real_file(current / 'package.json'):
            if time.monotonic() >= budget['deadline']:
                _mark_budget_truncated(budget, 'candidate_time_budget')
            else:
                next_dir = current / '.next'
                next_cache = next_dir / 'cache'
                if _is_real_dir(next_dir, expected_dev=root_dev) and _is_real_dir(next_cache, expected_dev=root_dev):
                    has_next_manifest = (
                        any(_is_real_file(current / cfg) for cfg in NEXT_CONFIG_FILES)
                        or _package_json_mentions_next(current / 'package.json')
                    )
                    lockfile, _ = _find_node_lockfile(current, root, require_workspace_for_ancestor=False)
                    if has_next_manifest and lockfile is not None:
                        discovered[next_cache] = root

        # 4) Monorepo / nested node_modules with package.json + adjacent lockfile or workspace root lockfile
        if 'node_modules' in name_set and _is_real_file(current / 'package.json'):
            if time.monotonic() >= budget['deadline']:
                _mark_budget_truncated(budget, 'candidate_time_budget')
            else:
                nm_dir = current / 'node_modules'
                if _is_real_dir(nm_dir, expected_dev=root_dev):
                    lockfile, _ = _find_node_lockfile(current, root, require_workspace_for_ancestor=True)
                    if lockfile is not None:
                        discovered[nm_dir] = root

        if depth >= MAX_PROJECT_SCAN_DEPTH:
            names[:] = []
            continue

        kept = []
        for name in names:
            lowered = name.lower()
            if (name.startswith('.') or name in SKIP_DESCENT_DIRS
                    or lowered.endswith(SKIP_BUNDLE_SUFFIXES_LOWER)
                    or lowered in FORBIDDEN_PATH_PARTS_LOWER):
                continue
            child = current / name
            try:
                st = child.lstat()
            except OSError:
                continue
            if not stat.S_ISDIR(st.st_mode) or st.st_dev != root_dev:
                continue
            kept.append(name)
        names[:] = kept
    return discovered


def refresh_inventory(repos):
    worktrees_data = _load_json_inventory(STATE / 'worktrees.json')
    worktrees_ok, _ = _inventory_is_usable(
        worktrees_data, CANDIDATE_INVENTORY_MAX_AGE_SECONDS, require_observed_at=False, require_ok_status=False
    ) if worktrees_data is not None else (False, 'missing')
    previous = worktrees_data.get('items', []) if worktrees_ok and isinstance(worktrees_data.get('items'), list) else []
    large_path_anchors, large_path_discovery = _discover_large_path_git_anchors()
    anchors = dict.fromkeys([
        *repos,
        *(row.get('path', '') for row in previous if isinstance(row, dict)),
        *large_path_anchors,
    ])
    roots, failures, seen = [], [], set()
    failed_count = 0
    deadline = time.monotonic() + 30
    all_anchors = list(anchors)
    anchors_truncated = len(all_anchors) > MAX_CANDIDATE_ROOTS
    anchors = all_anchors[:MAX_CANDIDATE_ROOTS]
    deadline_truncated = False
    anchor_failed = False
    for index, anchor in enumerate(anchors):
        if time.monotonic() >= deadline:
            deadline_truncated = True
            remaining = anchors[index:]
            failures.extend(str(item) for item in remaining[:50])
            failed_count += len(remaining)
            break
        path = Path(anchor)
        if not path.is_absolute() or _has_forbidden_path_component(path):
            continue
        try:
            if path.is_symlink() or not path.is_dir():
                continue
        except OSError:
            failures.append(str(path))
            failed_count += 1
            anchor_failed = True
            continue
        try:
            common = command(['/usr/bin/git', '-C', str(path), 'rev-parse', '--path-format=absolute', '--git-common-dir'], timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            failures.append(str(path))
            failed_count += 1
            anchor_failed = True
            continue
        if common.returncode:
            # Anchors can include ordinary parent directories (for example
            # ~/Documents/Codex). They are not failed Git scans and should not
            # make the inventory look incomplete.
            if 'not a git repository' in (common.stderr or '').lower():
                continue
            failures.append(str(path))
            failed_count += 1
            anchor_failed = True
            continue
        key = common.stdout.strip()
        if key in seen:
            continue
        seen.add(key)
        try:
            result = command(['/usr/bin/git', '-C', str(path), 'worktree', 'list', '--porcelain', '-z'], timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            failures.append(str(path))
            failed_count += 1
            anchor_failed = True
            continue
        if result.returncode:
            failures.append(str(path))
            failed_count += 1
            anchor_failed = True
            continue
        for field in result.stdout.split('\0'):
            if field.startswith('worktree '):
                root = Path(field[9:])
                if root.is_absolute() and root.is_dir() and not root.is_symlink():
                    resolved_root = root.resolve()
                    if _is_allowed_git_root(resolved_root):
                        roots.append(str(resolved_root))
    large_path_truncated = bool(large_path_discovery.get('truncated'))
    truncation_reasons = []
    _extend_truncation_reasons(truncation_reasons, large_path_discovery.get('truncationReasons'))
    if anchors_truncated:
        _record_truncation_reason(truncation_reasons, 'refresh_anchor_cap')
    if deadline_truncated:
        _record_truncation_reason(truncation_reasons, 'refresh_deadline')
    if anchor_failed:
        _record_truncation_reason(truncation_reasons, 'refresh_anchor_failed')
    truncated = large_path_truncated or anchors_truncated or deadline_truncated
    incomplete = bool(failed_count) or truncated
    return {'observedAt': datetime.datetime.now().astimezone().isoformat(),
            'items': [{'path': p} for p in dict.fromkeys(roots)],
            'failedAnchors': failures[:50], 'failedAnchorCount': failed_count,
            'incomplete': incomplete,
            'truncated': truncated,
            'truncationReasons': truncation_reasons,
            'largePathDiscovery': large_path_discovery}


def describe(path, root=None):
    value = str(path)
    if path.name == 'node_modules':
        project_dir = path.parent
        lockfile, from_ancestor = _find_node_lockfile(project_dir, root, require_workspace_for_ancestor=False)
        lock_name = lockfile.name if lockfile is not None else ''
        base_tool = (
            'npm ci' if lock_name == 'package-lock.json' else
            'pnpm install --frozen-lockfile' if lock_name == 'pnpm-lock.yaml' else
            'bun install --frozen-lockfile' if lock_name in {'bun.lock', 'bun.lockb'} else
            'yarn install --frozen-lockfile'
        )
        tool = f'워크스페이스 루트에서 {base_tool}' if from_ancestor else base_tool
        evidence = f'package.json + {lock_name} + git-ignored' if lock_name else 'lockfile + git-ignored'
        return {'kind': 'dependencies', 'rebuild': tool,
                'impact': '다음 개발 실행 전 의존성 재설치와 네트워크가 필요합니다.',
                'evidence': evidence}
    if (path.name in CARGO_INTERMEDIATE_SUBDIRS
            and path.parent.name in CARGO_PROFILES
            and path.parent.parent.name == 'target'):
        profile = path.parent.name
        if 'src-tauri/target/' in value:
            rebuild = '프로젝트의 기존 Cargo/Tauri 빌드 명령'
        else:
            rebuild = 'cargo build --release' if profile == 'release' else 'cargo build'
        return {'kind': 'Rust compiler cache', 'rebuild': rebuild,
                'impact': '다음 빌드가 느려집니다. 설치 앱과 release/bundle 최종 산출물은 보존합니다.',
                'evidence': 'Cargo.toml + Cargo.lock/target marker + git-ignored'}
    if path.name == '.build':
        return {'kind': 'SwiftPM build cache', 'rebuild': '패키지 디렉터리에서 swift build',
                'impact': '다음 SwiftPM 빌드·테스트 시 의존성과 모듈을 다시 컴파일합니다. 소스와 Package.swift는 보존합니다.',
                'evidence': 'Package.swift + SwiftPM marker + git-ignored'}
    if path.name == 'cache' and path.parent.name == '.next':
        return {'kind': 'Next.js build cache', 'rebuild': '프로젝트의 기존 Next.js 빌드 명령 (next build)',
                'impact': '다음 Next.js 빌드의 증분 캐시가 비워져 첫 빌드가 느려집니다. 소스·설정·standalone 산출물은 보존합니다.',
                'evidence': 'package.json + Next.js manifest + lockfile + git-ignored'}
    if path.name == 'Index.noindex':
        evidence = 'Xcode DerivedData Index.noindex' if root is None else 'Xcode build Index.noindex + git-ignored'
        return {'kind': 'Xcode index cache', 'rebuild': 'Xcode에서 프로젝트를 열면 인덱스를 자동으로 다시 생성합니다.',
                'impact': '다음 Xcode 열기 시 코드 자동완성·검색 인덱싱이 잠시 느려집니다. 소스·Products·아카이브는 보존합니다.',
                'evidence': evidence}
    if '.code_sign_clone/' in value:
        return {'kind': 'browser signing clone', 'rebuild': '브라우저가 필요할 때 다시 생성',
                'impact': '공유 블록으로 실제 회수량이 거의 없을 수 있습니다.'}
    return {'kind': 'compiler or download cache', 'rebuild': '프로젝트의 기존 빌드/의존성 설치 명령',
            'impact': '다음 빌드나 다운로드가 느려질 수 있습니다.'}


def _safe_relative_candidate_path(root, relative_name, root_dev):
    target_path = root / relative_name
    current = root
    for part in Path(relative_name).parts:
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            return target_path
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode) or st.st_dev != root_dev:
            return None
        try:
            if current.resolve() != current:
                return None
        except OSError:
            return None
    return target_path


class _CandidateScanResult(dict):
    """Dict of candidate paths -> owning repo root carrying bounded-scan completeness metadata."""

    def __init__(self, mapping=(), *, scan_summary=None):
        super().__init__(mapping)
        self.scan_summary = dict(scan_summary) if isinstance(scan_summary, dict) else {
            'status': 'ok',
            'truncated': False,
            'incomplete': False,
            'truncationReasons': [],
        }
        self.scan_summary['truncationReasons'] = _normalize_truncation_reasons(
            self.scan_summary.get('truncationReasons')
        )
        self.truncated = bool(self.scan_summary.get('truncated', False))
        self.incomplete = bool(self.scan_summary.get('incomplete', self.truncated))
        self.truncation_reasons = list(self.scan_summary['truncationReasons'])


def candidates():
    inventory_path = STATE / 'candidate-roots.json'
    source_path = inventory_path if inventory_path.exists() or inventory_path.is_symlink() else STATE / 'worktrees.json'
    inventory_data = _load_json_inventory(source_path)
    inventory_ok, inventory_status = _inventory_is_usable(
        inventory_data, CANDIDATE_INVENTORY_MAX_AGE_SECONDS, require_observed_at=False, require_ok_status=False
    ) if inventory_data is not None else (False, 'missing')
    rows = inventory_data.get('items', []) if inventory_ok and isinstance(inventory_data.get('items'), list) else []
    inventory_truncated = bool(
        isinstance(inventory_data, dict)
        and (
            inventory_data.get('truncated')
            or (isinstance(inventory_data.get('largePathDiscovery'), dict)
                and inventory_data['largePathDiscovery'].get('truncated'))
        )
    )
    upstream_reasons = []
    if isinstance(inventory_data, dict):
        _extend_truncation_reasons(upstream_reasons, inventory_data.get('truncationReasons'))
        if isinstance(inventory_data.get('largePathDiscovery'), dict):
            _extend_truncation_reasons(upstream_reasons, inventory_data['largePathDiscovery'].get('truncationReasons'))
    if inventory_status == 'incomplete':
        _record_truncation_reason(upstream_reasons, 'upstream_inventory_incomplete')
    elif inventory_truncated and not upstream_reasons:
        _record_truncation_reason(upstream_reasons, 'upstream_inventory_truncated')
    result = {HOME / name: None for name in CACHES}
    rows_truncated = len(rows) > MAX_CANDIDATE_ROOTS
    scan_budget = {
        'deadline': time.monotonic() + MAX_PROJECT_SCAN_SECONDS,
        'total_entries': 0,
        'truncated': rows_truncated,
        'reasons': ['candidate_root_cap'] if rows_truncated else [],
    }

    def _on_base_walk_error(_exc):
        _mark_budget_truncated(scan_budget, 'candidate_walk_error')

    scanned_root_count = 0
    for row in rows[:MAX_CANDIDATE_ROOTS]:
        if not isinstance(row, dict) or not isinstance(row.get('path'), str):
            continue
        root = Path(row['path'])
        if not _is_allowed_git_root(root):
            continue
        try:
            root_dev = root.lstat().st_dev
        except OSError:
            continue
        scanned_root_count += 1
        if _is_real_file(root / 'mach') and _is_real_file(root / 'moz.configure'):
            try:
                for child in root.iterdir():
                    if (MOZILLA_OBJDIR_NAME.fullmatch(child.name)
                            and _is_real_dir(child, expected_dev=root_dev)
                            and _is_real_file(child / '.mozconfig.json')
                            and _is_real_file(child / 'config.status')):
                        result[child] = root
            except OSError:
                _mark_budget_truncated(scan_budget, 'mozilla_objdir_root_read_error')
        for name in RELATIVE:
            if Path(name).name == 'node_modules' and not any(_is_real_file(root / Path(name).parent / lock) for lock in NODE_LOCKFILES):
                continue
            target_path = _safe_relative_candidate_path(root, name, root_dev)
            if target_path is None:
                continue
            result[target_path] = root
        for base in ('build', 'ios/build', 'mobile/ios/build', 'VeliMac/build'):
            hit_time = time.monotonic() >= scan_budget['deadline']
            hit_total_entries = scan_budget['total_entries'] >= MAX_PROJECT_SCAN_TOTAL_ENTRIES
            if hit_time or hit_total_entries:
                if hit_time:
                    _mark_budget_truncated(scan_budget, 'candidate_time_budget')
                if hit_total_entries:
                    _mark_budget_truncated(scan_budget, 'candidate_total_entry_budget')
                break
            base_path = root / base
            if not _is_real_dir(base_path, expected_dev=root_dev):
                continue
            base_entries = 0
            for directory, names, files in os.walk(base_path, followlinks=False, onerror=_on_base_walk_error):
                hit_time = time.monotonic() >= scan_budget['deadline']
                hit_root_entries = base_entries >= MAX_PROJECT_SCAN_ENTRIES_PER_ROOT
                hit_total_entries = scan_budget['total_entries'] >= MAX_PROJECT_SCAN_TOTAL_ENTRIES
                if hit_time or hit_root_entries or hit_total_entries:
                    if hit_time:
                        _mark_budget_truncated(scan_budget, 'candidate_time_budget')
                    if hit_root_entries:
                        _mark_budget_truncated(scan_budget, 'candidate_root_entry_budget')
                    if hit_total_entries:
                        _mark_budget_truncated(scan_budget, 'candidate_total_entry_budget')
                    names[:] = []
                    break
                parent = Path(directory)
                if parent != base_path and (not _is_real_dir(parent, expected_dev=root_dev) or not parent.is_relative_to(root)):
                    names[:] = []
                    continue
                if len(parent.relative_to(base_path).parts) > 5:
                    names[:] = []
                    continue
                names.sort()
                entry_count = len(names) + len(files)
                base_entries += entry_count
                scan_budget['total_entries'] += entry_count
                hit_time = time.monotonic() >= scan_budget['deadline']
                hit_root_entries = base_entries > MAX_PROJECT_SCAN_ENTRIES_PER_ROOT
                hit_total_entries = scan_budget['total_entries'] > MAX_PROJECT_SCAN_TOTAL_ENTRIES
                if hit_time or hit_root_entries or hit_total_entries:
                    if hit_time:
                        _mark_budget_truncated(scan_budget, 'candidate_time_budget')
                    if hit_root_entries:
                        _mark_budget_truncated(scan_budget, 'candidate_root_entry_budget')
                    if hit_total_entries:
                        _mark_budget_truncated(scan_budget, 'candidate_total_entry_budget')
                    names[:] = []
                    break
                for name in list(names):
                    child = parent / name
                    lowered = name.lower()
                    if child.is_symlink() or lowered in FORBIDDEN_PATH_PARTS_LOWER:
                        names.remove(name)
                        continue
                    if name in XCODE_CACHE_NAMES:
                        if _is_real_dir(child, expected_dev=root_dev):
                            result[child] = root
                        names.remove(name)
                    elif name in {'Products', 'retained'} or lowered.endswith(SKIP_BUNDLE_SUFFIXES_LOWER):
                        names.remove(name)
                    else:
                        try:
                            st = child.lstat()
                            if not stat.S_ISDIR(st.st_mode) or st.st_dev != root_dev:
                                names.remove(name)
                        except OSError:
                            names.remove(name)
        result.update(_discover_repo_outputs(root, scan_budget))
    gradle = HOME / '.gradle/caches'
    for version in gradle.iterdir() if _is_real_dir(gradle) else []:
        if _is_real_dir(version) and version.name.replace('.', '').isdigit():
            transforms = version / 'transforms'
            if not transforms.is_symlink():
                result[transforms] = None
    derived = HOME / 'Library/Developer/Xcode/DerivedData'
    derived_projects = sorted(derived.iterdir()) if _is_real_dir(derived) else []
    if len(derived_projects) > 100:
        _mark_budget_truncated(scan_budget, 'derived_data_project_cap')
    for project in derived_projects[:100]:
        if _is_real_dir(project):
            inter = project / 'Build/Intermediates.noindex'
            if not inter.is_symlink():
                result[inter] = None
            idx = project / 'Index.noindex'
            if _is_real_dir(idx):
                result[idx] = None
    result.update(clone_candidates())
    scan_truncated = bool(scan_budget['truncated'])
    truncated = scan_truncated or inventory_truncated
    incomplete = truncated or inventory_status == 'incomplete'
    scan_status = 'truncated' if truncated else ('incomplete' if incomplete else 'ok')
    truncation_reasons = []
    _extend_truncation_reasons(truncation_reasons, upstream_reasons)
    _extend_truncation_reasons(truncation_reasons, scan_budget.get('reasons'))
    scan_summary = {
        'status': scan_status,
        'inventoryStatus': inventory_status,
        'scannedRootCount': scanned_root_count,
        'visitedEntries': scan_budget['total_entries'],
        'truncated': truncated,
        'incomplete': incomplete,
        'truncationReasons': truncation_reasons,
    }
    return _CandidateScanResult(result, scan_summary=scan_summary)


def clone_candidates():
    location = command(['/usr/bin/getconf', 'DARWIN_USER_TEMP_DIR'])
    temporary = location.stdout.strip()
    if location.returncode or not temporary:
        return {}
    root = Path(temporary).resolve().parent / 'X'
    if not str(root).startswith('/private/var/folders/'):
        return {}
    result = {}
    for identifier, app in (('at.studio.AsideBrowser', 'Aside'), ('com.google.Chrome', 'Google Chrome')):
        parent = root / (identifier + '.code_sign_clone')
        installed = Path('/Applications') / (app + '.app') / 'Contents/Info.plist'
        if not parent.is_dir() or parent.is_symlink() or parent.stat().st_uid != os.getuid():
            continue
        try:
            if plistlib.loads(installed.read_bytes()).get('CFBundleIdentifier', '').lower() != identifier.lower():
                continue
            children = sorted((p for p in parent.iterdir() if p.is_dir() and not p.is_symlink()
                               and p.name.startswith('code_sign_clone.') and p.stat().st_uid == os.getuid()),
                              key=lambda p: p.stat().st_mtime, reverse=True)
            for path in children[2:]:  # Keep two newest clones as well as every open clone.
                entries = list(path.iterdir())
                if len(entries) != 1 or entries[0].name != app + '.app.bundle':
                    continue
                info = plistlib.loads((entries[0] / 'Contents/Info.plist').read_bytes())
                if info.get('CFBundleIdentifier', '').lower() == identifier.lower():
                    result[path] = None
        except (OSError, ValueError, plistlib.InvalidFileException):
            continue
    return result


def fingerprint(path):
    if not path.is_dir() or path.is_symlink() or path.resolve() != path:
        raise ValueError('실제 생성물 디렉터리만 정리할 수 있습니다.')
    device = path.stat().st_dev
    digest = hashlib.sha256()
    # Metadata only; links are unlinked with the tree, never followed.
    for p in [path, *sorted(path.rglob('*'))]:
        st = p.lstat()
        if p.name == '.git' or st.st_dev != device:
            raise ValueError('저장소 또는 다른 볼륨이 포함되어 보존합니다.')
        digest.update(str((str(p.relative_to(path)), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)).encode())
    return digest.hexdigest()


def open_files():
    usage = command(['/usr/sbin/lsof', '-n', '-P', '-Fn'], timeout=30)
    names = [line[1:] for line in usage.stdout.splitlines() if line.startswith('n/')]
    if usage.returncode or usage.stderr.strip() or not names:
        raise ValueError('열린 파일 목록을 확인하지 못해 보존합니다.')
    return names


def verified_backup_receipt(path, identity, receipt):
    if not isinstance(receipt, dict):
        return False
    try:
        rows = json.loads((STATE / 'generated-backups.json').read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(rows, list):
        return False
    return any(
        row == receipt and row.get('verified') is True
        and row.get('sourcePath') == str(path)
        and row.get('sourceIdentity') == identity
        and row.get('remote') == 'spacekeeper_backup_file'
        and isinstance(row.get('sha256'), str)
        and re.fullmatch(r'[0-9a-f]{64}', row['sha256'])
        and isinstance(row.get('bytes'), int) and row['bytes'] > 0
        for row in rows if isinstance(row, dict)
    )


def protected_task_roots(tasks):
    if not isinstance(tasks, dict) or tasks.get('status') != 'ok' or not isinstance(tasks.get('items'), list):
        raise ValueError('현재 미완료 작업 목록을 확인하지 못해 보존합니다.')
    roots, unknown = [], []
    for task in tasks['items']:
        if not isinstance(task, dict):
            unknown.append(task)
            continue
        repo = task.get('repo')
        if not isinstance(repo, str) or not repo or not Path(repo).is_absolute():
            unknown.append(task)
            continue
        roots.append(Path(repo).resolve())
    return roots, unknown


def task_mentions_path(task, path, root):
    relative = path.relative_to(root).as_posix()
    fields = ('task', 'title', 'blocker', 'next', 'repo', 'path', 'paths', 'files')
    text = ' '.join(str(task.get(field) or '') for field in fields).lower()
    if str(path).lower() in text or relative.lower() in text:
        return True
    for field in ('path', 'paths', 'files', 'ownedPaths', 'changedPaths'):
        values = task.get(field, [])
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, str) or not value:
                continue
            candidate = Path(value).expanduser()
            if not candidate.is_absolute():
                continue
            if candidate == path or candidate in path.parents or path in candidate.parents:
                return True
    return False


def available(path, root, opened=None, tasks=None, backed_up_task_overlap=False):
    if tasks is not None:
        _, unknown_tasks = protected_task_roots(tasks)
    else:
        unknown_tasks = []
    if root is not None and tasks is not None:
        root = root.resolve()
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            relative = ''
        task_independent_cache = relative in TASK_INDEPENDENT_CACHES
        if unknown_tasks:
            root_str = str(root).lower()
            root_name = root.name.lower()
            pat = r'(?:\b|_)' + re.escape(root_name) + r'(?:\b|_)'
            for task in unknown_tasks:
                if not isinstance(task, dict) or not any(task.get(f) for f in ('task', 'title', 'blocker', 'next')):
                    raise ValueError('미완료 작업 기록에 저장소 경로가 없어 관련 캐시를 보존합니다.')
                if task_mentions_path(task, path, root):
                    raise ValueError('미완료 작업 기록에 저장소 경로가 없어 관련 캐시를 보존합니다.')
                if not task_independent_cache:
                    text = ' '.join(str(task.get(f) or '') for f in ('task', 'title', 'blocker', 'next', 'repo')).lower()
                    if root_str in text or re.search(pat, text):
                        raise ValueError('미완료 작업 기록에 저장소 경로가 없어 관련 캐시를 보존합니다.')
        for task in tasks.get('items', []):
            if not isinstance(task, dict) or not isinstance(task.get('repo'), str) or not task['repo']:
                continue
            repo = Path(task['repo']).resolve()
            repo_overlap = repo == root or repo in root.parents or root in repo.parents
            if (repo_overlap and (not task_independent_cache or task_mentions_path(task, path, root))
                    and not backed_up_task_overlap):
                raise ValueError('미완료 작업의 저장소와 겹쳐 관련 캐시를 보존합니다.')
    if path.parent.name not in {'at.studio.AsideBrowser.code_sign_clone', 'com.google.Chrome.code_sign_clone'}:
        procs = command(['/bin/ps', '-axo', 'pid=,comm='])
        if procs.returncode:
            raise ValueError('빌드 프로세스 상태를 확인하지 못해 보존합니다.')
        for line in procs.stdout.splitlines():
            fields = line.strip().split(None, 1)
            if len(fields) != 2 or Path(fields[1]).name not in MONITORED_BUILD_TOOLS:
                continue
            tool = Path(fields[1]).name
            if root is not None:
                value = str(path.relative_to(root))
                family = ({'node', 'npm', 'npx', 'pnpm', 'yarn', 'bun'}
                          if path.name == 'node_modules' or (path.name == 'cache' and path.parent.name == '.next') else
                          {'swift', 'swift-build', 'swift-package', 'swiftc', 'swift-frontend', 'clang', 'clang++', 'xcodebuild'}
                          if path.name == '.build' else
                          {'cargo', 'rustc', 'clang', 'clang++', 'swiftc', 'swift-frontend', 'xcodebuild'} if 'target/' in value else
                          {'dart', 'flutter'} if '.dart_tool/flutter_build' in value else
                          {'java', 'gradle', 'dart', 'flutter'} if 'build/app/intermediates' in value else
                          {'xcodebuild', 'swiftc', 'swift-frontend', 'clang', 'clang++', 'dart', 'flutter'})
                if tool not in family:
                    continue
            if tool == 'node':
                arguments = command(['/bin/ps', '-p', fields[0], '-o', 'args='])
                if arguments.returncode:
                    raise ValueError('Node 프로세스 종류를 확인하지 못해 보존합니다.')
                node_args = arguments.stdout
                if root is None and not (
                    any(name in node_args for name in ('npm-cli.js', 'npx-cli.js', 'pnpm.cjs', 'yarn.js', '/bin/npm', '/bin/npx', '/bin/pnpm', '/bin/yarn'))
                    or any(Path(token).name in {'npm', 'npx', 'pnpm', 'yarn'} for token in node_args.split()[:3])
                ):
                    continue
            if Path(fields[1]).name == 'swift-frontend':
                arguments = command(['/bin/ps', '-p', fields[0], '-o', 'args='])
                if arguments.returncode:
                    raise ValueError('Swift 프로세스 종류를 확인하지 못해 보존합니다.')
                # ps exposes a display string, not argv quoting. An unmatched
                # quote in a source path must not abort the safety review.
                if re.search(r'(?:^|\s)-interpret(?:\s|$)', arguments.stdout):
                    continue  # A running Swift script is not a repository build; open-file checks still apply.
            if root is None:
                tool = Path(fields[1]).name
                family = ({'java', 'gradle'} if HOME / '.gradle/caches' in path.parents else
                          {'npm', 'npx', 'pnpm', 'yarn', 'node'} if HOME / '.npm' in path.parents else
                          {'cargo', 'rustc'} if HOME / '.cargo' in path.parents else
                          {'xcodebuild', 'swiftc', 'swift-frontend', 'clang', 'clang++'} if HOME / 'Library/Developer/Xcode' in path.parents else None)
                if family is not None and tool not in family:
                    continue
                raise ValueError('빌드 또는 의존성 작업이 있어 공유 캐시를 보존합니다.')
            cwd = command(['/usr/sbin/lsof', '-a', '-p', fields[0], '-d', 'cwd', '-Fn'])
            directories = [Path(v[1:]) for v in cwd.stdout.splitlines() if v.startswith('n/')]
            if cwd.returncode or not directories:
                try:
                    os.kill(int(fields[0]), 0)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    pass
                raise ValueError('빌드 프로세스의 소유 경로를 확인하지 못해 보존합니다.')
            if tool == 'node' and not any(p == root or root in p.parents for p in directories) and str(root) not in arguments.stdout:
                continue
            if any(p == root or root in p.parents or p in root.parents for p in directories):
                raise ValueError('이 저장소의 빌드가 진행 중이거나 소유 경로를 확인하지 못해 보존합니다.')
    leases = command([str(HOME / '.codex/bin/agent-coord'), 'status'])
    if leases.returncode or (root and str(root) in leases.stdout):
        raise ValueError('활성 작업 소유권이 있어 보존합니다.')
    if root:
        rel = str(path.relative_to(root))
        tracked = command(['/usr/bin/git', '-C', str(root), 'ls-files', '--', rel])
        ignored = command(['/usr/bin/git', '-C', str(root), 'check-ignore', '-q', rel])
        if tracked.returncode or tracked.stdout.strip() or ignored.returncode:
            raise ValueError('Git이 관리하거나 생성물 제외 규칙이 없는 경로입니다.')
    # Clone executables share hard-link inodes: preserve actual open paths, not unrelated aliases.
    opened = open_files() if opened is None else opened
    if any(name == str(path) or name.startswith(str(path) + '/') for name in opened):
        raise ValueError('현재 사용 중인 경로라 보존합니다.')


def safety_summary(tasks, preserved):
    task_rows = tasks.get('items', []) if isinstance(tasks, dict) and isinstance(tasks.get('items'), list) else []
    missing_repo_count = sum(
        not isinstance(task, dict) or not isinstance(task.get('repo'), str)
        or not task.get('repo') or not Path(task['repo']).is_absolute()
        for task in task_rows
    )
    reasons = [str(row.get('reason', '')) for row in preserved if isinstance(row, dict)]
    return {'openTaskCount': len(task_rows), 'missingRepoTaskCount': missing_repo_count,
            'overlapPreservedCount': sum('미완료 작업의 저장소와 겹쳐' in reason for reason in reasons),
            'missingRepoPreservedCount': sum('저장소 경로가 없어' in reason for reason in reasons)}


def review(tasks, only_paths=None):
    rows, preserved = [], []
    opened = open_files()
    allowed = candidates()
    raw_scan_summary = getattr(allowed, 'scan_summary', None)
    if isinstance(raw_scan_summary, dict):
        scan_summary = dict(raw_scan_summary)
        truncated = bool(scan_summary.get('truncated', False))
        incomplete = bool(scan_summary.get('incomplete', truncated))
        truncation_reasons = _normalize_truncation_reasons(scan_summary.get('truncationReasons'))
        scan_summary['truncationReasons'] = truncation_reasons
    else:
        truncated = bool(getattr(allowed, 'truncated', False))
        incomplete = bool(getattr(allowed, 'incomplete', truncated))
        truncation_reasons = _normalize_truncation_reasons(getattr(allowed, 'truncation_reasons', None))
        scan_summary = {
            'status': 'truncated' if truncated else ('incomplete' if incomplete else 'ok'),
            'truncated': truncated,
            'incomplete': incomplete,
            'truncationReasons': truncation_reasons,
        }
    if only_paths is None:
        selected = [(path, root) for path, root in allowed.items() if path.exists()]
    else:
        selected, seen = [], set()
        for raw_path in only_paths:
            if not isinstance(raw_path, str) or not raw_path or raw_path in seen:
                continue
            seen.add(raw_path)
            target = Path(raw_path)
            if not target.is_absolute():
                preserved.append({'path': raw_path, 'reason': '허용된 생성물 목록 밖의 경로입니다.'})
                continue
            if target.is_symlink() or not target.exists() or not target.is_dir():
                preserved.append({'path': raw_path, 'reason': '실제 생성물 디렉터리만 정리할 수 있습니다.'})
                continue
            try:
                resolved = target.resolve()
            except OSError as exc:
                preserved.append({'path': raw_path, 'reason': str(exc)[:160]})
                continue
            if resolved != target or str(resolved) != raw_path or target not in allowed:
                preserved.append({'path': raw_path, 'reason': '허용된 생성물 목록 밖의 경로입니다.'})
                continue
            selected.append((target, allowed[target]))
    for path, root in selected:
        backup_required = False
        try:
            try:
                available(path, root, opened, tasks)
            except ValueError as exc:
                mozilla_objdir = (
                    root is not None and path.parent == root
                    and MOZILLA_OBJDIR_NAME.fullmatch(path.name)
                    and _is_real_file(root / 'mach') and _is_real_file(root / 'moz.configure')
                    and _is_real_file(path / '.mozconfig.json') and _is_real_file(path / 'config.status')
                )
                if not mozilla_objdir or str(exc) != '미완료 작업의 저장소와 겹쳐 관련 캐시를 보존합니다.':
                    raise
                available(path, root, opened, tasks, backed_up_task_overlap=True)
                backup_required = True
            identity = fingerprint(path)
            size = command(['/usr/bin/du', '-sk', str(path)])
            if size.returncode:
                raise ValueError('크기를 확인하지 못했습니다.')
            rows.append({'path': str(path), 'repo': str(root) if root else None,
                         'allocatedBytes': int(size.stdout.split()[0]) * 1024, 'sharedBlocksPossible': '.code_sign_clone/' in str(path), 'identity': identity,
                         'backupRequired': backup_required, **describe(path, root)})
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            preserved.append({'path': str(path), 'reason': str(exc)[:160]})
    rows.sort(key=lambda r: r['allocatedBytes'], reverse=True)
    return {'observedAt': datetime.datetime.now().astimezone().isoformat(), 'created': time.time(),
            'items': rows, 'preserved': preserved, 'estimatedBytes': sum(r['allocatedBytes'] for r in rows if not r['sharedBlocksPossible']),
            'sharedLogicalBytes': sum(r['allocatedBytes'] for r in rows if r['sharedBlocksPossible']),
            'incomplete': incomplete,
            'truncated': truncated,
            'truncationReasons': truncation_reasons,
            'candidateScan': scan_summary,
            'safetySummary': safety_summary(tasks, preserved),
            'note': '재생성 가능한 다운로드·의존성·컴파일 캐시만 포함합니다. APFS 실제 회수량은 다를 수 있습니다.'}


def apply(path, report, tasks, backup_receipt=None):
    try:
        protected_task_roots(tasks)
        if not 0 <= time.time() - report.get('created', 0) <= 1800:
            raise PreExecutionRefusalError('정리 계획이30분보다 오래됐습니다. 다시 검토하세요.')
        allowed = candidates()
        target = Path(path)
        row = next((r for r in report.get('items', []) if r['path'] == path), None)
        if target not in allowed or row is None:
            raise PreExecutionRefusalError('허용된 생성물 목록 밖의 경로입니다.')
        backup_verified = verified_backup_receipt(target, row['identity'], backup_receipt)
        if backup_receipt is not None and not backup_verified:
            raise PreExecutionRefusalError('원격 Space Keeper 백업을 다시 확인하지 못해 원본을 보존했습니다.')
        if row.get('backupRequired') and not backup_verified:
            raise PreExecutionRefusalError('이 작업 산출물은 검증된 Space Keeper 백업 후에만 정리할 수 있습니다.')
        available(target, allowed[target], tasks=tasks, backed_up_task_overlap=backup_verified)
        try:
            current_identity = fingerprint(target)
        except OSError as exc:
            raise PreExecutionRefusalError('검토 이후 생성물이 변경되어 보존합니다.') from exc
        if current_identity != row['identity']:
            raise PreExecutionRefusalError('검토 이후 생성물이 변경되어 보존합니다.')
        stage = HOME / 'Desktop/삭제할 파일/SpaceSteward-generated'
        stage.mkdir(parents=True, exist_ok=True)
        if stage.is_symlink() or stage.resolve() != stage or stage.stat().st_dev != target.stat().st_dev:
            raise PreExecutionRefusalError('같은 볼륨의 안전한 임시 정리 위치를 확인하지 못했습니다.')
        destination = stage / (hashlib.sha256(path.encode()).hexdigest()[:12] + '-' + str(time.time_ns()))
        before = shutil.disk_usage('/System/Volumes/Data').free
    except PreExecutionRefusalError:
        raise
    except ValueError as exc:
        raise PreExecutionRefusalError(str(exc)) from exc
    receipt = {'path': path, 'at': datetime.datetime.now().astimezone().isoformat(),
               'freeBefore': before, 'status': 'staged', 'stagedPath': str(destination)}
    target.rename(destination)
    log = STATE / 'generated-cleanups.jsonl'
    with log.open('a') as f:
        f.write(json.dumps(receipt, ensure_ascii=False) + '\n')
    shutil.rmtree(destination)
    receipt.update(status='deleted', freeAfter=shutil.disk_usage('/System/Volumes/Data').free)
    with log.open('a') as f:
        f.write(json.dumps(receipt, ensure_ascii=False) + '\n')
    return receipt
