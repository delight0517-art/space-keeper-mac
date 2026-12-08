#!/usr/bin/env python3
"""MCP (Model Context Protocol) stdio server for Space Steward / Space Keeper."""
import json
import os
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import generated_cleanup
import recovery_scan
import space_watchdog
import steward

SERVER_INFO = {'name': 'space-steward', 'version': '1.0.0'}
PROTOCOL_VERSION = '2024-11-05'

TOOLS = [
    {
        'name': 'space_status',
        'description': 'Get current Mac disk free space, saved goal, safe build peak GiB, and StorageGuard status.',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'space_watchdog',
        'description': 'Check emptied-space baselines and detect abnormal storage regrowth or surges.',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'space_cleanup_preview',
        'description': 'Preview regeneratable cache cleanup candidates and preservation reasons (read-only).',
        'inputSchema': {
            'type': 'object',
            'properties': {'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 20}},
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_cleanup_apply',
        'description': 'Safely clean one verified regeneratable cache path from the latest generated-review.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'path': {'type': 'string', 'description': 'Exact candidate path from space_cleanup_preview'},
            },
            'required': ['path'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_large_paths',
        'description': 'Inspect large directories under ~/appDev and ~/Documents/Codex.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'refresh': {'type': 'boolean', 'default': False},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 20},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_drill',
        'description': 'Drill down one level into a directory returned by space_large_paths.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'path': {'type': 'string'},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 20},
            },
            'required': ['path'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_recovery_scan',
        'description': 'Scan simulator devices, runtimes, and Google Drive local cache sizes (read-only).',
        'inputSchema': {
            'type': 'object',
            'properties': {'refresh': {'type': 'boolean', 'default': False}},
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_drive_evict',
        'description': 'Evict local cached copies of synced Google Drive files (cloud originals remain intact).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'path': {'type': 'string', 'description': 'File or folder path under ~/Library/CloudStorage/GoogleDrive-*'},
                'min_mb': {'type': 'integer', 'minimum': 1, 'default': 10},
            },
            'required': ['path'],
            'additionalProperties': False,
        },
    },
]


def _call_tool(name, args):
    if name == 'space_status':
        data = steward.snapshot()
        return {
            'freeGB': round(float(data.get('freeGB') or 0), 2),
            'goalGB': float(data.get('goalGB') or 0),
            'safePeakGiB': data.get('safePeakGiB'),
            'reservedGiB': data.get('reservedGiB'),
            'reserveGiB': data.get('reserveGiB'),
            'capturedAt': data.get('capturedAt'),
            'issues': data.get('issues', []),
        }
    if name == 'space_watchdog':
        return space_watchdog.observe(steward.STATE)
    if name == 'space_cleanup_preview':
        limit = int(args.get('limit') or 20)
        tasks = steward.task_checkpoints()
        if tasks.get('status') != 'ok':
            raise RuntimeError('현재 작업 목록을 읽지 못했습니다.')
        inventory = generated_cleanup.refresh_inventory([row.get('repo', '') for row in tasks.get('items', [])])
        steward.save(steward.STATE / 'candidate-roots.json', inventory)
        report = generated_cleanup.review(tasks)
        report['inventory'] = inventory
        steward.save(steward.STATE / 'generated-review.json', report)
        return {
            'observedAt': report.get('observedAt'),
            'estimatedBytes': report.get('estimatedBytes', 0),
            'candidateCount': len(report.get('items', [])),
            'items': report.get('items', [])[:limit],
            'preserved': report.get('preserved', [])[:limit],
        }
    if name == 'space_cleanup_apply':
        target_path = str(args['path'])
        tasks = steward.task_checkpoints()
        if tasks.get('status') != 'ok':
            raise RuntimeError('현재 작업 목록을 읽지 못해 정리하지 않았습니다.')
        report = steward.read(steward.STATE / 'generated-review.json', {})
        result = generated_cleanup.apply(target_path, report, tasks)
        steward.invalidate_path_sizes()
        report['items'] = [row for row in report.get('items', []) if row['path'] != target_path]
        report['lastCleanup'] = result
        steward.save(steward.STATE / 'generated-review.json', report)
        space_watchdog.record_emptied(steward.STATE, target_path, reason='MCP 생성 캐시 정리')
        return result
    if name == 'space_large_paths':
        refresh = bool(args.get('refresh', False))
        limit = int(args.get('limit') or 20)
        report = steward.cached_review('paths.json', steward.path_review, refresh=refresh)
        return {
            'status': report.get('status'),
            'observedAt': report.get('observedAt'),
            'reused': report.get('reused', False),
            'items': report.get('items', [])[:limit],
        }
    if name == 'space_drill':
        limit = int(args.get('limit') or 20)
        report = steward.path_drill(str(args['path']))
        steward.save(steward.STATE / 'path-drill.json', report)
        report['items'] = report.get('items', [])[:limit]
        return report
    if name == 'space_recovery_scan':
        refresh = bool(args.get('refresh', False))
        state = steward.STATE / 'recovery-scan.json'
        result = recovery_scan.scan(steward.read(state, None), refresh=refresh)
        steward.save(state, result)
        return result
    if name == 'space_drive_evict':
        target = Path(str(args['path'])).expanduser().resolve()
        cloud_root = (Path.home() / 'Library/CloudStorage').resolve()
        if cloud_root not in target.parents or not any(p.name.startswith('GoogleDrive-') for p in [target, *target.parents]):
            raise ValueError('Google Drive CloudStorage 경로만 로컬 다운로드 회수가 가능합니다.')
        min_bytes = int(args.get('min_mb') or 10) * 1024 * 1024
        swift_code = '''
import Foundation
let fm = FileManager.default
let target = URL(fileURLWithPath: CommandLine.arguments[1])
let minBytes = Int(CommandLine.arguments[2]) ?? 10485760
let keys: Set<URLResourceKey> = [.isRegularFileKey, .isSymbolicLinkKey, .fileAllocatedSizeKey]
var evicted = 0
var failed = 0
var bytes: Int64 = 0
func evict(_ url: URL) {
    guard let v = try? url.resourceValues(forKeys: keys),
          v.isRegularFile == true, v.isSymbolicLink != true,
          let a = v.fileAllocatedSize, a >= minBytes else { return }
    do { try fm.evictUbiquitousItem(at: url); evicted += 1; bytes += Int64(a) }
    catch { failed += 1 }
}
var isDir: ObjCBool = false
if fm.fileExists(atPath: target.path, isDirectory: &isDir) {
    if isDir.boolValue, let en = fm.enumerator(at: target, includingPropertiesForKeys: Array(keys), options: [.skipsHiddenFiles]) {
        for case let f as URL in en { evict(f) }
    } else {
        evict(target)
    }
}
print("{\\"evicted\\": \\(evicted), \\"failed\\": \\(failed), \\"estimatedBytes\\": \\(bytes)}")
'''
        res = subprocess.run(['/usr/bin/swift', '-e', swift_code, str(target), str(min_bytes)],
                             capture_output=True, text=True, timeout=180)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or 'Drive eviction failed')
        return json.loads(res.stdout.strip().splitlines()[-1])
    raise ValueError(f'Unknown tool: {name}')


def _reply(req_id, result=None, error=None):
    msg = {'jsonrpc': '2.0', 'id': req_id}
    if error is not None:
        msg['error'] = error
    else:
        msg['result'] = result
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + '\n')
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params') or {}
        if method == 'initialize':
            _reply(req_id, {
                'protocolVersion': PROTOCOL_VERSION,
                'capabilities': {'tools': {}},
                'serverInfo': SERVER_INFO,
            })
        elif method == 'notifications/initialized':
            continue
        elif method == 'tools/list':
            _reply(req_id, {'tools': TOOLS})
        elif method == 'tools/call':
            tool_name = params.get('name')
            tool_args = params.get('arguments') or {}
            try:
                out = _call_tool(tool_name, tool_args)
                _reply(req_id, {
                    'content': [{'type': 'text', 'text': json.dumps(out, ensure_ascii=False, indent=2)}],
                    'isError': False,
                })
            except Exception as exc:
                _reply(req_id, {
                    'content': [{'type': 'text', 'text': f'Error: {exc}'}],
                    'isError': True,
                })
        elif req_id is not None:
            _reply(req_id, error={'code': -32601, 'message': f'Method not found: {method}'})


if __name__ == '__main__':
    main()
