"""Bounded recovery inventory, simulator retirement, and safe local Google Drive File Provider cache eviction."""
import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time

HOME = Path.home()
STATE = HOME / 'Library/Application Support/SpaceSteward'
DEVICE_ROOT = HOME / 'Library/Developer/CoreSimulator/Devices'
GIB = 1024 ** 3
DRIVE_SCAN_MAX_AGE_SECONDS = 1800
DRIVE_SCAN_BUDGET_SECONDS = 20
DRIVE_PROVIDER_INSPECT_TIMEOUT_SECONDS = 8
DRIVE_TREE_MAX_ENTRIES = 500
DRIVE_TREE_MAX_DEPTH = 8
SWIFT_BIN = '/usr/bin/swift'

_DRIVE_TEMP_SUFFIXES = ('.tmp', '.temp', '.part', '.crdownload', '.download', '.swp', '.swo')
_DRIVE_TEMP_PREFIXES = ('~$', '.~lock.')
_SECRET_REDACTION_PATTERNS = (
    (re.compile(r'(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+'), '[redacted]'),
    (re.compile(r'(?i)\b(?:sk|pk|rk|ghp|gho|ghu|ghs|ghr|github_pat|xox[a-z])[-_A-Za-z0-9]{8,}\b'), '[redacted]'),
    (re.compile(r'\bAIza[0-9A-Za-z_-]{20,}\b'), '[redacted]'),
    (re.compile(r'(?i)\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password)\s*[:=]\s*[^\s,\'";]+'), '[redacted]'),
    (re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'), '[redacted-email]'),
    (re.compile(r'GoogleDrive-[^\s/\'"`,;)}\]]+'), 'GoogleDrive-[redacted]'),
    (re.compile(r'(?:/(?:Users|Volumes|private|tmp|Applications|Library|var|opt|etc|home)/[^\s\'"`,;)}\]]+|~/[^\s\'"`,;)}\]]+)'), '[local-path]'),
)


class DriveEvictionError(ValueError):
    """Structured fail-closed refusal or failure for Google Drive File Provider cache eviction."""

    def __init__(self, message, code='drive_eviction_refused', outcome=None):
        super().__init__(message)
        self.code = code
        self.outcome = outcome if isinstance(outcome, dict) else {}


_FILE_PROVIDER_SWIFT_SOURCE = r'''
import Foundation
import FileProvider
import Darwin

struct BridgeRequest: Decodable {
    let mode: String
    let path: String
    let expectedItemIdentifier: String?
    let expectedDomainIdentifier: String?
    let maxEntries: Int?
    let maxDepth: Int?
}

func formatError(_ error: Error?) -> String? {
    guard let ns = error as NSError? else { return nil }
    return "\(ns.domain):\(ns.code)"
}

func hasBeforeBounceXattr(_ path: String) -> Bool {
    return path.withCString { cPath in
        getxattr(cPath, "com.apple.fileprovider.before-bounce#PX", nil, 0, 0, XATTR_NOFOLLOW) >= 0
    }
}

func downloadingStatusString(_ status: URLUbiquitousItemDownloadingStatus?) -> String? {
    guard let status = status else { return nil }
    if status == .current { return "current" }
    if status == .downloaded { return "downloaded" }
    if status == .notDownloaded { return "notDownloaded" }
    return "unknown"
}

let resourceKeys: Set<URLResourceKey> = [
    .isSymbolicLinkKey,
    .isDirectoryKey,
    .isRegularFileKey,
    .isUbiquitousItemKey,
    .ubiquitousItemDownloadingStatusKey,
    .ubiquitousItemIsUploadedKey,
    .ubiquitousItemIsUploadingKey,
    .ubiquitousItemIsDownloadingKey,
    .ubiquitousItemHasUnresolvedConflictsKey,
    .ubiquitousItemDownloadingErrorKey,
    .ubiquitousItemUploadingErrorKey,
    .ubiquitousItemDownloadRequestedKey,
]

struct TreeCheckSummary {
    var complete: Bool = true
    var inspectedCount: Int = 0
    var inspectedFileCount: Int = 0
    var materializedCount: Int = 0
    var nonUbiquitousCount: Int = 0
    var notUploadedCount: Int = 0
    var transferringCount: Int = 0
    var conflictCount: Int = 0
    var errorItemCount: Int = 0
    var nonCurrentCount: Int = 0
    var symlinkOrSpecialCount: Int = 0
    var beforeBounceCount: Int = 0
}

func inspectTree(rootURL: URL, isDir: Bool, maxEntries: Int, maxDepth: Int) -> TreeCheckSummary {
    var summary = TreeCheckSummary()
    func inspectSingle(_ url: URL) -> Bool {
        if summary.inspectedCount >= maxEntries {
            summary.complete = false
            return false
        }
        summary.inspectedCount += 1
        guard let vals = try? url.resourceValues(forKeys: resourceKeys) else {
            summary.complete = false
            return false
        }
        if vals.isSymbolicLink == true {
            summary.symlinkOrSpecialCount += 1
            return true
        }
        let isDirectory = vals.isDirectory == true
        let isRegularFile = vals.isRegularFile == true
        if !isDirectory && !isRegularFile {
            summary.symlinkOrSpecialCount += 1
            return true
        }
        if isRegularFile {
            summary.inspectedFileCount += 1
        }
        if hasBeforeBounceXattr(url.path) {
            summary.beforeBounceCount += 1
        }
        if vals.isUbiquitousItem != true {
            summary.nonUbiquitousCount += 1
        }
        if isRegularFile {
            if vals.ubiquitousItemIsUploaded != true {
                summary.notUploadedCount += 1
            }
        } else if vals.ubiquitousItemIsUploaded == false {
            summary.notUploadedCount += 1
        }
        if vals.ubiquitousItemIsUploading == true || vals.ubiquitousItemIsDownloading == true || vals.ubiquitousItemDownloadRequested == true {
            summary.transferringCount += 1
        }
        if vals.ubiquitousItemHasUnresolvedConflicts == true {
            summary.conflictCount += 1
        }
        if vals.ubiquitousItemDownloadingError != nil || vals.ubiquitousItemUploadingError != nil {
            summary.errorItemCount += 1
        }
        let status = downloadingStatusString(vals.ubiquitousItemDownloadingStatus)
        if status == "current" {
            summary.materializedCount += 1
        } else if status == "notDownloaded" {
            // Already dataless.
        } else if isDirectory && status == nil {
            // Replicated File Provider directories may omit downloadingStatus; regular files are checked strictly.
        } else {
            summary.nonCurrentCount += 1
        }
        return true
    }

    if !isDir {
        _ = inspectSingle(rootURL)
        return summary
    }

    var queue: [(URL, Int)] = [(rootURL, 0)]
    var idx = 0
    while idx < queue.count {
        let (dirURL, depth) = queue[idx]
        idx += 1
        if !inspectSingle(dirURL) {
            break
        }
        guard let children = try? FileManager.default.contentsOfDirectory(
            at: dirURL,
            includingPropertiesForKeys: Array(resourceKeys),
            options: []
        ) else {
            summary.complete = false
            break
        }
        for child in children {
            let childVals = try? child.resourceValues(forKeys: [.isSymbolicLinkKey, .isDirectoryKey])
            if childVals?.isSymbolicLink == true {
                summary.symlinkOrSpecialCount += 1
                summary.inspectedCount += 1
                if summary.inspectedCount >= maxEntries {
                    summary.complete = false
                    break
                }
                continue
            }
            if childVals?.isDirectory == true {
                if depth + 1 > maxDepth {
                    summary.complete = false
                    break
                }
                queue.append((child, depth + 1))
            } else {
                if !inspectSingle(child) {
                    break
                }
            }
        }
        if !summary.complete {
            break
        }
    }
    return summary
}

func emit(_ dict: [String: Any]) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: dict, options: [])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([0x0a]))
    exit(0)
}

let inputData = FileHandle.standardInput.readDataToEndOfFile()
guard let request = try? JSONDecoder().decode(BridgeRequest.self, from: inputData) else {
    emit(["ok": false, "errorCode": "invalid_bridge_request"])
}

let url = URL(fileURLWithPath: request.path)
let maxEntries = max(1, min(request.maxEntries ?? 500, 2000))
let maxDepth = max(1, min(request.maxDepth ?? 8, 16))

var rootVals: URLResourceValues? = nil
var resourceError: String? = nil
do {
    rootVals = try url.resourceValues(forKeys: resourceKeys)
} catch {
    resourceError = formatError(error)
}

let resolveSema = DispatchSemaphore(value: 0)
var resolvedItemID: NSFileProviderItemIdentifier? = nil
var resolvedDomainID: NSFileProviderDomainIdentifier? = nil
var resolveError: String? = nil
NSFileProviderManager.getIdentifierForUserVisibleFile(at: url) { itemID, domainID, error in
    resolvedItemID = itemID
    resolvedDomainID = domainID
    resolveError = formatError(error)
    resolveSema.signal()
}
let resolveTimedOut = resolveSema.wait(timeout: .now() + 10) == .timedOut
if resolveTimedOut && resolveError == nil {
    resolveError = "timeout:resolve"
}

let domainsSema = DispatchSemaphore(value: 0)
var matchedDomains: [NSFileProviderDomain] = []
var domainsError: String? = nil
NSFileProviderManager.getDomainsWithCompletionHandler { domains, error in
    domainsError = formatError(error)
    if let targetDomainID = resolvedDomainID {
        matchedDomains = domains.filter { $0.identifier.rawValue == targetDomainID.rawValue }
    }
    domainsSema.signal()
}
let domainsTimedOut = domainsSema.wait(timeout: .now() + 10) == .timedOut
if domainsTimedOut && domainsError == nil {
    domainsError = "timeout:domains"
}

let matchedDomain: NSFileProviderDomain? = matchedDomains.count == 1 ? matchedDomains[0] : nil
let manager: NSFileProviderManager? = matchedDomain.flatMap { NSFileProviderManager(for: $0) }
let isDir = rootVals?.isDirectory == true
let tree = (rootVals != nil && rootVals?.isSymbolicLink != true)
    ? inspectTree(rootURL: url, isDir: isDir, maxEntries: maxEntries, maxDepth: maxDepth)
    : TreeCheckSummary(complete: false)

var response: [String: Any] = [
    "ok": true,
    "mode": request.mode,
    "isSymbolicLink": rootVals?.isSymbolicLink as Any,
    "isDirectory": rootVals?.isDirectory as Any,
    "isRegularFile": rootVals?.isRegularFile as Any,
    "isUbiquitousItem": rootVals?.isUbiquitousItem as Any,
    "downloadingStatus": downloadingStatusString(rootVals?.ubiquitousItemDownloadingStatus) as Any,
    "isUploaded": rootVals?.ubiquitousItemIsUploaded as Any,
    "isUploading": rootVals?.ubiquitousItemIsUploading as Any,
    "isDownloading": rootVals?.ubiquitousItemIsDownloading as Any,
    "hasUnresolvedConflicts": rootVals?.ubiquitousItemHasUnresolvedConflicts as Any,
    "hasDownloadingError": rootVals?.ubiquitousItemDownloadingError != nil,
    "hasUploadingError": rootVals?.ubiquitousItemUploadingError != nil,
    "downloadRequested": rootVals?.ubiquitousItemDownloadRequested as Any,
    "beforeBounceXattr": hasBeforeBounceXattr(request.path),
    "itemIdentifier": resolvedItemID?.rawValue as Any,
    "domainIdentifier": resolvedDomainID?.rawValue as Any,
    "domainMatched": matchedDomain != nil,
    "domainMatchCount": matchedDomains.count,
    "domainDisconnected": matchedDomain?.isDisconnected as Any,
    "domainUserEnabled": matchedDomain?.userEnabled as Any,
    "managerAvailable": manager != nil,
    "resolveError": resolveError as Any,
    "domainsError": domainsError as Any,
    "resourceError": resourceError as Any,
    "treeComplete": tree.complete,
    "inspectedCount": tree.inspectedCount,
    "inspectedFileCount": tree.inspectedFileCount,
    "materializedCount": tree.materializedCount,
    "nonUbiquitousCount": tree.nonUbiquitousCount,
    "notUploadedCount": tree.notUploadedCount,
    "transferringCount": tree.transferringCount,
    "conflictCount": tree.conflictCount,
    "errorItemCount": tree.errorItemCount,
    "nonCurrentCount": tree.nonCurrentCount,
    "symlinkOrSpecialCount": tree.symlinkOrSpecialCount,
    "beforeBounceCount": tree.beforeBounceCount,
]

if request.mode == "inspect" {
    emit(response)
}

if request.mode != "evict" {
    response["ok"] = false
    response["evicted"] = false
    response["errorCode"] = "unsupported_bridge_mode"
    emit(response)
}

let expectedItem = request.expectedItemIdentifier ?? ""
let expectedDomain = request.expectedDomainIdentifier ?? ""
let rootUploadedOK = isDir
    ? (rootVals?.ubiquitousItemIsUploaded == true || (rootVals?.ubiquitousItemIsUploaded == nil && tree.inspectedFileCount > 0))
    : (rootVals?.ubiquitousItemIsUploaded == true)
guard !expectedItem.isEmpty,
      !expectedDomain.isEmpty,
      let itemID = resolvedItemID,
      let domainID = resolvedDomainID,
      itemID.rawValue == expectedItem,
      domainID.rawValue == expectedDomain,
      let domain = matchedDomain,
      !domain.isDisconnected,
      domain.userEnabled,
      let fpManager = manager,
      resolveError == nil,
      domainsError == nil,
      resourceError == nil,
      rootVals?.isSymbolicLink == false,
      rootVals?.isUbiquitousItem == true,
      rootUploadedOK,
      rootVals?.ubiquitousItemIsUploading == false,
      rootVals?.ubiquitousItemIsDownloading == false,
      rootVals?.ubiquitousItemHasUnresolvedConflicts == false,
      rootVals?.ubiquitousItemDownloadingError == nil,
      rootVals?.ubiquitousItemUploadingError == nil,
      rootVals?.ubiquitousItemDownloadRequested != true,
      !hasBeforeBounceXattr(request.path),
      tree.complete,
      tree.nonUbiquitousCount == 0,
      tree.notUploadedCount == 0,
      tree.transferringCount == 0,
      tree.conflictCount == 0,
      tree.errorItemCount == 0,
      tree.nonCurrentCount == 0,
      tree.symlinkOrSpecialCount == 0,
      tree.beforeBounceCount == 0,
      tree.materializedCount > 0 else {
    response["evicted"] = false
    response["errorCode"] = "pre_evict_revalidation_failed"
    emit(response)
}

let evictSema = DispatchSemaphore(value: 0)
var evictError: String? = nil
var underlyingErrors: [String] = []
fpManager.evictItem(identifier: itemID) { error in
    evictError = formatError(error)
    if let ns = error as NSError? {
        if let list = ns.userInfo[NSMultipleUnderlyingErrorsKey] as? [NSError] {
            underlyingErrors = list.prefix(8).map { "\($0.domain):\($0.code)" }
        } else if let single = ns.userInfo[NSUnderlyingErrorKey] as? NSError {
            underlyingErrors = ["\(single.domain):\(single.code)"]
        }
    }
    evictSema.signal()
}
let evictTimedOut = evictSema.wait(timeout: .now() + 30) == .timedOut
if evictTimedOut && evictError == nil {
    evictError = "timeout:evict"
}
response["evicted"] = (evictError == nil)
response["evictError"] = evictError as Any
response["underlyingErrors"] = underlyingErrors
emit(response)
'''


def _redacted_hash(value):
    if not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]


def drive_item_id(path):
    return 'drive-' + (_redacted_hash(str(path)) or 'unknown')


def _sanitize_log_text(raw, max_len=160):
    if not isinstance(raw, str):
        return ''
    text = raw.strip()
    if not text:
        return ''
    for pattern, replacement in _SECRET_REDACTION_PATTERNS:
        text = pattern.sub(replacement, text)
    text = re.sub(r'[\x00-\x1f\x7f\r\n\t]+', ' ', text).strip()
    return text[:max_len]


def _sanitize_error_code(raw):
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if re.fullmatch(r'[A-Za-z0-9._-]+:-?[A-Za-z0-9._-]+', cleaned):
        return cleaned[:80]
    if re.fullmatch(r'[a-z0-9_.-]{1,64}', cleaned):
        return cleaned
    return None


def _safe_target_name(path_or_id):
    if not isinstance(path_or_id, str) or not path_or_id:
        return ''
    leaf = Path(path_or_id).name if '/' in path_or_id else path_or_id
    return _sanitize_log_text(leaf, max_len=120)


def _cloud_storage_root():
    return HOME / 'Library/CloudStorage'


def _is_temp_edit_name(name):
    lower = name.lower()
    return any(lower.startswith(prefix) for prefix in _DRIVE_TEMP_PREFIXES) or any(
        lower.endswith(suffix) for suffix in _DRIVE_TEMP_SUFFIXES
    )


def _append_recovery_log(record, state_dir=None):
    target_state = Path(state_dir) if state_dir is not None else STATE
    target_state.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(target_state, 0o700)
    log_path = target_state / 'recovery-actions.jsonl'
    if log_path.is_symlink():
        raise ValueError('복구 로그 경로가 심볼릭 링크여서 기록하지 않았습니다.')
    fd = os.open(str(log_path), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            payload = (json.dumps(record, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _validate_google_drive_path(raw_path):
    if not isinstance(raw_path, str) or not raw_path or '\x00' in raw_path or any(ord(ch) < 32 for ch in raw_path):
        raise DriveEvictionError('유효한 Google Drive 경로가 아니어서 거부했습니다.', code='invalid_path')
    target = Path(raw_path)
    if not target.is_absolute():
        raise DriveEvictionError('절대 경로가 아닌 대상은 거부했습니다.', code='invalid_path')
    if any(part in ('..', '.') for part in target.parts):
        raise DriveEvictionError('정규화되지 않은 경로는 거부했습니다.', code='invalid_path')
    cloud_root = _cloud_storage_root()
    try:
        cloud_lstat = os.lstat(cloud_root)
    except OSError as exc:
        raise DriveEvictionError('CloudStorage 경로를 확인할 수 없어 거부했습니다.', code='outside_google_drive_root') from exc
    if stat.S_ISLNK(cloud_lstat.st_mode) or not stat.S_ISDIR(cloud_lstat.st_mode):
        raise DriveEvictionError('CloudStorage 루트가 안전하지 않아 거부했습니다.', code='symlink_disallowed')
    resolved_cloud = cloud_root.resolve(strict=True)
    try:
        rel = target.relative_to(cloud_root)
    except ValueError:
        try:
            rel = target.relative_to(resolved_cloud)
        except ValueError as exc:
            raise DriveEvictionError(
                'Google Drive File Provider(Library/CloudStorage/GoogleDrive-*) 밖의 경로는 거부했습니다.',
                code='outside_google_drive_root',
            ) from exc
    parts = rel.parts
    if len(parts) < 3:
        raise DriveEvictionError(
            'Google Drive 도메인 루트나 My Drive 자체는 회수할 수 없습니다. 하위 항목만 허용됩니다.',
            code='outside_google_drive_root',
        )
    domain_name, drive_root_name = parts[0], parts[1]
    if not domain_name.startswith('GoogleDrive-') or len(domain_name) <= len('GoogleDrive-'):
        raise DriveEvictionError('Google Drive File Provider 도메인이 아니어서 거부했습니다.', code='outside_google_drive_root')
    if drive_root_name != 'My Drive':
        raise DriveEvictionError('Google Drive My Drive 내부 항목만 회수할 수 있습니다.', code='outside_google_drive_root')
    current = resolved_cloud
    for idx, part in enumerate(parts):
        current = current / part
        try:
            st = os.lstat(current)
        except OSError as exc:
            raise DriveEvictionError('대상 경로를 확인할 수 없어 거부했습니다.', code='target_missing') from exc
        if stat.S_ISLNK(st.st_mode):
            raise DriveEvictionError('심볼릭 링크 경로는 거부했습니다.', code='symlink_disallowed')
        if idx < len(parts) - 1 and not stat.S_ISDIR(st.st_mode):
            raise DriveEvictionError('상위 경로가 디렉터리가 아니어서 거부했습니다.', code='invalid_path')
    final_st = os.lstat(current)
    if not (stat.S_ISREG(final_st.st_mode) or stat.S_ISDIR(final_st.st_mode)):
        raise DriveEvictionError('일반 파일 또는 폴더가 아니어서 거부했습니다.', code='unsupported_file_type')
    return current, resolved_cloud / domain_name, resolved_cloud / domain_name / 'My Drive'


def _capture_drive_target_snapshot(target_path, max_entries=DRIVE_TREE_MAX_ENTRIES, max_depth=DRIVE_TREE_MAX_DEPTH):
    st = os.lstat(target_path)
    if stat.S_ISLNK(st.st_mode):
        raise DriveEvictionError('심볼릭 링크는 로컬 캐시 회수 대상이 아닙니다.', code='symlink_disallowed')
    is_dir = stat.S_ISDIR(st.st_mode)
    is_file = stat.S_ISREG(st.st_mode)
    if not (is_dir or is_file):
        raise DriveEvictionError('일반 파일 또는 폴더만 회수할 수 있습니다.', code='unsupported_file_type')
    blocks = getattr(st, 'st_blocks', 0)
    base = {
        'dev': int(st.st_dev),
        'ino': int(st.st_ino),
        'mode': int(st.st_mode),
        'size': int(st.st_size),
        'mtimeNs': int(st.st_mtime_ns),
        'ctimeNs': int(st.st_ctime_ns),
        'nlink': int(st.st_nlink),
        'blocks': int(blocks),
        'isDir': is_dir,
        'isFile': is_file,
    }
    digest = hashlib.sha256()
    if is_file:
        row = f'F:{st.st_dev}:{st.st_ino}:{st.st_mode}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_nlink}'
        digest.update(row.encode('utf-8'))
        base.update(
            boundedComplete=True,
            entryCount=1,
            fileCount=1,
            dirCount=0,
            symlinkCount=0,
            specialCount=0,
            hardlinkedCount=1 if st.st_nlink > 1 else 0,
            tempEditFileCount=1 if _is_temp_edit_name(target_path.name) else 0,
            treeDigest=digest.hexdigest()[:32],
        )
        return base

    records = []
    bounded_complete = True
    entry_count = 1
    file_count = 0
    dir_count = 1
    symlink_count = 0
    special_count = 0
    hardlinked_count = 0
    temp_edit_count = 1 if _is_temp_edit_name(target_path.name) else 0
    queue = [(target_path, '', 0)]
    q_idx = 0
    while q_idx < len(queue):
        cur_dir, rel_prefix, depth = queue[q_idx]
        q_idx += 1
        try:
            with os.scandir(cur_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            bounded_complete = False
            break
        for entry in entries:
            entry_count += 1
            if entry_count > max_entries:
                bounded_complete = False
                break
            rel_name = f'{rel_prefix}/{entry.name}' if rel_prefix else entry.name
            try:
                est = entry.stat(follow_symlinks=False)
            except OSError:
                bounded_complete = False
                break
            if stat.S_ISLNK(est.st_mode):
                symlink_count += 1
            elif stat.S_ISDIR(est.st_mode):
                dir_count += 1
                if _is_temp_edit_name(entry.name):
                    temp_edit_count += 1
                if depth + 1 > max_depth:
                    bounded_complete = False
                    break
                queue.append((Path(entry.path), rel_name, depth + 1))
            elif stat.S_ISREG(est.st_mode):
                file_count += 1
                if est.st_nlink > 1:
                    hardlinked_count += 1
                if _is_temp_edit_name(entry.name):
                    temp_edit_count += 1
            else:
                special_count += 1
            records.append(
                f'{rel_name}:{est.st_dev}:{est.st_ino}:{est.st_mode}:{est.st_size}:{est.st_mtime_ns}:{est.st_ctime_ns}:{est.st_nlink}'
            )
        if not bounded_complete:
            break
    records.sort()
    digest.update(f'D:{st.st_dev}:{st.st_ino}:{st.st_mode}:{st.st_mtime_ns}:{st.st_ctime_ns}\n'.encode('utf-8'))
    for row in records:
        digest.update((row + '\n').encode('utf-8'))
    base.update(
        boundedComplete=bounded_complete,
        entryCount=entry_count,
        fileCount=file_count,
        dirCount=dir_count,
        symlinkCount=symlink_count,
        specialCount=special_count,
        hardlinkedCount=hardlinked_count,
        tempEditFileCount=temp_edit_count,
        treeDigest=digest.hexdigest()[:32],
    )
    return base


def _run_file_provider_bridge(payload, timeout=30):
    if not Path(SWIFT_BIN).is_file():
        return {'ok': False, 'errorCode': 'provider_bridge_missing'}
    encoded = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    with tempfile.TemporaryDirectory(prefix='spacekeeper-fp-') as tmpdir:
        script_path = Path(tmpdir) / 'fp_bridge.swift'
        fd = os.open(str(script_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(_FILE_PROVIDER_SWIFT_SOURCE)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        try:
            result = subprocess.run(
                [SWIFT_BIN, str(script_path)],
                input=encoded,
                capture_output=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {'ok': False, 'errorCode': 'provider_bridge_timeout'}
    if result.returncode != 0:
        return {'ok': False, 'errorCode': 'provider_bridge_failed'}
    try:
        parsed = json.loads(result.stdout.decode('utf-8', errors='replace').strip() or '{}')
    except ValueError:
        return {'ok': False, 'errorCode': 'provider_bridge_invalid_json'}
    return parsed if isinstance(parsed, dict) else {'ok': False, 'errorCode': 'provider_bridge_invalid_json'}


def inspect_drive_provider_item(path):
    """Query NSFileProviderManager and URL resource values for one user-visible path (read-only)."""
    return _run_file_provider_bridge({
        'mode': 'inspect',
        'path': str(path),
        'maxEntries': DRIVE_TREE_MAX_ENTRIES,
        'maxDepth': DRIVE_TREE_MAX_DEPTH,
    }, timeout=DRIVE_PROVIDER_INSPECT_TIMEOUT_SECONDS)


def execute_drive_provider_eviction(path, item_identifier, domain_identifier):
    """Invoke NSFileProviderManager.evictItem(identifier:) for an already verified exact item and domain."""
    return _run_file_provider_bridge({
        'mode': 'evict',
        'path': str(path),
        'expectedItemIdentifier': item_identifier,
        'expectedDomainIdentifier': domain_identifier,
        'maxEntries': DRIVE_TREE_MAX_ENTRIES,
        'maxDepth': DRIVE_TREE_MAX_DEPTH,
    }, timeout=45)


def _evaluate_provider_status(raw, is_dir=False):
    if not isinstance(raw, dict) or raw.get('ok') is not True:
        err = _sanitize_error_code(raw.get('errorCode') if isinstance(raw, dict) else None) or 'provider_api_unavailable'
        return False, err, {
            'managed': False,
            'evictable': False,
            'evictionSupported': False,
            'providerStatus': 'provider-api-unavailable',
            'reasonCode': err,
            'itemIdHash': None,
            'domainIdHash': None,
            'downloadingStatus': None,
            'uploaded': None,
            'uploading': None,
            'downloading': None,
            'hasUnresolvedConflicts': None,
            'domainMatched': False,
            'domainDisconnected': None,
            'domainUserEnabled': None,
            'managerAvailable': False,
            'beforeBounceXattr': None,
            'treeComplete': False,
            'materializedCount': 0,
            'providerErrorCode': err,
        }

    item_id = raw.get('itemIdentifier') if isinstance(raw.get('itemIdentifier'), str) and raw.get('itemIdentifier') else None
    domain_id = raw.get('domainIdentifier') if isinstance(raw.get('domainIdentifier'), str) and raw.get('domainIdentifier') else None
    resolve_err = _sanitize_error_code(raw.get('resolveError'))
    domains_err = _sanitize_error_code(raw.get('domainsError'))
    resource_err = _sanitize_error_code(raw.get('resourceError'))
    provider_err = resolve_err or domains_err or resource_err

    is_symlink = raw.get('isSymbolicLink')
    is_ubiquitous = raw.get('isUbiquitousItem')
    downloading_status = raw.get('downloadingStatus') if isinstance(raw.get('downloadingStatus'), str) else None
    is_uploaded = raw.get('isUploaded')
    is_uploading = raw.get('isUploading')
    is_downloading = raw.get('isDownloading')
    download_requested = raw.get('downloadRequested')
    has_conflicts = raw.get('hasUnresolvedConflicts')
    has_dl_err = bool(raw.get('hasDownloadingError'))
    has_ul_err = bool(raw.get('hasUploadingError'))
    before_bounce = bool(raw.get('beforeBounceXattr'))
    domain_matched = raw.get('domainMatched') is True and raw.get('domainMatchCount') == 1
    domain_disconnected = raw.get('domainDisconnected')
    domain_user_enabled = raw.get('domainUserEnabled')
    manager_available = raw.get('managerAvailable') is True

    tree_complete = raw.get('treeComplete') is True
    inspected_file_count = int(raw.get('inspectedFileCount') or 0)
    materialized_count = int(raw.get('materializedCount') or 0)
    non_ubiquitous_count = int(raw.get('nonUbiquitousCount') or 0)
    not_uploaded_count = int(raw.get('notUploadedCount') or 0)
    transferring_count = int(raw.get('transferringCount') or 0)
    conflict_count = int(raw.get('conflictCount') or 0)
    error_item_count = int(raw.get('errorItemCount') or 0)
    non_current_count = int(raw.get('nonCurrentCount') or 0)
    symlink_special_count = int(raw.get('symlinkOrSpecialCount') or 0)
    before_bounce_count = int(raw.get('beforeBounceCount') or 0)

    managed = (
        is_symlink is False
        and is_ubiquitous is True
        and item_id is not None
        and domain_id is not None
        and resolve_err is None
        and domains_err is None
        and resource_err is None
        and domain_matched
        and domain_disconnected is False
        and domain_user_enabled is True
        and manager_available
    )

    reason_code = 'ok'
    provider_status = 'verified-evictable'
    if is_symlink is True or symlink_special_count > 0:
        reason_code, provider_status = 'symlink_disallowed', 'unsafe-target'
    elif resource_err is not None:
        reason_code, provider_status = 'provider_resource_unreadable', 'provider-api-unsupported'
    elif resolve_err is not None or item_id is None or domain_id is None:
        reason_code, provider_status = 'provider_api_unsupported', 'provider-api-unsupported'
    elif domains_err is not None or not domain_matched:
        reason_code, provider_status = 'provider_domain_unverified', 'provider-domain-unverified'
    elif domain_disconnected is not False or domain_user_enabled is not True:
        reason_code, provider_status = 'provider_domain_inactive', 'provider-domain-inactive'
    elif not manager_available:
        reason_code, provider_status = 'provider_manager_unavailable', 'provider-api-unsupported'
    elif is_ubiquitous is not True or non_ubiquitous_count > 0:
        reason_code, provider_status = 'not_provider_managed', 'not-provider-managed'
    elif not tree_complete:
        reason_code, provider_status = 'tree_too_large_or_incomplete', 'tree-incomplete'
    elif before_bounce or before_bounce_count > 0:
        reason_code, provider_status = 'unsynced_local_rename', 'unsynced-local-edits'
    elif (
        not_uploaded_count > 0
        or (not is_dir and is_uploaded is not True)
        or (is_dir and is_uploaded is False)
        or (is_dir and is_uploaded is None and inspected_file_count <= 0)
    ):
        reason_code, provider_status = 'unsynced_local_edits', 'unsynced-local-edits'
    elif (
        is_uploading is not False
        or is_downloading is not False
        or download_requested is True
        or transferring_count > 0
    ):
        reason_code, provider_status = 'transfer_in_progress', 'transfer-in-progress'
    elif has_conflicts is not False or conflict_count > 0:
        reason_code, provider_status = 'unresolved_conflicts', 'unresolved-conflicts'
    elif has_ul_err or has_dl_err or error_item_count > 0:
        reason_code, provider_status = 'provider_sync_error', 'provider-sync-error'
    elif non_current_count > 0 or (not is_dir and downloading_status not in ('current', 'notDownloaded')):
        reason_code, provider_status = 'not_current_cloud_version', 'not-current-cloud-version'
    elif (not is_dir and downloading_status == 'notDownloaded') or materialized_count <= 0:
        reason_code, provider_status = 'already_evicted', 'already-evicted'

    ok = reason_code == 'ok' and managed
    summary = {
        'managed': managed,
        'evictable': ok,
        'evictionSupported': managed,
        'providerStatus': provider_status,
        'reasonCode': reason_code,
        'itemIdHash': _redacted_hash(item_id),
        'domainIdHash': _redacted_hash(domain_id),
        'downloadingStatus': downloading_status,
        'uploaded': is_uploaded if isinstance(is_uploaded, bool) else None,
        'uploading': is_uploading if isinstance(is_uploading, bool) else None,
        'downloading': is_downloading if isinstance(is_downloading, bool) else None,
        'hasUnresolvedConflicts': has_conflicts if isinstance(has_conflicts, bool) else None,
        'domainMatched': domain_matched,
        'domainDisconnected': domain_disconnected if isinstance(domain_disconnected, bool) else None,
        'domainUserEnabled': domain_user_enabled if isinstance(domain_user_enabled, bool) else None,
        'managerAvailable': manager_available,
        'beforeBounceXattr': before_bounce,
        'treeComplete': tree_complete,
        'materializedCount': materialized_count,
        'providerErrorCode': provider_err,
    }
    return ok, reason_code, summary


def _check_drive_active_use(target_path):
    try:
        resources_idle()
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
        raise DriveEvictionError(
            '활성 리소스 소유권이 있거나 상태를 확인할 수 없어 로컬 캐시를 보존했습니다.',
            code='active_resource_lease',
        ) from exc

    coord_bin = HOME / '.codex/bin/agent-coord'
    try:
        leases = command([str(coord_bin), 'status'])
    except (OSError, subprocess.SubprocessError) as exc:
        raise DriveEvictionError(
            '작업 소유권(lease)을 확인할 수 없어 로컬 캐시를 보존했습니다.',
            code='active_agent_lease',
        ) from exc
    if leases.returncode != 0:
        raise DriveEvictionError(
            '작업 소유권(lease)을 확인할 수 없어 로컬 캐시를 보존했습니다.',
            code='active_agent_lease',
        )
    lease_text = leases.stdout or ''
    target_str = str(target_path)
    candidates = [target_str, *(str(p) for p in target_path.parents if str(p) != '/')]
    if any(cand and cand in lease_text for cand in candidates):
        raise DriveEvictionError(
            '활성 작업 소유권(lease)이 대상 경로를 사용 중이어서 로컬 캐시를 보존했습니다.',
            code='active_agent_lease',
        )

    try:
        import generated_cleanup
        opened = generated_cleanup.open_files()
    except Exception as exc:
        raise DriveEvictionError(
            '열린 파일 사용 여부를 확인할 수 없어 로컬 캐시를 보존했습니다.',
            code='active_open_file_check_failed',
        ) from exc
    prefix = target_str + '/'
    if any(name == target_str or name.startswith(prefix) for name in opened):
        raise DriveEvictionError(
            '대상이 현재 다른 프로세스에서 열려 있어 로컬 캐시를 보존했습니다.',
            code='active_open_file',
        )


def _drive_refusal_message(code):
    messages = {
        'confirmation_required': '선택한 Google Drive 로컬 캐시 회수에 대한 명시적 사용자 확인이 필요합니다.',
        'stale_scan': '30분 이내의 최신 복구 스캔이 필요합니다. 먼저 새 스캔을 실행하세요.',
        'not_in_fresh_scan': '최신 스캔 목록에 없는 Google Drive 대상은 회수하지 않습니다.',
        'ambiguous_scan_target': '스캔 목록에서 대상이 하나로 특정되지 않아 회수를 거부했습니다.',
        'outside_google_drive_root': 'Google Drive File Provider(Library/CloudStorage/GoogleDrive-*/My Drive) 밖의 대상은 회수하지 않습니다.',
        'symlink_disallowed': '심볼릭 링크가 포함되어 회수를 거부했습니다.',
        'target_missing': '대상을 찾을 수 없어 회수를 거부했습니다.',
        'target_changed_since_scan': '스캔 이후 대상 상태가 변경되어 보존했습니다. 새 스캔 후 다시 확인하세요.',
        'provider_identity_unverified': '스캔 시 NSFileProviderManager 항목·도메인 신원이 증명되지 않아 회수를 거부했습니다.',
        'provider_identity_changed': '스캔 이후 File Provider 항목 또는 도메인 신원이 변경되어 회수를 거부했습니다.',
        'provider_api_unavailable': 'NSFileProviderManager API를 호출할 수 없어 안전 대상을 증명하지 못했습니다. 회수를 거부했습니다.',
        'provider_api_unsupported': 'NSFileProviderManager가 이 경로의 관리 항목·도메인을 증명하지 못해 회수를 거부했습니다.',
        'provider_domain_unverified': 'NSFileProviderManager에서 일치하는 단일 도메인을 확인하지 못해 회수를 거부했습니다.',
        'provider_domain_inactive': 'Google Drive File Provider 도메인이 비활성 또는 연결 해제 상태여서 회수를 거부했습니다.',
        'provider_manager_unavailable': '해당 도메인의 NSFileProviderManager 인스턴스를 얻지 못해 회수를 거부했습니다.',
        'provider_resource_unreadable': 'File Provider 동기화 메타데이터를 읽지 못해 회수를 거부했습니다.',
        'not_provider_managed': 'File Provider 관리 항목으로 증명되지 않아 회수를 거부했습니다.',
        'tree_too_large_or_incomplete': '하위 항목이 검증 한도를 초과하거나 완전 검증에 실패해 회수를 거부했습니다.',
        'unsynced_local_edits': '클라우드에 업로드되지 않은 로컬 변경이 있거나 업로드 완료를 증명할 수 없어 보존했습니다.',
        'unsynced_local_rename': '동기화되지 않은 로컬 이름 충돌 상태가 감지되어 보존했습니다.',
        'transfer_in_progress': '현재 업로드 또는 다운로드가 진행 중이어서 보존했습니다.',
        'unresolved_conflicts': '해결되지 않은 동기화 충돌이 있어 보존했습니다.',
        'provider_sync_error': 'File Provider 동기화 오류가 남아 있어 보존했습니다.',
        'not_current_cloud_version': '로컬 사본이 최신 클라우드 버전(current)으로 확인되지 않아 보존했습니다.',
        'already_evicted': '이미 이 Mac에서 로컬 캐시가 비워진(dataless) 상태입니다.',
        'hardlinked_item': '하드링크가 있는 파일은 File Provider 캐시 회수를 거부합니다.',
        'local_temp_edit_detected': '편집 중 임시/잠금 파일이 감지되어 로컬 캐시를 보존했습니다.',
        'unsafe_child_entry': '하위에 심볼릭 링크 또는 특수 파일이 있어 회수를 거부했습니다.',
        'active_resource_lease': '활성 리소스 소유권이 있어 로컬 캐시를 보존했습니다.',
        'active_agent_lease': '활성 작업 소유권(lease)이 있어 로컬 캐시를 보존했습니다.',
        'active_open_file': '대상이 현재 사용 중이어서 로컬 캐시를 보존했습니다.',
        'active_open_file_check_failed': '열린 파일 사용 여부를 확인하지 못해 로컬 캐시를 보존했습니다.',
        'eviction_failed': 'NSFileProviderManager 로컬 캐시 회수에 실패했습니다. 클라우드 원본은 삭제하지 않았습니다.',
    }
    return messages.get(code, '안전 조건을 증명하지 못해 Google Drive 로컬 캐시 회수를 거부했습니다.')


def command(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=30)


def inventory():
    devices = command(['/usr/bin/xcrun', 'simctl', 'list', 'devices', '--json'])
    runtimes = command(['/usr/bin/xcrun', 'simctl', 'runtime', 'list', '--json'])
    if devices.returncode or runtimes.returncode:
        raise ValueError('시뮬레이터 상태를 읽지 못했습니다. 삭제하지 않습니다.')
    return json.loads(devices.stdout)['devices'], json.loads(runtimes.stdout)


def allocated(path):
    result = command(['/usr/bin/du', '-sk', str(path)])
    if result.returncode:
        return None
    return int(result.stdout.split()[0]) * 1024


def collect_drive_candidates():
    """Collect bounded local Google Drive backup-root candidates and provider status."""
    drive, drive_incomplete = [], False
    deadline = time.monotonic() + DRIVE_SCAN_BUDGET_SECONDS
    # Backup roots only; never walk the home folder or read file bodies.
    cloud_root = _cloud_storage_root()
    try:
        if cloud_root.is_symlink():
            domains, drive_incomplete = [], True
        else:
            domains = sorted(
                d for d in cloud_root.glob('GoogleDrive-*')
                if not d.is_symlink() and d.is_dir()
            )[:2]
    except OSError:
        domains, drive_incomplete = [], True
    for domain in domains:
        if time.monotonic() >= deadline:
            drive_incomplete = True
            break
        try:
            root = domain / 'My Drive'
            if root.is_symlink() or not root.is_dir():
                continue
            names = ('backup', 'archive', 'recovery', '백업')
            folders = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink()
                             and any(word in p.name.lower() for word in names))[:8]
        except OSError:
            drive_incomplete = True
            continue
        for path in folders:
            if time.monotonic() >= deadline:
                drive_incomplete = True
                break
            try:
                size = allocated(path)
            except OSError:
                size, drive_incomplete = None, True
            try:
                fp = _capture_drive_target_snapshot(path)
            except (OSError, DriveEvictionError):
                fp, drive_incomplete = None, True
            try:
                raw_provider = inspect_drive_provider_item(path)
                _, _, provider_summary = _evaluate_provider_status(raw_provider, is_dir=True)
                if not isinstance(raw_provider, dict) or raw_provider.get('ok') is not True:
                    drive_incomplete = True
            except (OSError, ValueError, subprocess.SubprocessError):
                drive_incomplete = True
                _, _, provider_summary = _evaluate_provider_status(
                    {'ok': False, 'errorCode': 'provider_api_unavailable'}, is_dir=True
                )
            drive.append({
                'id': drive_item_id(path),
                'kind': 'drive-cache',
                'path': str(path),
                'name': path.name,
                'bytes': size,
                'fingerprint': fp,
                'provider': provider_summary,
                'action': 'Space Keeper 채팅(--execute) 검증 후 File Provider로 이 Mac의 다운로드만 회수; 클라우드 원본 보존',
            })
    return drive, drive_incomplete


def scan_drive_cache():
    """Run a fresh Drive-only recovery scan for Space Keeper chat routing and eviction."""
    drive, drive_incomplete = collect_drive_candidates()
    now = time.time()
    return {
        'drive': drive,
        'incomplete': drive_incomplete,
        'driveIncomplete': drive_incomplete,
        'scannedAt': now,
        'observedAt': datetime.datetime.now().astimezone().isoformat(),
        'reused': False,
    }


def collect():
    groups, runtimes = inventory()
    devices, incomplete = [], False
    for runtime, rows in groups.items():
        for item in rows[:30]:
            path = DEVICE_ROOT / item['udid']
            try:
                size = allocated(path) if path.is_dir() and not path.is_symlink() else None
            except OSError:
                size, incomplete = None, True
            devices.append({'id': item['udid'], 'name': item['name'], 'state': item['state'],
                            'runtime': runtime, 'bytes': size, 'kind': 'device'})
    runtime_rows = [{'id': key, 'name': 'iOS ' + row.get('version', ''), 'version': row.get('version'),
                     'bytes': row.get('sizeBytes'), 'deletable': row.get('deletable') is True,
                     'kind': 'runtime'} for key, row in runtimes.items()]
    drive, drive_incomplete = collect_drive_candidates()
    if drive_incomplete:
        incomplete = True
    return {
        'devices': devices,
        'runtimes': runtime_rows,
        'drive': drive,
        'incomplete': incomplete,
        'driveIncomplete': drive_incomplete,
    }


def scan(previous=None, refresh=False):
    now = time.time()
    if previous and not refresh and 0 <= now - previous.get('scannedAt', 0) <= 21600:
        return dict(previous, reused=True)
    result = collect()
    old = {row['path']: row.get('bytes') for row in (previous or {}).get('drive', [])}
    result.update(scannedAt=now, observedAt=datetime.datetime.now().astimezone().isoformat(), reused=False,
                  incomplete=bool(result.get('incomplete')),
                  growth=[{'path': row['path'], 'bytes': row['bytes'] - old[row['path']]}
                          for row in result['drive'] if isinstance(row['bytes'], int)
                          and isinstance(old.get(row['path']), int) and row['bytes'] - old[row['path']] >= GIB / 2],
                  warning='논리·할당 크기의 합은 APFS 실제 회수량이 아닙니다. 삭제 후 지연 회수와 동시 빌드를 별도로 확인하세요.')
    return result


def resources_idle():
    result = command([str(HOME / '.codex/bin/resource-control'), 'status'])
    if result.returncode or json.loads(result.stdout).get('leases'):
        raise ValueError('활성 리소스 소유권 또는 확인 오류가 있어 보존했습니다.')


def retire(identifier, kind, plan, confirmed=False):
    if not confirmed:
        raise ValueError('선택한 대상의 데이터 삭제 확인이 필요합니다.')
    if not 0 <= time.time() - plan.get('scannedAt', 0) <= 1800:
        raise ValueError('30분 이내의 새 스캔이 필요합니다.')
    key = {'device': 'devices', 'runtime': 'runtimes'}.get(kind)
    if not key:
        raise ValueError('허용되지 않은 삭제 종류입니다.')
    prior = next((x for x in plan.get(key, []) if x['id'] == identifier), None)
    if not prior:
        raise ValueError('스캔에 없는 대상은 삭제하지 않습니다.')
    groups, runtimes = inventory()
    resources_idle()
    if kind == 'device':
        current = next((x for rows in groups.values() for x in rows if x['udid'] == identifier), None)
        if not current or current['name'] != prior['name'] or current['state'] != 'Shutdown':
            raise ValueError('기기가 변경됐거나 실행 중입니다. 보존했습니다.')
        path = DEVICE_ROOT / identifier
        if path.is_symlink() or path.resolve().parent != DEVICE_ROOT.resolve():
            raise ValueError('기기 경로가 바뀌어 보존했습니다.')
        if (path / 'device.plist').is_file():
            import generated_cleanup
            opened = generated_cleanup.open_files()
            if any(name == str(path) or name.startswith(str(path) + '/') for name in opened):
                raise ValueError('기기 파일이 사용 중입니다. 보존했습니다.')
        else:
            raise ValueError('기기 식별 파일이 없어 보존했습니다.')
        args = ['/usr/bin/xcrun', 'simctl', 'delete', identifier]
    else:
        current = runtimes.get(identifier)
        if not current or current.get('version') != prior.get('version') or not current.get('deletable'):
            raise ValueError('런타임이 변경됐거나 삭제 가능 상태가 아닙니다.')
        if any(groups.values()):
            raise ValueError('등록 기기가 남아 있어 런타임을 보존했습니다. 필요한 기기를 먼저 확인하세요.')
        args = ['/usr/bin/xcrun', 'simctl', 'runtime', 'delete', identifier]
    # Write intent before the irreversible OS operation so failures remain auditable.
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'recovery-actions.jsonl').open('a') as stream:
        stream.write(json.dumps({'at': datetime.datetime.now().astimezone().isoformat(), 'id': identifier,
                                 'kind': kind, 'status': 'confirmed-start'}, ensure_ascii=False) + '\n')
        stream.flush(); os.fsync(stream.fileno())
    # Repeat the live-use check after the potentially slow open-file inventory.
    fresh_groups, fresh_runtimes = inventory()
    if kind == 'device':
        fresh = next((x for rows in fresh_groups.values() for x in rows if x['udid'] == identifier), None)
        if not fresh or fresh.get('state') != 'Shutdown' or fresh.get('name') != prior['name']:
            raise ValueError('삭제 직전 기기 상태가 바뀌어 중단했습니다.')
    elif any(fresh_groups.values()) or identifier not in fresh_runtimes:
        raise ValueError('삭제 직전 런타임 사용 상태가 바뀌어 중단했습니다.')
    resources_idle()
    before = shutil.disk_usage('/System/Volumes/Data').free
    result = command(args)
    if result.returncode:
        raise ValueError('시스템 삭제 실패: ' + result.stderr[:500])
    groups, runtimes = inventory()
    if (kind == 'device' and any(x['udid'] == identifier for rows in groups.values() for x in rows)) or (kind == 'runtime' and identifier in runtimes):
        raise ValueError('삭제 후 목록에서 제거를 확인하지 못했습니다. 재실행하지 말고 상태를 확인하세요.')
    receipt = {'at': datetime.datetime.now().astimezone().isoformat(), 'id': identifier, 'kind': kind,
               'name': prior['name'], 'beforeBytes': before, 'afterBytes': shutil.disk_usage('/System/Volumes/Data').free,
               'verifiedAbsent': True, 'note': '볼륨 전체 변화이며 지연 회수·다른 작업이 포함됩니다. 실물 기기와 클라우드는 삭제하지 않았습니다.'}
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'recovery-actions.jsonl').open('a') as stream:
        stream.write(json.dumps(receipt, ensure_ascii=False) + '\n')
        stream.flush(); os.fsync(stream.fileno())
    return receipt


def _validate_drive_snapshot_consistency(prior_fp, current_fp):
    if not isinstance(prior_fp, dict) or not isinstance(current_fp, dict):
        return 'target_changed_since_scan'
    if prior_fp.get('boundedComplete') is not True or current_fp.get('boundedComplete') is not True:
        return 'tree_too_large_or_incomplete'
    if current_fp.get('symlinkCount', 0) > 0 or current_fp.get('specialCount', 0) > 0:
        return 'unsafe_child_entry'
    if current_fp.get('hardlinkedCount', 0) > 0:
        return 'hardlinked_item'
    if current_fp.get('tempEditFileCount', 0) > 0:
        return 'local_temp_edit_detected'
    compared_keys = (
        'dev', 'ino', 'mode', 'size', 'mtimeNs', 'ctimeNs', 'nlink',
        'blocks', 'isDir', 'isFile', 'entryCount', 'fileCount', 'dirCount', 'treeDigest',
    )
    for key in compared_keys:
        if prior_fp.get(key) != current_fp.get(key):
            return 'target_changed_since_scan'
    return None


def _build_drive_eviction_record(
    *,
    status,
    reason_code,
    item_id_opaque=None,
    target_name='',
    path_hash=None,
    item_id_hash=None,
    domain_id_hash=None,
    provider_error_code=None,
    before_bytes=None,
    after_bytes=None,
    allocated_before_bytes=None,
    allocated_after_bytes=None,
    verified_evicted=False,
    note='',
):
    record = {
        'at': datetime.datetime.now().astimezone().isoformat(),
        'action': 'evict-drive-cache',
        'kind': 'drive-cache',
        'id': item_id_opaque or '',
        'targetName': _sanitize_log_text(target_name, max_len=120),
        'pathHash': path_hash,
        'itemIdHash': item_id_hash,
        'domainIdHash': domain_id_hash,
        'status': status,
        'reasonCode': reason_code,
        'providerErrorCode': _sanitize_error_code(provider_error_code),
        'cloudOriginalsPreserved': True,
        'evicted': status == 'evicted',
        'verifiedEvicted': bool(verified_evicted),
    }
    if before_bytes is not None:
        record['beforeBytes'] = int(before_bytes)
    if after_bytes is not None:
        record['afterBytes'] = int(after_bytes)
    if allocated_before_bytes is not None:
        record['allocatedBeforeBytes'] = int(allocated_before_bytes)
    if allocated_after_bytes is not None:
        record['allocatedAfterBytes'] = int(allocated_after_bytes)
    if note:
        record['note'] = _sanitize_log_text(note, max_len=240)
    return record


def evict_drive_cache(target, plan, confirmed=False, *, state_dir=None):
    """Evict ONLY verified local Google Drive File Provider cache; never delete or trash cloud originals."""
    target_str = target.strip() if isinstance(target, str) else ''
    fallback_id = target_str if re.fullmatch(r'drive-[0-9a-f]{16}', target_str) else ''
    fallback_path_hash = _redacted_hash(target_str) if target_str.startswith('/') else None
    fallback_name = _safe_target_name(target_str)

    ctx = {
        'id': fallback_id,
        'targetName': fallback_name,
        'pathHash': fallback_path_hash,
        'itemIdHash': None,
        'domainIdHash': None,
    }

    def refuse(code, provider_error_code=None, note=None):
        msg = note or _drive_refusal_message(code)
        record = _build_drive_eviction_record(
            status='refused',
            reason_code=code,
            item_id_opaque=ctx['id'],
            target_name=ctx['targetName'],
            path_hash=ctx['pathHash'],
            item_id_hash=ctx['itemIdHash'],
            domain_id_hash=ctx['domainIdHash'],
            provider_error_code=provider_error_code,
            verified_evicted=False,
            note=msg,
        )
        try:
            _append_recovery_log(record, state_dir=state_dir)
        except OSError:
            pass
        raise DriveEvictionError(msg, code=code, outcome=record)

    if not target_str:
        refuse('not_in_fresh_scan')
    if confirmed is not True:
        refuse('confirmation_required')
    if not isinstance(plan, dict) or plan.get('reused') is True or plan.get('driveIncomplete') is True:
        refuse('stale_scan')
    scanned_at = plan.get('scannedAt')
    if (
        isinstance(scanned_at, bool)
        or not isinstance(scanned_at, (int, float))
        or not math.isfinite(scanned_at)
        or not 0 <= time.time() - float(scanned_at) <= DRIVE_SCAN_MAX_AGE_SECONDS
    ):
        refuse('stale_scan')

    drive_rows = plan.get('drive')
    if not isinstance(drive_rows, list):
        refuse('not_in_fresh_scan')
    matches = [
        row for row in drive_rows
        if isinstance(row, dict)
        and isinstance(row.get('path'), str)
        and (
            row.get('id') == target_str
            or drive_item_id(row['path']) == target_str
            or row['path'] == target_str
        )
    ]
    if not matches:
        refuse('not_in_fresh_scan')
    if len(matches) > 1:
        refuse('ambiguous_scan_target')

    prior = matches[0]
    raw_path = prior['path']
    ctx['id'] = prior.get('id') if isinstance(prior.get('id'), str) and prior.get('id') else drive_item_id(raw_path)
    ctx['targetName'] = _safe_target_name(prior.get('name') or raw_path)
    ctx['pathHash'] = _redacted_hash(raw_path)

    prior_provider = prior.get('provider') if isinstance(prior.get('provider'), dict) else {}
    prior_item_hash = prior_provider.get('itemIdHash')
    prior_domain_hash = prior_provider.get('domainIdHash')
    ctx['itemIdHash'] = prior_item_hash if isinstance(prior_item_hash, str) else None
    ctx['domainIdHash'] = prior_domain_hash if isinstance(prior_domain_hash, str) else None

    try:
        target_path, _, _ = _validate_google_drive_path(raw_path)
    except DriveEvictionError as exc:
        refuse(exc.code, note=str(exc))

    ctx['pathHash'] = _redacted_hash(str(target_path))
    ctx['targetName'] = _safe_target_name(target_path.name)

    if not isinstance(prior_item_hash, str) or not prior_item_hash or not isinstance(prior_domain_hash, str) or not prior_domain_hash:
        refuse('provider_identity_unverified', provider_error_code=prior_provider.get('providerErrorCode'))

    prior_fp = prior.get('fingerprint')
    try:
        current_fp = _capture_drive_target_snapshot(target_path)
    except DriveEvictionError as exc:
        refuse(exc.code, note=str(exc))
    except OSError:
        refuse('target_missing')
    fp_issue = _validate_drive_snapshot_consistency(prior_fp, current_fp)
    if fp_issue:
        refuse(fp_issue)

    is_dir = bool(current_fp.get('isDir'))

    def verify_live_provider():
        try:
            raw_live = inspect_drive_provider_item(target_path)
        except (OSError, ValueError, subprocess.SubprocessError):
            refuse('provider_api_unavailable')
        ok, reason, summary = _evaluate_provider_status(raw_live, is_dir=is_dir)
        live_item_hash = summary.get('itemIdHash')
        live_domain_hash = summary.get('domainIdHash')
        if live_item_hash:
            ctx['itemIdHash'] = live_item_hash
        if live_domain_hash:
            ctx['domainIdHash'] = live_domain_hash
        if not ok:
            refuse(reason, provider_error_code=summary.get('providerErrorCode'))
        if live_item_hash != prior_item_hash or live_domain_hash != prior_domain_hash:
            refuse('provider_identity_changed', provider_error_code=summary.get('providerErrorCode'))
        live_item_id = raw_live.get('itemIdentifier')
        live_domain_id = raw_live.get('domainIdentifier')
        if not isinstance(live_item_id, str) or not live_item_id or not isinstance(live_domain_id, str) or not live_domain_id:
            refuse('provider_api_unsupported', provider_error_code=summary.get('providerErrorCode'))
        return live_item_id, live_domain_id, summary

    item_identifier, domain_identifier, _ = verify_live_provider()

    try:
        _check_drive_active_use(target_path)
    except DriveEvictionError as exc:
        refuse(exc.code, note=str(exc))

    # Write secret-free intent record before eviction so failures remain auditable.
    intent_record = _build_drive_eviction_record(
        status='confirmed-start',
        reason_code='confirmed',
        item_id_opaque=ctx['id'],
        target_name=ctx['targetName'],
        path_hash=ctx['pathHash'],
        item_id_hash=ctx['itemIdHash'],
        domain_id_hash=ctx['domainIdHash'],
        verified_evicted=False,
        note='확인된 Google Drive File Provider 로컬 캐시 회수 시작; 클라우드 원본은 삭제하지 않습니다.',
    )
    _append_recovery_log(intent_record, state_dir=state_dir)

    # Immediate pre-eviction revalidation (TOCTOU guard) right before invoking NSFileProviderManager.
    try:
        rechecked_path, _, _ = _validate_google_drive_path(raw_path)
    except DriveEvictionError as exc:
        refuse(exc.code, note=str(exc))
    if rechecked_path != target_path:
        refuse('target_changed_since_scan')
    try:
        fresh_fp = _capture_drive_target_snapshot(target_path)
    except DriveEvictionError as exc:
        refuse(exc.code, note=str(exc))
    except OSError:
        refuse('target_missing')
    fp_issue_recheck = _validate_drive_snapshot_consistency(prior_fp, fresh_fp)
    if fp_issue_recheck:
        refuse(fp_issue_recheck)
    rechecked_item_id, rechecked_domain_id, _ = verify_live_provider()
    if rechecked_item_id != item_identifier or rechecked_domain_id != domain_identifier:
        refuse('provider_identity_changed')
    try:
        _check_drive_active_use(target_path)
    except DriveEvictionError as exc:
        refuse(exc.code, note=str(exc))

    before_free = shutil.disk_usage('/System/Volumes/Data').free
    try:
        allocated_before = allocated(target_path)
    except OSError:
        allocated_before = None

    try:
        evict_result = execute_drive_provider_eviction(target_path, rechecked_item_id, rechecked_domain_id)
    except (OSError, ValueError, subprocess.SubprocessError):
        evict_result = {'ok': False, 'evicted': False, 'errorCode': 'provider_bridge_failed'}

    if not isinstance(evict_result, dict) or evict_result.get('evicted') is not True:
        err_code = _sanitize_error_code(
            (evict_result.get('evictError') or evict_result.get('errorCode')) if isinstance(evict_result, dict) else None
        ) or 'eviction_failed'
        after_free = shutil.disk_usage('/System/Volumes/Data').free
        failed_record = _build_drive_eviction_record(
            status='failed',
            reason_code='eviction_failed',
            item_id_opaque=ctx['id'],
            target_name=ctx['targetName'],
            path_hash=ctx['pathHash'],
            item_id_hash=ctx['itemIdHash'],
            domain_id_hash=ctx['domainIdHash'],
            provider_error_code=err_code,
            before_bytes=before_free,
            after_bytes=after_free,
            allocated_before_bytes=allocated_before,
            verified_evicted=False,
            note='NSFileProviderManager 로컬 캐시 회수에 실패했습니다. 클라우드 원본은 변경하지 않았습니다.',
        )
        try:
            _append_recovery_log(failed_record, state_dir=state_dir)
        except OSError:
            pass
        raise DriveEvictionError(
            _drive_refusal_message('eviction_failed'),
            code='eviction_failed',
            outcome=failed_record,
        )

    after_free = shutil.disk_usage('/System/Volumes/Data').free
    try:
        allocated_after = allocated(target_path)
    except OSError:
        allocated_after = None

    verified_evicted = False
    try:
        after_raw = inspect_drive_provider_item(target_path)
        if isinstance(after_raw, dict) and after_raw.get('ok') is True:
            after_status = after_raw.get('downloadingStatus')
            after_materialized = int(after_raw.get('materializedCount') or 0)
            if not is_dir:
                verified_evicted = (after_status == 'notDownloaded')
            else:
                verified_evicted = (
                    after_status == 'notDownloaded'
                    or after_materialized == 0
                    or (
                        isinstance(allocated_before, int)
                        and isinstance(allocated_after, int)
                        and allocated_after < allocated_before
                    )
                )
    except (OSError, ValueError, subprocess.SubprocessError):
        verified_evicted = False

    receipt = _build_drive_eviction_record(
        status='evicted',
        reason_code='ok',
        item_id_opaque=ctx['id'],
        target_name=ctx['targetName'],
        path_hash=ctx['pathHash'],
        item_id_hash=ctx['itemIdHash'],
        domain_id_hash=ctx['domainIdHash'],
        before_bytes=before_free,
        after_bytes=after_free,
        allocated_before_bytes=allocated_before,
        allocated_after_bytes=allocated_after,
        verified_evicted=verified_evicted,
        note='NSFileProviderManager로 이 Mac의 로컬 캐시만 회수했습니다. 클라우드 원본은 보존되며 볼륨 전체 변화에는 지연 회수·다른 작업이 포함됩니다.',
    )
    _append_recovery_log(receipt, state_dir=state_dir)
    return receipt


def prevention(guard):
    return {'reserveGiB': 20, 'guardInstalled': (HOME / 'bin/storage-guard').is_file(),
            'steps': ['빌드·다운로드는 예상 추가 용량 + 동시 예약 + 20GiB 여유를 검사합니다.',
                      '새 프로젝트 복사 대신 기존 작업트리와 동일 출력 경로를 재사용합니다.',
                      '검증된 현재 출력과 필요한 롤백 1개를 보존합니다.',
                      '완료된 등록 임시 출력만 기존 8일 만료 절차로 자동 정리합니다.',
                      '시뮬레이터 삭제 확인은 선택 대상과 이번 실행에만 적용됩니다.',
                      'Drive 백업은 원격 파일 크기와 MD5를 확인한 뒤, Space Keeper에서 항목별 확인을 거쳐 File Provider로 이 Mac의 다운로드만 회수합니다.'],
            'limit': '기존 storage-guard를 통과하는 작업만 실행 중 보호됩니다. 모든 Codex·외부 앱을 강제 차단하지는 않습니다.'}


def build_check(peak):
    import math
    if not math.isfinite(peak) or peak <= 0 or peak > 1024:
        raise ValueError('예상 추가 용량은 0보다 크고 1024GiB 이하인 숫자여야 합니다.')
    result = command([str(HOME / 'bin/storage-guard'), 'preflight', '--peak-gib', str(peak),
                      '--target', '/System/Volumes/Data', '--task', 'space-steward-build-precheck'])
    try:
        report = json.loads(result.stdout)
    except ValueError:
        raise ValueError('용량 보호 검사 결과를 읽지 못했습니다.')
    return {'at': datetime.datetime.now().astimezone().isoformat(), 'passed': result.returncode == 0,
            'peakGiB': peak, 'result': report,
            'note': '일회성 사전 검사입니다. 실제 빌드는 storage-guard run으로 실행해야 동시 예약과 실행 중 보호가 적용됩니다.'}
