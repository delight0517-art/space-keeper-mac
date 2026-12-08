"""Track emptied-space baselines and detect abnormal storage regrowth or surges."""
import datetime
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

HOME = Path.home()
MAX_HISTORY = 90
REGROWTH_WARNING_BYTES = 150 * 1024 * 1024
REGROWTH_CRITICAL_BYTES = 500 * 1024 * 1024
DELTA_WARNING_BYTES = 300 * 1024 * 1024
DELTA_CRITICAL_BYTES = 1024 * 1024 * 1024
RATE_CRITICAL_BYTES_PER_HOUR = 200 * 1024 * 1024
MIN_RATE_DELTA_BYTES = 200 * 1024 * 1024


def default_buckets(home=None):
    base = Path(home or HOME)
    return [
        {'id': '4vpn-diagnostics', 'label': '4VPN Diagnostics 로그',
         'path': str(base / 'Library/Application Support/4VPN/Diagnostics'), 'emptiedBaseline': True},
        {'id': 'macqa-checkpoints', 'label': 'MacQA Checkpoints',
         'path': str(base / 'Library/Application Support/ai.skynet.harness.macqa/workspaces/.checkpoints'), 'emptiedBaseline': True},
        {'id': 'cursor-caches', 'label': 'Cursor 캐시',
         'path': str(base / 'Library/Application Support/Cursor/Cache'), 'emptiedBaseline': True},
        {'id': 'discord-caches', 'label': 'Discord 캐시',
         'path': str(base / 'Library/Application Support/discord/Cache'), 'emptiedBaseline': True},
        {'id': 'chrome-cache', 'label': 'Chrome 캐시',
         'path': str(base / 'Library/Caches/Google/Chrome'), 'emptiedBaseline': True},
        {'id': 'xcode-derived', 'label': 'Xcode DerivedData',
         'path': str(base / 'Library/Developer/Xcode/DerivedData'), 'emptiedBaseline': True},
        {'id': 'gradle-caches', 'label': 'Gradle 캐시',
         'path': str(base / '.gradle/caches'), 'emptiedBaseline': True},
        {'id': 'cargo-cache', 'label': 'Cargo 레지스트리 캐시',
         'path': str(base / '.cargo/registry/cache'), 'emptiedBaseline': True},
        {'id': 'qemu-workspaces', 'label': 'AI Virtual Display Manager (QEMU)',
         'path': str(base / 'Library/Application Support/AI Virtual Display Manager/QEMUWorkspaces'), 'emptiedBaseline': False},
        {'id': 'drivefs-cache', 'label': 'Google DriveFS 로컬 캐시',
         'path': str(base / 'Library/Application Support/Google/DriveFS'), 'emptiedBaseline': False},
        {'id': 'codex-sessions', 'label': 'Codex 세션 로그',
         'path': str(base / '.codex/sessions'), 'emptiedBaseline': False},
        {'id': 'codex-thread-db', 'label': 'Codex Thread DB',
         'path': str(base / '.codex/thread_history_1.sqlite'), 'emptiedBaseline': False},
        {'id': 'codex-archived', 'label': 'Codex 아카이브 세션',
         'path': str(base / '.codex/archived_sessions'), 'emptiedBaseline': False},
        {'id': 'gemini-antigravity', 'label': 'Antigravity 데이터',
         'path': str(base / '.gemini/antigravity'), 'emptiedBaseline': False},
        {'id': 'hermes-home', 'label': 'Hermes 데이터',
         'path': str(base / '.hermes'), 'emptiedBaseline': False},
        {'id': 'claude-home', 'label': 'Claude 데이터',
         'path': str(base / '.claude'), 'emptiedBaseline': False},
        {'id': 'user-caches', 'label': '사용자 Library/Caches',
         'path': str(base / 'Library/Caches'), 'emptiedBaseline': False},
    ]


def _ledger_path(state_dir):
    return Path(state_dir) / 'reclaimed-space-watchdog.json'


def _read_ledger(state_dir):
    path = _ledger_path(state_dir)
    if not path.exists() or path.is_symlink():
        return {'schemaVersion': 1, 'baselines': {}, 'history': []}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError('invalid ledger')
        data.setdefault('schemaVersion', 1)
        data.setdefault('baselines', {})
        data.setdefault('history', [])
        return data
    except (OSError, ValueError, json.JSONDecodeError):
        return {'schemaVersion': 1, 'baselines': {}, 'history': []}


def _save_ledger(state_dir, data):
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = _ledger_path(state_dir)
    fd, tmp = tempfile.mkstemp(prefix='.watchdog-', dir=state_dir)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write('\n')
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def measure_bytes(target_path, timeout=8):
    path = Path(target_path)
    if not path.exists() or path.is_symlink():
        return 0
    if path.is_file():
        try:
            st = path.stat()
            return st.st_blocks * 512 if st.st_blocks else st.st_size
        except OSError:
            return 0
    try:
        res = subprocess.run(['/usr/bin/du', '-skx', str(path)],
                             capture_output=True, text=True, timeout=timeout)
        if res.returncode == 0 and res.stdout.strip():
            return int(res.stdout.split()[0]) * 1024
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def _fmt_size(num_bytes):
    abs_val = abs(num_bytes)
    if abs_val >= 1024 ** 3:
        return f'{num_bytes / (1024 ** 3):.2f} GiB'
    if abs_val >= 1024 ** 2:
        return f'{num_bytes / (1024 ** 2):.1f} MiB'
    return f'{num_bytes / 1024:.0f} KiB'


def record_emptied(state_dir, target_path, label=None, reason='정리됨', measured_bytes=None):
    """Record a path as recently emptied so future regrowth is flagged."""
    p = str(Path(target_path).expanduser())
    if measured_bytes is None:
        measured_bytes = measure_bytes(p)
        if measured_bytes is None:
            measured_bytes = 0
    data = _read_ledger(state_dir)
    now_iso = datetime.datetime.now().astimezone().isoformat()
    data['baselines'][p] = {
        'path': p,
        'label': label or Path(p).name or p,
        'baselineBytes': int(measured_bytes),
        'baselineAt': now_iso,
        'reason': str(reason)[:160],
    }
    _save_ledger(state_dir, data)
    return data['baselines'][p]


def observe(state_dir, home=None, buckets=None):
    """Measure monitored & emptied paths, update history, and detect abnormal surges."""
    data = _read_ledger(state_dir)
    now_ts = time.time()
    now_iso = datetime.datetime.now().astimezone().isoformat()
    bucket_list = list(buckets if buckets is not None else default_buckets(home))

    # Include any extra baselines recorded via generated-clean / cleanup
    known_paths = {b['path'] for b in bucket_list}
    for path_str, row in data.get('baselines', {}).items():
        if path_str not in known_paths:
            bucket_list.append({
                'id': 'emptied-' + str(abs(hash(path_str)) % 1000000),
                'label': row.get('label') or Path(path_str).name,
                'path': path_str,
                'emptiedBaseline': True,
            })

    # Seed default emptied baselines on first run if not yet recorded
    for b in bucket_list:
        if b.get('emptiedBaseline') and b['path'] not in data['baselines']:
            size = measure_bytes(b['path'])
            if size is not None:
                data['baselines'][b['path']] = {
                    'path': b['path'],
                    'label': b['label'],
                    'baselineBytes': size,
                    'baselineAt': now_iso,
                    'reason': '초기 비움 기준값',
                }

    sizes = {}
    items = []
    for b in bucket_list:
        size = measure_bytes(b['path'])
        if size is None:
            continue
        sizes[b['path']] = size
        items.append({'id': b['id'], 'label': b['label'], 'path': b['path'], 'bytes': size})

    history = data.get('history', [])
    previous = history[-1] if history else None
    prev_sizes = previous.get('sizes', {}) if isinstance(previous, dict) else {}
    prev_ts = float(previous.get('ts', 0)) if isinstance(previous, dict) else 0.0
    elapsed_hours = max(0.01, (now_ts - prev_ts) / 3600.0) if prev_ts > 0 else None

    anomalies = []
    deltas = []
    for item in items:
        p = item['path']
        cur = item['bytes']
        prev = prev_sizes.get(p)
        delta = (cur - prev) if isinstance(prev, int) else 0
        rate_per_hour = (delta / elapsed_hours) if (elapsed_hours and delta > 0) else 0.0

        baseline = data.get('baselines', {}).get(p)
        regrowth = (cur - baseline['baselineBytes']) if baseline else None

        severity = None
        reasons = []
        if regrowth is not None:
            if regrowth >= REGROWTH_CRITICAL_BYTES:
                severity = 'critical'
                reasons.append(f"비웠던 공간이 +{_fmt_size(regrowth)} 다시 불어남 (기준 {_fmt_size(baseline['baselineBytes'])} → 현재 {_fmt_size(cur)})")
            elif regrowth >= REGROWTH_WARNING_BYTES:
                severity = 'warning'
                reasons.append(f"비웠던 공간이 +{_fmt_size(regrowth)} 재증가 (기준 {_fmt_size(baseline['baselineBytes'])} → 현재 {_fmt_size(cur)})")

        if isinstance(prev, int):
            if delta >= DELTA_CRITICAL_BYTES:
                severity = 'critical'
                reasons.append(f"직전 측정 대비 +{_fmt_size(delta)} 급증")
            elif delta >= MIN_RATE_DELTA_BYTES and rate_per_hour >= RATE_CRITICAL_BYTES_PER_HOUR:
                severity = 'critical'
                reasons.append(f"시간당 +{_fmt_size(rate_per_hour)} 이상 급격히 증가 (+{_fmt_size(delta)})")
            elif delta >= DELTA_WARNING_BYTES:
                severity = severity or 'warning'
                reasons.append(f"직전 측정 대비 +{_fmt_size(delta)} 증가")

        if delta != 0 or (regrowth is not None and regrowth > 0):
            deltas.append({
                'label': item['label'],
                'path': p,
                'bytes': cur,
                'deltaBytes': delta,
                'regrowthBytes': regrowth,
            })

        if severity:
            anomalies.append({
                'id': item['id'],
                'label': item['label'],
                'path': p,
                'severity': severity,
                'currentBytes': cur,
                'previousBytes': prev,
                'deltaBytes': delta,
                'baselineBytes': baseline['baselineBytes'] if baseline else None,
                'regrowthBytes': regrowth,
                'reason': ' · '.join(reasons),
            })

    anomalies.sort(key=lambda r: (0 if r['severity'] == 'critical' else 1, -(r.get('regrowthBytes') or 0), -r['deltaBytes']))
    deltas.sort(key=lambda r: max(r['deltaBytes'], r.get('regrowthBytes') or 0), reverse=True)

    history.append({'at': now_iso, 'ts': now_ts, 'sizes': sizes})
    data['history'] = history[-MAX_HISTORY:]
    _save_ledger(state_dir, data)

    return {
        'status': 'anomaly' if anomalies else 'ok',
        'observedAt': now_iso,
        'previousAt': previous.get('at') if isinstance(previous, dict) else None,
        'baselineCount': len(data.get('baselines', {})),
        'monitoredCount': len(items),
        'anomalyCount': len(anomalies),
        'anomalies': anomalies[:20],
        'topChanges': deltas[:10],
        'items': sorted(items, key=lambda r: r['bytes'], reverse=True)[:15],
        'note': '비웠던 경로와 주요 대용량 경로의 실측 변화를 누적 기록해 비정상 급증을 감지합니다.',
    }
