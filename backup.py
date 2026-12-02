# -*- coding: utf-8 -*-
"""按项目选择性备份本机数据。

备份是普通 zip，只打包用户勾选的项目；不会删除任何原文件。
"""
from __future__ import annotations

import json
import os
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

# key -> 相对 data 根目录的文件/目录；settings 由前端额外传入
ITEM_PATHS: dict[str, tuple[str, ...]] = {
    "accounts": ("accounts.json",),
    "credentials": ("credentials.json",),
    "faces": ("face_profiles.json", "faces"),
    "plan": ("plan.json",),
    "run_style": ("run_style.json",),
    "tracks": ("tracks",),
    "exports": ("exports",),
    "browser": ("storage",),
}
LOG_ITEM = "logs"


def _add_path(zf: zipfile.ZipFile, src: Path, arc_root: str, stats: dict[str, int]) -> None:
    if not src.exists():
        return
    if src.is_file():
        zf.write(src, f"{arc_root}/{src.name}")
        stats["files"] += 1
        stats["bytes"] += src.stat().st_size
        return
    for child in src.rglob("*"):
        if not child.is_file():
            continue
        rel = child.relative_to(src)
        zf.write(child, f"{arc_root}/{rel.as_posix()}")
        stats["files"] += 1
        stats["bytes"] += child.stat().st_size


def _base_dirs(data_dir=None, log_dir=None) -> tuple[Path, Path]:
    base = Path(__file__).resolve().parent
    return (
        Path(data_dir) if data_dir else base / "data",
        Path(log_dir) if log_dir else base / "logs",
    )


def _member_parts(name: str) -> tuple[str, ...]:
    parts = PurePosixPath(name.replace("\\", "/")).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError("备份包含非法路径")
    return parts


def inspect_backup(path: str | Path) -> dict[str, Any]:
    src = Path(path).expanduser()
    if not src.is_file():
        raise ValueError("备份文件不存在")
    with zipfile.ZipFile(src) as zf:
        names = [_member_parts(n) for n in zf.namelist() if not n.endswith("/")]
        top = {p[0] for p in names}
        available = [k for k in (set(ITEM_PATHS) | {LOG_ITEM}) if k in top]
        if "settings.json" in {p[0] for p in names if len(p) == 1}:
            available.append("settings")
        meta = {}
        try:
            meta = json.loads(zf.read("backup-meta.json").decode("utf-8"))
        except Exception:
            pass
        return {
            "path": str(src),
            "items": sorted(set(available)),
            "created": str(meta.get("created") or ""),
            "files": len(names),
            "size": src.stat().st_size,
        }


def _restore_target(key: str, parts: tuple[str, ...], data: Path, logs: Path) -> Path | None:
    rel = parts[1:]
    if key == "accounts" and parts == ("accounts", "accounts.json"):
        return data / "accounts.json"
    if key == "credentials" and parts == ("credentials", "credentials.json"):
        return data / "credentials.json"
    if key == "plan" and parts == ("plan", "plan.json"):
        return data / "plan.json"
    if key == "run_style" and parts == ("run_style", "run_style.json"):
        return data / "run_style.json"
    if key == "faces":
        if len(rel) == 1 and rel[0] == "face_profiles.json":
            return data / "face_profiles.json"
        return data / "faces" / Path(*rel)
    if key == "tracks":
        return data / "tracks" / Path(*rel)
    if key == "exports":
        return data / "exports" / Path(*rel)
    if key == "browser":
        return data / "storage" / Path(*rel)
    if key == LOG_ITEM:
        return logs / Path(*rel)
    return None


def restore_backup(
    path: str | Path,
    items: list[str],
    *,
    data_dir: str | Path | None = None,
    log_dir: str | Path | None = None,
    make_safety: bool = True,
) -> dict[str, Any]:
    src = Path(path).expanduser()
    if not src.is_file():
        raise ValueError("备份文件不存在")
    selected = {str(x) for x in (items or []) if str(x)}
    if not selected:
        raise ValueError("至少选择一项要恢复的内容")
    data, logs = _base_dirs(data_dir, log_dir)
    with zipfile.ZipFile(src) as zf:
        infos = [i for i in zf.infolist() if not i.filename.endswith("/")]
        available = set(inspect_backup(src)["items"])
        invalid = selected - available
        if invalid:
            raise ValueError("备份里没有: " + ", ".join(sorted(invalid)))
        safety = None
        if make_safety:
            safety_dir = data / "backups"
            safety = create_backup(safety_dir, sorted(selected), data_dir=data, log_dir=logs)
        restored = 0
        settings = None
        for info in infos:
            parts = _member_parts(info.filename)
            key = parts[0]
            if key == "backup-meta.json":
                continue
            if key == "settings.json":
                if "settings" in selected and settings is None:
                    settings = json.loads(zf.read(info).decode("utf-8"))
                continue
            if key not in selected:
                continue
            target = _restore_target(key, parts, data, logs)
            if target is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".restore-tmp")
            tmp.write_bytes(zf.read(info))
            os.replace(tmp, target)
            restored += 1
    return {
        "restored": restored,
        "settings": settings if "settings" in selected else None,
        "safety": (safety or {}).get("path"),
    }


def create_backup(
    out_dir: str | Path,
    items: list[str],
    extra: dict[str, Any] | None = None,
    *,
    data_dir: str | Path | None = None,
    log_dir: str | Path | None = None,
) -> dict[str, Any]:
    selected = {str(x) for x in (items or []) if str(x)}
    valid = set(ITEM_PATHS) | {LOG_ITEM, "settings"}
    unknown = selected - valid
    if unknown:
        raise ValueError("未知备份项: " + ", ".join(sorted(unknown)))
    if not selected:
        raise ValueError("至少选择一项要备份的内容")

    base = Path(__file__).resolve().parent
    data = Path(data_dir) if data_dir else base / "data"
    logs = Path(log_dir) if log_dir else base / "logs"
    dest = Path(out_dir).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = dest / f"moli-backup-{stamp}.zip"
    n = 1
    while target.exists():
        target = dest / f"moli-backup-{stamp}-{n}.zip"
        n += 1

    stats = {"files": 0, "bytes": 0}
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for key in sorted(selected):
            if key == "settings":
                zf.writestr(
                    "settings.json",
                    json.dumps(extra or {}, ensure_ascii=False, indent=2),
                )
                stats["files"] += 1
                continue
            if key == LOG_ITEM:
                _add_path(zf, logs, "logs", stats)
                continue
            for rel in ITEM_PATHS[key]:
                _add_path(zf, data / rel, key, stats)
        zf.writestr(
            "backup-meta.json",
            json.dumps(
                {
                    "created": datetime.now().isoformat(timespec="seconds"),
                    "items": sorted(selected),
                    "data_dir": str(data),
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
        stats["files"] += 1

    return {
        "path": str(target),
        "size": target.stat().st_size,
        "items": sorted(selected),
        "files": stats["files"],
        "bytes": stats["bytes"],
    }
