#!/usr/bin/env python3
"""Fast, deterministic auto-headroom maintenance for Space Steward & disk-headroom-guard."""
import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import space_watchdog
import steward

HOME = Path.home()
TARGET_FLOOR_GIB = 40.0
GIB = 1024 ** 3


def _free_gib():
    return shutil.disk_usage('/System/Volumes/Data').free / GIB


def _open_paths_snapshot():
    res = subprocess.run(['/usr/sbin/lsof', '-n', '-P', '-Fn'], capture_output=True, text=True, timeout=20)
    if res.returncode != 0 and not res.stdout:
        return None
    return {line[1:] for line in res.stdout.splitlines() if line.startswith('n/')}


def _is_open(path_str, opened):
    if opened is None:
        return True
    prefix = path_str.rstrip('/') + '/'
    return any(p == path_str or p.startswith(prefix) for p in opened)


def _clear_dir_contents(path, opened):
    if not path.exists() or path.is_symlink() or not path.is_dir():
        return False
    if _is_open(str(path), opened):
        return False
    for child in list(path.iterdir()):
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    return True


def _archive_closed_logs(log_dir, pattern, archive_prefix, keep_newest, opened):
    drive_roots = sorted((HOME / 'Library/CloudStorage').glob('GoogleDrive-*/My Drive/appDev_backups'))
    backup_dir = drive_roots[0] if drive_roots else (HOME / 'Desktop/SpaceKeeper_Backups')
    index_file = HOME / 'appDev/AI_RESTORE_INDEX.md'
    if not log_dir.is_dir() or not backup_dir.is_dir():
        return 0
    files = sorted(log_dir.glob(pattern), key=lambda p: p.stat().st_mtime)
    if keep_newest and files:
        files = files[:-1]
    candidates = [f for f in files if f.is_file() and not _is_open(str(f), opened)]
    if not candidates:
        return 0
    total_bytes = sum(f.stat().st_size for f in candidates)
    if total_bytes < 50 * 1024 * 1024:
        return 0
    stamp = datetime.datetime.now().strftime('%Y-%m-%d-%H%M%S')
    arch = backup_dir / f'{archive_prefix}-{stamp}.tar.gz'
    subprocess.run(['/usr/bin/tar', '-czf', str(arch), '-C', str(log_dir), *[f.name for f in candidates]], check=True)
    subprocess.run(['/usr/bin/tar', '-tzf', str(arch)], check=True, stdout=subprocess.DEVNULL)
    sz_mb = arch.stat().st_size / (1024 ** 2)
    for f in candidates:
        f.unlink()
    if index_file.parent.is_dir():
        with index_file.open('a', encoding='utf-8') as fh:
            fh.write(f"\n## 자동 백업 ({stamp}) — {archive_prefix}\n- **백업 파일**: `{arch}` ({sz_mb:.1f} MiB, `tar -tzf` 무결성 검증 완료)\n- **복구 방법**: `tar -xzf \"{arch}\" -C \"{log_dir}\"`\n")
    return len(candidates)


def _evict_drive_archives():
    swift = '''
import Foundation
let fm = FileManager.default
let roots = [
    
]
let keys: Set<URLResourceKey> = [.isRegularFileKey, .isSymbolicLinkKey, .fileAllocatedSizeKey]
var evicted = 0
for r in roots {
    let url = URL(fileURLWithPath: r)
    guard let en = fm.enumerator(at: url, includingPropertiesForKeys: Array(keys), options: [.skipsHiddenFiles]) else { continue }
    for case let f as URL in en {
        guard let v = try? f.resourceValues(forKeys: keys),
              v.isRegularFile == true, v.isSymbolicLink != true,
              let a = v.fileAllocatedSize, a >= 52_428_800 else { continue }
        if (try? fm.evictUbiquitousItem(at: f)) != nil { evicted += 1 }
    }
}
print(evicted)
'''
    res = subprocess.run(['/usr/bin/swift', '-e', swift], capture_output=True, text=True, timeout=60)
    return int(res.stdout.strip().splitlines()[-1]) if res.returncode == 0 and res.stdout.strip() else 0


def _compact_jsonl(path, max_lines=200):
    if not path.is_file() or path.is_symlink():
        return False
    try:
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
        if len(lines) <= max_lines:
            return False
        kept = '\n'.join(lines[-max_lines:]) + '\n'
        tmp = path.with_suffix('.compact.tmp')
        tmp.write_text(kept, encoding='utf-8')
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def _write_agent_summary(state_dir, watchdog, maintain_result=None):
    summary = {
        'schemaVersion': 1,
        'updatedAt': datetime.datetime.now().astimezone().isoformat(),
        'freeGB': round(shutil.disk_usage('/System/Volumes/Data').free / 1e9, 2),
        'freeGiB': round(_free_gib(), 2),
        'watchdog': {
            'status': watchdog.get('status'),
            'baselineCount': watchdog.get('baselineCount', 0),
            'monitoredCount': watchdog.get('monitoredCount', 0),
            'anomalyCount': watchdog.get('anomalyCount', 0),
            'anomalies': watchdog.get('anomalies', [])[:10],
        },
        'lastMaintain': maintain_result,
        'serverlessUsage': {
            'status': 'spacekeeper status --json',
            'watchdog': 'spacekeeper watchdog --json',
            'maintain': 'spacekeeper maintain --json',
            'preview': 'spacekeeper cleanup preview --json',
        },
    }
    steward.save(Path(state_dir) / 'agent-summary.json', summary)


def run(force=False):
    before_gib = _free_gib()
    watchdog = space_watchdog.observe(steward.STATE)
    _compact_jsonl(steward.STATE / 'chat-logs.jsonl', max_lines=200)
    _compact_jsonl(steward.STATE / 'generated-cleanups.jsonl', max_lines=200)
    critical_regrowth = any(
        row.get('severity') == 'critical' and (row.get('regrowthBytes') or 0) > 0
        for row in watchdog.get('anomalies', [])
    )
    if not force and before_gib >= TARGET_FLOOR_GIB and not critical_regrowth:
        res = {'status': 'ok-skipped', 'freeBeforeGiB': round(before_gib, 2), 'freeAfterGiB': round(before_gib, 2), 'anomalies': len(watchdog.get('anomalies', []))}
        _write_agent_summary(steward.STATE, watchdog, res)
        return res

    opened = _open_paths_snapshot()
    cleared = []
    if opened is not None:
        safe_caches = [
            HOME / '.gradle/caches/8.14/transforms',
            HOME / 'Library/Developer/Xcode/DerivedData',
            HOME / '.cargo/registry/cache',
            HOME / '.npm/_cacache',
            HOME / 'Library/Application Support/Cursor/Cache',
            HOME / 'Library/Application Support/discord/Cache',
            HOME / 'Library/Caches/Google/Chrome',
        ]
        for d in safe_caches:
            if _clear_dir_contents(d, opened):
                cleared.append(str(d))
                space_watchdog.record_emptied(steward.STATE, str(d), reason='자동 헤드룸 유지')

    archived_4vpn = _archive_closed_logs(HOME / 'Library/Application Support/4VPN/Diagnostics', 'block-decisions-*.jsonl', '4VPN-Diagnostics', True, opened)
    archived_cli = _archive_closed_logs(HOME / '.gemini/antigravity-cli/log', '*', 'antigravity-cli-logs', False, opened)
    evicted = _evict_drive_archives()
    after_gib = _free_gib()
    res = {
        'status': 'maintained',
        'freeBeforeGiB': round(before_gib, 2),
        'freeAfterGiB': round(after_gib, 2),
        'cleared': cleared,
        'archived4VPN': archived_4vpn,
        'archivedCLILogs': archived_cli,
        'evictedDriveFiles': evicted,
    }
    _write_agent_summary(steward.STATE, watchdog, res)
    return res


if __name__ == '__main__':
    print(json.dumps(run(force='--force' in sys.argv), ensure_ascii=False))
