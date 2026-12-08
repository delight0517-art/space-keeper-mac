#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR="${SPACE_KEEPER_APP_DIR:-$HOME/Applications}"
APP="$APP_DIR/Space Keeper.app"
ROLLBACK="$APP_DIR/Space Keeper.rollback.app"
MODE="${1:---once}"
[[ "$MODE" == "--once" || "$MODE" == "--watch" ]] || { echo "사용법: $0 [--once|--watch]" >&2; exit 2; }
WORKFLOW_CONTROL="$HOME/.codex/bin/workflow-control"
PROVENANCE="$ROOT/dev/build_provenance.py"
LOCK_DIR="$APP_DIR/.spacekeeper-body-update-lock"
RUNTIME_DIR="$HOME/Library/Application Support/SpaceSteward/runtime"
RECEIPT="$RUNTIME_DIR/installed-update.json"
CANDIDATE=""

mkdir -p "$APP_DIR"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    [[ ! -L "$LOCK_DIR" ]] || exit 1
    owner="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if [[ "$owner" =~ ^[0-9]+$ ]] && ! kill -0 "$owner" 2>/dev/null; then
        rm -f "$LOCK_DIR/pid"
        rmdir "$LOCK_DIR"
        mkdir "$LOCK_DIR"
    else
        echo "이미 단일 앱 업데이트가 실행 중이거나 소유자를 확인하지 못했습니다." >&2
        exit 1
    fi
fi
printf '%s\n' "$$" > "$LOCK_DIR/pid"
cleanup() {
    if [[ -n "$CANDIDATE" && "$CANDIDATE" == "$APP_DIR"/.Space\ Keeper.candidate.*.app && -e "$CANDIDATE" ]]; then
        local candidate_binary
        candidate_binary="$(binary_path "$CANDIDATE")"
        if [[ -n "$(process_for_bundle "$CANDIDATE" || true)" ]] || /usr/sbin/lsof "$candidate_binary" >/dev/null 2>&1; then
            echo "미적용 후보가 사용 중이어서 보존했습니다: $CANDIDATE" >&2
        else
            /bin/rm -rf -- "$CANDIDATE" || true
        fi
    fi
    /bin/rm -f "$LOCK_DIR/pid"
    /bin/rmdir "$LOCK_DIR" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

snapshot() {
    for path in "$ROOT"/SpaceSteward.swift "$ROOT"/LiveAppearance.swift "$ROOT"/ChatGPTPlanAuth.swift "$ROOT"/UpdateLifecycle.swift "$ROOT"/BoundedProcess.swift "$ROOT"/SpaceKeeperSettingsStore.swift "$ROOT"/steward.py "$ROOT"/generated_cleanup.py "$ROOT"/recovery_strategy.py "$ROOT"/verified_recovery.py "$ROOT"/codex_archive.py \
        "$ROOT"/git_integration.py "$ROOT"/recovery_scan.py "$ROOT"/application_inventory.py "$ROOT"/analysis-schema.json \
        "$ROOT"/build.sh "$ROOT"/drive-oauth-open "$ROOT"/module-manifest.json "$PROVENANCE" "$ROOT"/dev/hot-reload.sh; do
        [[ -f "$path" ]] && /usr/bin/shasum -a 256 "$path"
    done
    while IFS= read -r -d '' path; do /usr/bin/shasum -a 256 "$path"; done < <(
        /usr/bin/find "$ROOT/assets" "$ROOT/resources" -type f -print0
    ) | LC_ALL=C /usr/bin/sort
}

binary_path() { printf '%s/Contents/MacOS/SpaceSteward\n' "$1"; }
process_for_bundle() {
    local path="$1" pid command
    [[ -f "$(binary_path "$path")" ]] || return 1
    while IFS= read -r pid; do
        [[ "$pid" =~ ^[0-9]+$ ]] || continue
        command="$(/bin/ps -p "$pid" -o command= 2>/dev/null || true)"
        [[ "$command" == "$(binary_path "$path")" ]] && printf '%s\n' "$pid"
    done < <(/usr/sbin/lsof -t "$(binary_path "$path")" 2>/dev/null | LC_ALL=C /usr/bin/sort -u)
}

all_spacekeeper_pids() {
    /bin/ps -axo pid=,command= | /usr/bin/awk '$0 ~ /\/Contents\/MacOS\/SpaceSteward$/ {print $1}' | LC_ALL=C /usr/bin/sort -nu
}

normal_quit_bundle() {
    local bundle_id="$1" path="$2" pid
    pid="$(process_for_bundle "$path" || true)"
    [[ -n "$pid" ]] || return 0
    echo "정상 종료 요청 · $bundle_id · PID $pid"
    if ! /usr/bin/osascript \
        -e 'with timeout of 180 seconds' \
        -e "tell application id \"$bundle_id\" to quit" \
        -e 'end timeout' >/dev/null; then
        echo "$bundle_id 정상 종료 요청이 시간 초과되거나 거부됐습니다. 프로세스 종료 여부만 확인합니다." >&2
    fi
    for _ in {1..40}; do
        if ! /bin/ps -p "$pid" -o command= 2>/dev/null | /usr/bin/grep -Fq SpaceSteward; then return 0; fi
        /bin/sleep 0.25
    done
    echo "$bundle_id 이 작업/로그인 종료 가드에 의해 남아 있습니다. 강제 종료하지 않고 통합을 보류합니다." >&2
    return 1
}

build_candidate() {
    local current next candidate reuse_source
    current="$(/usr/bin/python3 - "$APP" "$ROOT/output" <<'PY'
import pathlib, plistlib, sys

installed = pathlib.Path(sys.argv[1])
output = pathlib.Path(sys.argv[2])
paths = [installed, *output.glob('Space Keeper*.app')]
builds = []
for path in paths:
    try:
        if path.is_symlink():
            continue
        info = plistlib.loads((path / 'Contents/Info.plist').read_bytes())
        if info.get('CFBundleIdentifier') != 'com.rogan.spacesteward':
            continue
        value = info.get('CFBundleVersion')
        if isinstance(value, str) and value.isdecimal():
            builds.append(int(value))
    except (OSError, ValueError, plistlib.InvalidFileException):
        continue
print(max(builds) if builds else '')
PY
)"
    [[ "$current" =~ ^[1-9][0-9]*$ ]] || { echo "기존 운영판 또는 검증 가능한 운영 빌드 번호가 없어 첫 설치를 안전하게 진행할 수 없습니다." >&2; return 1; }
    current="$((10#$current))"
    next=$((current + 1))
    candidate="$APP_DIR/.Space Keeper.candidate.$$.$next.app"
    CANDIDATE="$candidate"
    reuse_source="$APP"
    [[ -f "$APP/Contents/Resources/build-provenance.json" ]] || reuse_source="$ROOT/output/Space Keeper.app"
    echo "단일 운영판 후보 빌드 · build $next · 운영판은 빌드 중 계속 사용합니다."
    /Users/rogan/bin/storage-guard run --task "${SPACE_KEEPER_TASK_KEY:-spacekeeper-chat-layout-20261030}" --peak-gib 2 --target /System/Volumes/Data -- \
        /usr/bin/env APP_PATH="$candidate" APP_BUNDLE_ID=com.rogan.spacesteward APP_DISPLAY_NAME="공간지키미" APP_BUILD_NUMBER="$next" \
        APP_DEVELOPER_MODE=0 APP_REUSE_FROM="$reuse_source" APP_SIGNING_IDENTITY="Developer ID Application: GeunHu Kim (V3J8MR637G)" \
        /bin/bash "$ROOT/build.sh"
    /usr/bin/codesign --verify --deep --strict "$candidate"
    "$WORKFLOW_CONTROL" verify-mac "$candidate"
    /usr/bin/python3 -B "$PROVENANCE" verify --root "$ROOT" --snapshot "$candidate/Contents/Resources/build-provenance.json"
}

verify_running_primary() {
    local pid command loaded binary_sha expected_sha bundle build digest
    pid="$(process_for_bundle "$APP" | /usr/bin/head -1)"
    [[ "$pid" =~ ^[0-9]+$ ]] || { echo "운영판 프로세스가 확인되지 않습니다." >&2; return 1; }
    command="$(/bin/ps -p "$pid" -o command= 2>/dev/null || true)"
    [[ "$command" == "$(binary_path "$APP")" ]] || { echo "운영판 PID가 기대 경로에서 실행되지 않습니다." >&2; return 1; }
    loaded="$(/usr/sbin/lsof -n -p "$pid" -Fn 2>/dev/null | /usr/bin/awk '$0=="ftxt" {want=1;next} want && /^n/ {sub(/^n/,""); if ($0 ~ /\/Contents\/MacOS\/SpaceSteward$/) {print;exit} want=0}')"
    [[ "$loaded" == "$(binary_path "$APP")" ]] || { echo "실행 프로세스가 새 운영판 바이너리를 읽고 있지 않습니다." >&2; return 1; }
    binary_sha="$(/usr/bin/shasum -a 256 "$loaded" | /usr/bin/awk '{print $1}')"
    expected_sha="$(/usr/bin/shasum -a 256 "$(binary_path "$APP")" | /usr/bin/awk '{print $1}')"
    [[ "$binary_sha" == "$expected_sha" ]] || { echo "실행 바이너리와 설치 파일 해시가 다릅니다." >&2; return 1; }
    /usr/bin/python3 - "$APP" "$pid" "$binary_sha" "$RECEIPT" <<'PY'
import json, pathlib, plistlib, sys, tempfile, datetime
app, pid, binary_sha, receipt = pathlib.Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3], pathlib.Path(sys.argv[4])
info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
if info.get('CFBundleIdentifier') != 'com.rogan.spacesteward':
    raise SystemExit('운영 bundle identity가 다릅니다.')
provenance = json.loads((app / 'Contents/Resources/build-provenance.json').read_text())
record = {'pid': pid, 'bundlePath': str(app), 'bundleId': info['CFBundleIdentifier'],
          'build': info.get('CFBundleVersion'), 'sourceRevision': provenance.get('sourceRevision'),
          'sourceDigest': provenance.get('sourceDigest'), 'binarySha256': binary_sha,
          'verifiedAt': datetime.datetime.now().astimezone().isoformat()}
receipt.parent.mkdir(parents=True, exist_ok=True)
fd, temp = tempfile.mkstemp(prefix='.installed-update.', dir=receipt.parent)
with open(fd, 'w') as out:
    json.dump(record, out, ensure_ascii=False, indent=2); out.write('\n')
pathlib.Path(temp).replace(receipt)
print(json.dumps(record, ensure_ascii=False))
PY
}

apply_candidate() {
    local previous_sha
    /usr/bin/python3 -B "$PROVENANCE" verify --root "$ROOT" --snapshot "$CANDIDATE/Contents/Resources/build-provenance.json"
    if [[ -e "$ROLLBACK" && ! -e "$APP" ]]; then
        echo "운영판이 없고 롤백본만 남아 있습니다. 유일한 복구본을 보존하고 교체를 중단합니다." >&2
        return 1
    fi
    if [[ -e "$ROLLBACK" ]]; then
        [[ ! -L "$ROLLBACK" ]] || { echo "롤백 경로가 심볼릭 링크여서 중단합니다." >&2; return 1; }
        if [[ -n "$(process_for_bundle "$ROLLBACK" || true)" ]] || /usr/sbin/lsof "$(binary_path "$ROLLBACK")" >/dev/null 2>&1; then
            echo "기존 롤백 앱이 사용 중입니다. 현재 운영판은 유지합니다." >&2
            return 1
        fi
    fi
    normal_quit_bundle com.rogan.spacesteward "$APP"
    /usr/bin/python3 -B "$PROVENANCE" verify --root "$ROOT" --snapshot "$CANDIDATE/Contents/Resources/build-provenance.json"
    if [[ -e "$ROLLBACK" ]]; then /bin/rm -rf "$ROLLBACK"; fi
    if [[ -e "$APP" ]]; then /bin/mv "$APP" "$ROLLBACK"; fi
    if ! /bin/mv "$CANDIDATE" "$APP"; then
        [[ ! -e "$ROLLBACK" ]] || /bin/mv "$ROLLBACK" "$APP"
        return 1
    fi
    CANDIDATE=""
    if ! "$WORKFLOW_CONTROL" verify-mac "$APP" || ! /usr/bin/codesign --verify --deep --strict "$APP"; then
        /bin/mv "$APP" "$APP.failed.$$.app"
        [[ ! -e "$ROLLBACK" ]] || /bin/mv "$ROLLBACK" "$APP"
        /usr/bin/open "$APP" || true
        return 1
    fi
    /usr/bin/open "$APP"
    for _ in {1..30}; do
        if verify_running_primary; then break; fi
        /bin/sleep 0.5
    done
    if ! verify_running_primary; then
        echo "새 운영판 실행 readback에 실패했습니다. 기존 롤백은 보존했습니다." >&2
        return 1
    fi
    previous_sha="$(/usr/bin/shasum -a 256 "$ROLLBACK/Contents/MacOS/SpaceSteward" 2>/dev/null | /usr/bin/awk '{print $1}' || true)"
    echo "운영판 교체 확인 · build $(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$APP/Contents/Info.plist") · 롤백 SHA256 ${previous_sha:-없음}"
}

close_developer_qa_instances() {
    local pid executable bundle_path bundle_id
    while IFS= read -r pid; do
        [[ "$pid" =~ ^[0-9]+$ ]] || continue
        executable="$(/bin/ps -p "$pid" -o command= 2>/dev/null || true)"
        [[ "$executable" == */Contents/MacOS/SpaceSteward ]] || continue
        bundle_path="${executable%/Contents/MacOS/SpaceSteward}"
        [[ -f "$bundle_path/Contents/Info.plist" ]] || continue
        bundle_id="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$bundle_path/Contents/Info.plist" 2>/dev/null || true)"
        case "$bundle_id" in
            com.rogan.spacesteward.dev*) normal_quit_bundle "$bundle_id" "$bundle_path" || return 1 ;;
            com.rogan.spacesteward.approvalqa) normal_quit_bundle "$bundle_id" "$bundle_path" || return 1 ;;
        esac
    done < <(all_spacekeeper_pids)
    while IFS= read -r pid; do
        [[ "$pid" =~ ^[0-9]+$ ]] || continue
        executable="$(/bin/ps -p "$pid" -o command= 2>/dev/null || true)"
        [[ "$executable" == "$(binary_path "$APP")" ]] || {
            echo "운영판이 아닌 Space Keeper 프로세스가 남아 있어 교체를 보류합니다: PID $pid · $executable" >&2
            return 1
        }
    done < <(all_spacekeeper_pids)
}

close_secondary_instances() {
    close_developer_qa_instances
    local pids
    pids="$(all_spacekeeper_pids)"
    if [[ "$(printf '%s\n' "$pids" | /usr/bin/sed '/^$/d' | /usr/bin/wc -l | /usr/bin/tr -d ' ')" != 1 ]]; then
        echo "단일 프로세스 readback 실패. 강제 종료 없이 남은 인스턴스를 보존합니다: ${pids//$'\n'/ }" >&2
        return 1
    fi
    echo "Space Keeper 통합 확인 · 단일 실행 PID $pids. Dev/QA 대화 저장소와 로그인 키체인은 별도 보존했습니다."
}

if [[ "$MODE" == "--once" ]]; then
    build_candidate
    close_developer_qa_instances
    apply_candidate
    close_secondary_instances
    echo "body-mod 업데이트 완료 · 하나의 운영판에 모듈을 적용했습니다. 자동 감시는 시작하지 않았습니다."
    exit 0
fi

if [[ ! -f "$RECEIPT" ]]; then
    echo "먼저 --once로 운영판 교체와 로드된 바이너리 readback을 검증하세요." >&2
    exit 1
fi
/usr/bin/python3 - "$APP" "$RECEIPT" <<'PY'
import json, pathlib, plistlib, sys
app, receipt = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
record = json.loads(receipt.read_text())
info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
provenance = json.loads((app / 'Contents/Resources/build-provenance.json').read_text())
assert record['bundlePath'] == str(app) and record['bundleId'] == info.get('CFBundleIdentifier')
assert record['build'] == info.get('CFBundleVersion') and record['sourceDigest'] == provenance.get('sourceDigest')
assert record['binarySha256'] == __import__('hashlib').sha256((app/'Contents/MacOS/SpaceSteward').read_bytes()).hexdigest()
PY
/usr/bin/python3 -B "$PROVENANCE" verify --root "$ROOT" --snapshot "$APP/Contents/Resources/build-provenance.json"
LAST="$(snapshot)"
echo "단일 운영판 핫리로드 대기 중 · 종료하려면 Ctrl-C. 변경은 후보 검증 후 정상 종료/롤백으로 적용됩니다."
while true; do
    /bin/sleep 1
    CURRENT="$(snapshot)"
    if [[ "$CURRENT" != "$LAST" ]]; then
        /bin/sleep 0.3
        CURRENT="$(snapshot)"
        if build_candidate && close_developer_qa_instances && apply_candidate; then
            close_secondary_instances
            LAST="$CURRENT"
        else
            echo "후보 적용을 중단했습니다. 현재 운영판과 검토용 산출물은 보존했습니다." >&2
            exit 1
        fi
    fi
done
