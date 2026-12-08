"""Pin local build inputs, reject stale candidates, and reuse verified native code."""
import argparse
import hashlib
import json
import plistlib
import os
from pathlib import Path
import subprocess

NATIVE = ('SpaceSteward.swift', 'LiveAppearance.swift', 'ChatGPTPlanAuth.swift', 'UpdateLifecycle.swift',
          'BoundedProcess.swift', 'SpaceKeeperSettingsStore.swift')
INPUTS = NATIVE + ('steward.py', 'generated_cleanup.py', 'recovery_strategy.py', 'verified_recovery.py', 'codex_archive.py', 'git_integration.py',
                  'recovery_scan.py', 'application_inventory.py', 'analysis-schema.json', 'module-manifest.json',
                  'build.sh', 'drive-oauth-open', 'dev/build_provenance.py', 'dev/hot-reload.sh')


def run(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=30)


def compiler_identity():
    compiler, sdk = run('/usr/bin/xcrun', '--find', 'swiftc'), run('/usr/bin/xcrun', '--show-sdk-path')
    if compiler.returncode or sdk.returncode:
        raise ValueError('현재 Swift 도구와 SDK를 확인하지 못했습니다.')
    return [(str(path.resolve()), path.stat().st_mtime_ns)
            for path in (Path(compiler.stdout.strip()), Path(sdk.stdout.strip()))]


def capture(root, optimization):
    root = root.resolve()
    files = [root / name for name in INPUTS]
    for directory in ('assets', 'resources'):
        files.extend(path for path in (root / directory).rglob('*') if path.is_file())
    hashes = {}
    for path in sorted(files):
        if path.is_symlink() or root not in path.resolve().parents:
            raise ValueError('빌드 입력 별칭 또는 경로 이탈을 거부했습니다.')
        hashes[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    if json.loads((root / 'module-manifest.json').read_text()).get('api_version') != 1:
        raise ValueError('허브 API가 변경되어 수동 호환성 검토가 필요합니다.')
    revision = run('/usr/bin/git', '-C', str(root), 'rev-parse', 'HEAD')
    if revision.returncode or not revision.stdout.strip():
        raise ValueError('기준 Git 커밋을 확인하지 못해 빌드를 중단했습니다.')
    native = {'sources': {name: hashes[name] for name in NATIVE},
              'optimization': optimization, 'compiler': compiler_identity(),
              'deploymentTarget': os.environ.get('MACOSX_DEPLOYMENT_TARGET', ''),
              'frameworks': ['SwiftUI', 'AppKit', 'AVKit', 'CoreServices', 'Security']}
    digest = lambda value: hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
    return {'apiVersion': 1, 'sourceRevision': revision.stdout.strip() if revision.returncode == 0 else None,
            'files': hashes, 'sourceDigest': digest(hashes), 'nativeKey': digest(native),
            'optimization': optimization,
            'guardKey': digest({name: hashes[name] for name in ('UpdateLifecycle.swift', 'ChatGPTPlanAuth.swift', 'dev/hot-reload.sh', 'dev/build_provenance.py')})}


def verify(root, expected):
    current = capture(root, expected['optimization'])
    if any(current[key] != expected.get(key) for key in ('sourceRevision', 'sourceDigest', 'nativeKey')):
        raise ValueError('빌드 이후 소스·기준 커밋·컴파일 도구가 바뀌어 후보 적용을 거부했습니다.')


def can_reuse(expected, app, bundle_id):
    try:
        previous = json.loads((app / 'Contents/Resources/build-provenance.json').read_text())
        info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
        binary = app / 'Contents/MacOS/SpaceSteward'
        if (previous.get('nativeKey') != expected['nativeKey'] or info.get('CFBundleIdentifier') != bundle_id
                or binary.is_symlink() or not binary.is_file()):
            return False
        if run('/usr/bin/codesign', '--verify', '--deep', '--strict', str(app)).returncode:
            return False
        identity = run('/usr/bin/codesign', '-d', '--verbose=4', str(app))
        return identity.returncode == 0 and 'TeamIdentifier=V3J8MR637G' in identity.stderr
    except (OSError, ValueError, KeyError, plistlib.InvalidFileException):
        return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['capture', 'verify', 'reuse'])
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--snapshot', type=Path, required=True)
    parser.add_argument('--optimization', default='-O')
    parser.add_argument('--app', type=Path)
    parser.add_argument('--bundle-id', default='com.rogan.spacesteward')
    args = parser.parse_args()
    if args.action == 'capture':
        args.snapshot.write_text(json.dumps(capture(args.root, args.optimization), indent=2) + '\n')
    else:
        expected = json.loads(args.snapshot.read_text())
        if args.action == 'verify':
            verify(args.root, expected)
        else:
            return int(not can_reuse(expected, args.app, args.bundle_id))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
