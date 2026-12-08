#!/usr/bin/env python3
"""Validate Space Keeper's local module ownership and reload boundaries."""
import argparse
import json
import re
from pathlib import Path, PurePosixPath

ID = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def validate(root: Path, manifest_path: Path) -> list[str]:
    root = root.resolve()
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return [f"manifest_read_error:{type(error).__name__}"]
    if not isinstance(manifest, dict) or not isinstance(manifest.get("modules"), list):
        return ["manifest_modules_required"]
    errors, by_id, order = [], {}, {}
    if not isinstance(manifest.get("api_version"), int) or manifest["api_version"] < 1:
        errors.append("manifest_api_version_invalid")
    for index, module in enumerate(manifest["modules"]):
        if not isinstance(module, dict):
            errors.append(f"modules[{index}]_must_be_object")
            continue
        module_id = module.get("id")
        if not isinstance(module_id, str) or not ID.fullmatch(module_id):
            errors.append(f"modules[{index}]_invalid_id")
            continue
        if module_id in by_id:
            errors.append(f"duplicate_module_id:{module_id}")
            continue
        by_id[module_id], order[module_id] = module, index
        if not isinstance(module.get("version"), str) or not module["version"].strip():
            errors.append(f"{module_id}_version_required")
        if not isinstance(module.get("api_version"), int) or module["api_version"] < 1:
            errors.append(f"{module_id}_api_version_invalid")
        path = module.get("path")
        if not isinstance(path, str) or not path or "\\" in path:
            errors.append(f"{module_id}_invalid_path")
        else:
            relative = PurePosixPath(path)
            target = root.joinpath(*relative.parts)
            try:
                resolved = target.resolve()
                if relative.is_absolute() or ".." in relative.parts or root not in resolved.parents:
                    errors.append(f"{module_id}_path_escapes_root")
                elif target.is_symlink() or not target.is_file():
                    errors.append(f"{module_id}_source_missing_or_symlink")
            except OSError:
                errors.append(f"{module_id}_path_unresolvable")
        for field in ("reloadable", "restart_required", "auto_watch"):
            if not isinstance(module.get(field), bool):
                errors.append(f"{module_id}_{field}_must_be_boolean")
        if module.get("reloadable") is True and module.get("restart_required") is True:
            errors.append(f"{module_id}_reload_boundary_conflict")
        lifecycle = module.get("lifecycle")
        if not isinstance(lifecycle, dict) or not all(
                isinstance(lifecycle.get(key), str) and lifecycle[key].strip()
                for key in ("initialize", "dispose")):
            errors.append(f"{module_id}_lifecycle_required")
        dependencies = module.get("dependencies")
        if (not isinstance(dependencies, list)
                or any(not isinstance(dependency, str) or not ID.fullmatch(dependency) for dependency in dependencies)
                or len(dependencies) != len(set(dependencies))):
            errors.append(f"{module_id}_dependencies_invalid")
    for module_id, module in by_id.items():
        dependencies = module.get("dependencies")
        for dependency in (dependencies if isinstance(dependencies, list) else []):
            if not isinstance(dependency, str) or not ID.fullmatch(dependency):
                continue
            if dependency not in by_id:
                errors.append(f"{module_id}_unknown_dependency:{dependency}")
            elif order[dependency] >= order[module_id]:
                errors.append(f"{module_id}_dependency_order:{dependency}")
        if module.get("auto_watch") is True and module.get("reloadable") is not True:
            errors.append(f"{module_id}_auto_watch_requires_reloadable")
    watch_allowlist = manifest.get("watch_allowlist", [])
    if (not isinstance(watch_allowlist, list)
            or any(not isinstance(module_id, str) for module_id in watch_allowlist)
            or len(watch_allowlist) != len(set(watch_allowlist))):
        errors.append("watch_allowlist_invalid")
    else:
        for module_id in watch_allowlist:
            if module_id not in by_id or by_id[module_id].get("auto_watch") is not True:
                errors.append(f"watch_allowlist_module_not_opted_in:{module_id}")
        for module_id, module in by_id.items():
            if module.get("auto_watch") is True and module_id not in watch_allowlist:
                errors.append(f"{module_id}_auto_watch_missing_from_allowlist")
    return sorted(set(errors))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--manifest", default="module-manifest.json", type=Path)
    args = parser.parse_args()
    path = args.manifest if args.manifest.is_absolute() else args.root / args.manifest
    errors = validate(args.root, path)
    print(json.dumps({"ok": not errors, "errors": errors}, indent=2))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
