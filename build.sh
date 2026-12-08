#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
APP="${APP_PATH:-$PWD/output/Space Keeper.app}"
APP_DIR="$(dirname "$APP")"
APP_NAME="$(basename "$APP")"
STAGING="$APP_DIR/.$APP_NAME.building.$$"
SWIFT_OPT_LEVEL="-O"
if [[ "${APP_DEVELOPER_MODE:-0}" == "1" ]]; then SWIFT_OPT_LEVEL="-Onone"; fi
SIGNING_IDENTITY="${APP_SIGNING_IDENTITY:-Developer ID Application: GeunHu Kim (V3J8MR637G)}"
if [[ "${APP_DEVELOPER_MODE:-0}" == "1" ]]; then
    DEVELOPER_BUNDLE_ID="${APP_BUNDLE_ID:-com.rogan.spacesteward.dev}"
    if [[ ! "$DEVELOPER_BUNDLE_ID" =~ ^[A-Za-z0-9.-]+$ ]]; then
        echo "개발 앱 bundle ID가 올바르지 않아 빌드를 중단했습니다." >&2
        exit 2
    fi
    APP_DEVELOPER_ROOT="${APP_DEVELOPER_ROOT:-$HOME/Library/Application Support/SpaceKeeperDev/$DEVELOPER_BUNDLE_ID}"
    if ! APP_DEVELOPER_ROOT="$(python3 - "$APP_DEVELOPER_ROOT" "$HOME/Documents" <<'PY'
import pathlib, sys
root = pathlib.Path(sys.argv[1]).expanduser().resolve()
documents = pathlib.Path(sys.argv[2]).expanduser().resolve()
if root == documents or documents in root.parents:
    print("개발 상태 폴더를 Documents 밖에 지정하세요. 기본 위치는 ~/Library/Application Support/SpaceKeeperDev 입니다.", file=sys.stderr)
    raise SystemExit(2)
print(root)
PY
)"; then
        exit 2
    fi
    export APP_DEVELOPER_ROOT
fi
python3 dev/validate_module_manifest.py --root "$PWD"
mkdir -p "$APP_DIR"
rm -rf "$STAGING"
trap 'rm -rf "$STAGING"' EXIT INT TERM
mkdir -p "$STAGING/Contents/MacOS" "$STAGING/Contents/Resources/en.lproj" "$STAGING/Contents/Resources/ko.lproj"
PROVENANCE="$STAGING/Contents/Resources/build-provenance.json"
python3 -B dev/build_provenance.py capture --root "$PWD" --snapshot "$PROVENANCE" --optimization="$SWIFT_OPT_LEVEL"
if python3 -B dev/build_provenance.py reuse --root "$PWD" --snapshot "$PROVENANCE" --app "${APP_REUSE_FROM:-$APP}" --bundle-id "${APP_BUNDLE_ID:-com.rogan.spacesteward}"; then
    cp "${APP_REUSE_FROM:-$APP}/Contents/MacOS/SpaceSteward" "$STAGING/Contents/MacOS/SpaceSteward"
    echo "네이티브 코드 재사용 · 변경된 기능/리소스를 패키징합니다."
else
    /usr/bin/swiftc -parse-as-library "$SWIFT_OPT_LEVEL" -framework SwiftUI -framework AppKit -framework AVKit -framework CoreServices -framework FileProvider -framework Security -framework UserNotifications SpaceSteward.swift LiveAppearance.swift ChatGPTPlanAuth.swift UpdateLifecycle.swift BoundedProcess.swift SpaceKeeperSettingsStore.swift -o "$STAGING/Contents/MacOS/SpaceSteward"
fi
cp module-manifest.json "$STAGING/Contents/Resources/"
cp steward.py generated_cleanup.py recovery_strategy.py verified_recovery.py codex_archive.py git_integration.py recovery_scan.py application_inventory.py space_watchdog.py analysis-schema.json "$STAGING/Contents/Resources/"
mkdir -p "$STAGING/Contents/Resources/SpaceKeeper"
cp resources/SpaceKeeper/UninstallContract.json "$STAGING/Contents/Resources/SpaceKeeper/"
cp resources/ui-theme-default.json "$STAGING/Contents/Resources/"
cp assets/space-keeper-police.png "$STAGING/Contents/Resources/"
if [[ -f assets/space-keeper-working.mp4 ]]; then cp assets/space-keeper-working.mp4 "$STAGING/Contents/Resources/"; fi
cp assets/SpaceSteward.icns "$STAGING/Contents/Resources/"
if [[ "${APP_DEVELOPER_MODE:-0}" == "1" ]]; then
    printf '"CFBundleName" = "Space Keeper Dev";\n"CFBundleDisplayName" = "Space Keeper Dev";\n' > "$STAGING/Contents/Resources/en.lproj/InfoPlist.strings"
    printf '"CFBundleName" = "공간지키미 개발";\n"CFBundleDisplayName" = "공간지키미 개발";\n' > "$STAGING/Contents/Resources/ko.lproj/InfoPlist.strings"
else
    cp resources/en.lproj/InfoPlist.strings "$STAGING/Contents/Resources/en.lproj/"
    cp resources/ko.lproj/InfoPlist.strings "$STAGING/Contents/Resources/ko.lproj/"
fi
cp drive-oauth-open "$STAGING/Contents/Resources/open"
chmod 700 "$STAGING/Contents/Resources/open"
/usr/bin/python3 - "$STAGING" "$APP" <<'PY'
import pathlib,plistlib,sys
import os
bundle, app_path = pathlib.Path(sys.argv[1]), sys.argv[2]
dev = os.environ.get('APP_DEVELOPER_MODE') == '1'
name = os.environ.get('APP_DISPLAY_NAME', 'Space Keeper')
info = dict(CFBundleIdentifier=os.environ.get('APP_BUNDLE_ID', 'com.rogan.spacesteward'),
            CFBundleDevelopmentRegion='en', CFBundleLocalizations=['en','ko'],
            CFBundleName=name, CFBundleDisplayName=name, CFBundleExecutable='SpaceSteward',
            CFBundleIconFile='SpaceSteward.icns', CFBundlePackageType='APPL',
            CFBundleShortVersionString='0.5.0', CFBundleVersion=os.environ.get('APP_BUILD_NUMBER', '96'),
            LSHasLocalizedDisplayName=True, LSMinimumSystemVersion='14.0',
            LSMultipleInstancesProhibited=True, NSHighResolutionCapable=True,
            SpaceKeeperDevMode=dev, SpaceKeeperDeveloperRoot=os.environ.get('APP_DEVELOPER_ROOT', ''))
(bundle/'Contents/Info.plist').write_bytes(plistlib.dumps(info))
PY
python3 -B dev/build_provenance.py verify --root "$PWD" --snapshot "$PROVENANCE"
/usr/bin/codesign --force --deep --sign "$SIGNING_IDENTITY" "$STAGING"
/usr/bin/codesign --verify --deep --strict "$STAGING"
if [[ "${APP_DEVELOPER_MODE:-0}" != "1" ]]; then
    designated="$(/usr/bin/codesign -d -r- "$STAGING" 2>&1)"
    if [[ "$designated" != *"anchor apple generic"* || "$designated" == *"cdhash H"* ]]; then
        echo "운영판의 고정 개발자 서명 요구사항을 확인하지 못했습니다. 설치를 중단합니다." >&2
        exit 1
    fi
fi
PREVIOUS="$APP_DIR/.$APP_NAME.previous.$$"
if [[ -e "$APP" ]]; then mv "$APP" "$PREVIOUS"; fi
if ! mv "$STAGING" "$APP"; then
    if [[ -e "$PREVIOUS" ]]; then mv "$PREVIOUS" "$APP"; fi
    exit 1
fi
rm -rf "$PREVIOUS"
trap - EXIT INT TERM
echo "$APP"
