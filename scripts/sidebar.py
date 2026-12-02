"""Match desktop-local projects to native projects and restore their saved memberships."""

import contextlib
import datetime
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

from history import MigrationError, catalog_path, portable_path, project_import_key, read_db
from migrate import check_chain


class NeedsDesktop(MigrationError):
    """An app-owned folder confirmation, project selection, or close is still needed."""


PROJECTS = "local-projects"
ASSIGNMENTS = "thread-project-assignments"
ORDER = "project-order"
LOOSE = "projectless-thread-ids"
BACKING = "app-server-project-id-by-legacy-project-id-by-host"
KEYS = (PROJECTS, ASSIGNMENTS, ORDER, LOOSE, BACKING)


def settings(db):
    if not {"scope", "key", "value"}.issubset(r[1] for r in db.execute("PRAGMA table_info(settings)")):
        return None
    rows = db.execute("SELECT key,value FROM settings WHERE scope='global' AND key IN (?,?,?,?,?)", KEYS)
    try:
        state = {key: json.loads(value) for key, value in rows}
    except (ValueError, TypeError):
        return None
    for key, typ in ((PROJECTS, dict), (ASSIGNMENTS, dict), (ORDER, list), (LOOSE, list), (BACKING, dict)):
        if not isinstance(state.setdefault(key, typ()), typ):
            return None
    return state


def read_settings(home):
    path = home / ".codex-global-state.sqlite"
    if not path.exists():
        return None
    check_chain(path)
    with read_db(path) as db:
        return settings(db)


def desktop_id(state, roots):
    if state is None:
        return None
    wanted = [portable_path(str(p)) for p in roots]
    matches = []
    for key, p in state[PROJECTS].items():
        if not isinstance(p, dict) or not isinstance(p.get("rootPaths"), list):
            raise MigrationError("Unrecognized saved desktop project")
        if [portable_path(v) for v in p["rootPaths"]] == wanted:
            if p.get("chatGptBacking") or p.get("chatGptBackingCreation"):
                raise MigrationError("This folder belongs to a cloud-linked project. Select its destination in Codex.")
            matches.append(key)
    if len(matches) > 1:
        raise MigrationError("Several desktop projects use the same folders. Select the destination in Codex.")
    return next(iter(matches), None)


def native_ids(home, db_dir, state, key, imported_key, roots):
    """Resolve a desktop ID using the host mapping and the native idempotency key."""
    preferred = None
    with read_db(catalog_path(db_dir)) as db:
        if db is None:
            return None, None
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='project_idempotency_keys'").fetchone():
            return None, None
        legacy = project_import_key(roots, legacy=True)
        found = dict(db.execute("SELECT key,project_id FROM project_idempotency_keys WHERE key IN (?,?,?)",
                                (key, imported_key, legacy)))
        imported = found.get(imported_key)
        if not imported and legacy in found:
            rows = db.execute("SELECT path FROM project_roots WHERE project_id=? ORDER BY position", (found[legacy],))
            if [portable_path(row[0]) for row in rows] == [portable_path(str(p)) for p in roots]:
                imported = found[legacy]
        if key:
            candidates = {found[key]} if key in found else set()
            for host, mapping in state[BACKING].items():
                if host.startswith("local:") and portable_path(host[6:]) == portable_path(str(home)):
                    if key in mapping:
                        candidates.add(mapping[key])
            if db.execute("SELECT 1 FROM projects WHERE id=?", (key,)).fetchone():
                candidates.add(key)
            if len(candidates) > 1:
                raise MigrationError("Desktop and native project mappings disagree")
            preferred = next(iter(candidates), None)
    return preferred, imported


def linked_ids(state, key, ids):
    result = []
    for ident in ids:
        entry = state[ASSIGNMENTS].get(ident)
        if entry and (not isinstance(entry, dict) or entry.get("projectId") != key
                      or entry.get("projectKind") != "local"):
            raise MigrationError(f"Chat already belongs to a different desktop project: {ident}")
        if entry and ident not in state[LOOSE]:
            result.append(ident)
    return result


def offline_selection(state, group, trusted):
    if state is None:
        raise NeedsDesktop("当前桌面版未提供兼容的侧栏存储。请在桌面端添加项目并关联聊天。")
    roots = group["roots"]
    key = desktop_id(state, roots)
    if key is None and not all(portable_path(str(p)) in trusted for p in roots):
        raise NeedsDesktop(f"{group['name']} 的文件夹尚待 Codex 确认访问。请在桌面端打开该目录后重试。")
    linked = set(linked_ids(state, key, group["ids"]))
    missing = [tid for tid in group["ids"] if tid not in linked]
    for tid in missing:
        if (len(roots) != 1 or portable_path(group["cwds"][tid]) != portable_path(str(roots[0]))
                or tid in state[LOOSE]):
            raise NeedsDesktop(f"请在桌面端确认此聊天的文件夹访问和归属：{tid}")
    return key, missing


def request_folder(root, codex):
    """Open the user's folder through the desktop's normal project/consent flow."""
    if os.name == "nt":
        os.startfile("codex://threads/new?" + urlencode({"path": str(root)}))
    else:
        subprocess.run([codex, "app", str(root)], check=True, timeout=30)


def request_batch(report_path, checksum):
    details = json.dumps({"skill": str(Path(__file__).resolve().parent.parent / "SKILL.md"),
                          "report": str(report_path), "sha256": checksum}, ensure_ascii=False)
    prompt = ("使用 $codex-desktop-chat-migration 在线批量归入桌面侧栏。"
              "使用下方 skill 路径里的版本，用 --desktop-plan 核对报告和摘要，在桌面工具中执行 desktop_batch.js，"
              "逐条读回聊天归属，告诉我结果。启动器会另行保存核验报告。\n" + details)
    uri = "codex://threads/new?" + urlencode({"prompt": prompt})
    if os.name == "nt":
        os.startfile(uri)
    elif sys.platform == "darwin":
        subprocess.run(["open", uri], check=True, timeout=20)
    else:
        subprocess.run(["xdg-open", uri], check=True, timeout=20)


def desktop_open():
    if os.name != "nt":
        raise NeedsDesktop("离线侧栏写入目前支持 Windows。请使用桌面端完成项目归属。")
    # Product desktop processes. The CLI app-server is also named codex.exe, so
    # identify the legacy UI by its executable folder, not the name alone.
    command = ("$ErrorActionPreference='Stop'; $p=@(Get-Process -ErrorAction SilentlyContinue "
               "-Name ChatGPT,Codex | Where-Object { $_.ProcessName -eq 'ChatGPT' -or "
               "(!$_.Path -or ((Split-Path (Split-Path $_.Path) -Leaf) -eq 'app')) }); "
               "if ($p.Count) { 'OPEN' } else { 'CLOSED' }")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                            capture_output=True, timeout=20, check=True)
    answer = result.stdout.decode("ascii").strip()
    if answer not in ("OPEN", "CLOSED"):
        raise MigrationError("Could not determine whether the desktop app has exited")
    return answer == "OPEN"


def save_offline(home, db_dir, groups, trusted):
    """Merge verified presentation metadata. Access grants stay under Codex control."""
    if desktop_open():
        raise NeedsDesktop("请先正常退出 Codex 桌面端，再从独立终端运行 --sidebar --offline。")
    path = home / ".codex-global-state.sqlite"
    check_chain(path)
    if not path.is_file():
        raise NeedsDesktop("当前桌面端还没有兼容的侧栏数据库。请先打开桌面端，按教程添加本地项目。")
    # The foreground app caches these documents. Merge under one transaction,
    # after native verification and with the desktop closed.
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=8)) as db:
        db.execute("BEGIN IMMEDIATE")
        before = settings(db)
        if before is None:
            raise NeedsDesktop("当前桌面版未提供兼容的侧栏存储。请在桌面端添加项目并关联聊天。")
        state = {k: v.copy() for k, v in before.items()}
        now = int(time.time() * 1000)
        for g in groups:
            roots, ident = g["roots"], g["native"]
            key, missing = offline_selection(state, g, trusted)
            if key is None:
                key = ident
                if key in state[PROJECTS]:
                    raise MigrationError(f"Desktop project ID conflict: {key}")
                state[PROJECTS][key] = {"id": key, "name": g["name"], "rootPaths": list(map(str, roots)),
                                        "createdAt": now, "updatedAt": now}
            mapped, _ = native_ids(home, db_dir, state, key, g["imported_key"], roots)
            if mapped != ident:
                raise MigrationError(f"Desktop and native projects differ for {g['name']}")
            if key not in state[ORDER]:
                state[ORDER].append(key)
            for tid in missing:
                state[ASSIGNMENTS][tid] = {"projectKind": "local", "projectId": key}
        changes = [k for k in (PROJECTS, ORDER, ASSIGNMENTS) if state[k] != before[k]]
        if changes:
            directory = home / "migration-backups"
            check_chain(directory)
            directory.mkdir(exist_ok=True)
            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = directory / f"sidebar-{stamp}-{uuid.uuid4().hex[:8]}.json"
            with backup.open("x", encoding="utf-8") as stream:
                json.dump({k: before[k] for k in changes}, stream, ensure_ascii=False, indent=2)
            print(f"侧栏变更前的设置备份　{backup}")
            if desktop_open():
                raise MigrationError("桌面端已重新打开。请退出后重试。")
            for k in changes:
                db.execute("INSERT INTO settings(scope,key,value) VALUES ('global',?,?) "
                           "ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value",
                           (k, json.dumps(state[k], ensure_ascii=False, separators=(",", ":"))))
        db.commit()
