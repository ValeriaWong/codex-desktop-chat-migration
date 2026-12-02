#!/usr/bin/env python3
"""预检、导入或验收一个 Codex 迁移 ZIP，支持内含多个项目 ZIP 的合包。"""

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import sidebar
from history import MigrationError, catalog, components, portable_path, project_import_key, relative_root
from migrate import check_chain, manifest, paths_for, prepare
from native import Server
from packages import bundle_hash, bundle_parts, bundle_signature, open_bundle, package_paths
from project import bundled_turn_ids, register, verify_imported_files


REPORT_FORMAT = "codex-migration-report/1"


@dataclass
class Package:
    path: Path
    manifest: dict
    name: str
    roots: list
    ids: list

    @property
    def imported_key(self):
        return project_import_key(self.roots)


def one_name(value):
    if len(components(value)) != 1:
        raise MigrationError(f"项目目录名无效：{value!r}。请用 --map-file 指定目录。")
    return value


def collect(paths, args, base):
    mapping = args.saved_mapping if not args.map_file else json.loads(args.map_file.read_text(encoding="utf-8-sig"))
    if not isinstance(mapping, dict):
        raise MigrationError("--map-file 应为按项目名称索引的 JSON 对象")
    names, used_roots, ids, packages = set(), [], set(), []
    for path in paths:
        with zipfile.ZipFile(path) as archive:
            m = manifest(archive)
        name = m["name"]
        if not isinstance(name, str) or not name.strip() or name in names:
            raise MigrationError(f"项目名为空或重复：{name!r}")
        names.add(name)
        values = mapping.get(name)
        if values is None:
            project = base / one_name(name)
            values = [project] if len(m["roots"]) == 1 else [
                project / one_name(portable_path(v).name) for v in m["roots"]]
        elif not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
            raise MigrationError(f"目录映射应为路径数组：{name}")
        if len(values) != len(m["roots"]):
            raise MigrationError(f"映射的根目录数量错误：{name}")
        if any(".." in Path(v).parts for v in values):
            raise MigrationError(f"项目映射包含父目录跳转：{name}")
        inputs = [base / v for v in values]
        _, _, roots = paths_for(SimpleNamespace(root=inputs, codex_home=args.codex_home, db_dir=args.db_dir), False)
        for root in roots:
            if root == base or not root.is_relative_to(base):
                raise MigrationError(f"项目目录超出所选工作区：{root}")
            folded = unicodedata.normalize("NFC", root.as_posix()).casefold().rstrip("/") + "/"
            if any(folded.startswith(old) or old.startswith(folded) for old in used_roots):
                raise MigrationError(f"项目目录重复或重叠：{root}。请用 --map-file 分配独立目录。")
            used_roots.append(folded)
        thread_ids = [t["id"] for t in m["threads"]]
        originals = [portable_path(v) for v in m["roots"]]
        if any(relative_root(t["cwd"], originals) is None for t in m["threads"]):
            raise MigrationError(f"{name} 的聊天工作目录不在包内根目录中")
        if ids.intersection(thread_ids):
            raise MigrationError(f"两个子包包含同一个聊天 ID：{name}")
        ids.update(thread_ids)
        packages.append(Package(path, m, name, roots, thread_ids))
    unknown = mapping.keys() - names
    if unknown:
        raise MigrationError(f"目录映射包含包中没有的项目：{sorted(unknown)}")
    if args.saved_mapping and mapping.keys() != names:
        raise MigrationError("核验报告中的项目与迁移包不一致，请重新选取原始 ZIP。")
    return packages


def find_codex(value):
    executable = shutil.which(value)
    if executable or value != "codex":
        return executable
    if os.name == "nt":
        cmd = ("$p=Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1; "
               "if ($p) { [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
               "Join-Path $p.InstallLocation 'app/resources/codex.exe' }")
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd],
                                capture_output=True, timeout=20)
        path = result.stdout.decode("utf-8-sig", errors="replace").strip()
        return path if path and Path(path).is_file() else None
    for root in (Path("/Applications"), Path.home() / "Applications"):
        path = root / "Codex.app/Contents/Resources/codex"
        if path.is_file():
            return str(path)
    return None


def check_storage(job, home, dbdir, exe, offline, write=False):
    with zipfile.ZipFile(job.path) as archive, tempfile.TemporaryDirectory(prefix="codex-import-check-") as tmp:
        if sum(i.file_size for i in archive.infolist()) > shutil.disk_usage(tmp).free:
            raise MigrationError("临时磁盘容量不足以预检项目")
        plan = prepare(archive, job.manifest, home, dbdir, job.roots, Path(tmp), exe,
                       online=not offline, allow_continued=True)
        if write:
            if offline:
                plan.apply(home)
            else:
                plan.apply_online(home, dbdir)
        return {"new_files_and_rollouts": len(plan.files), "identical_or_continued": plan.same,
                "new_paginated_chats": len(plan.new_pages), "missing_directories": sum(not p.is_dir() for p in plan.dirs)}


def record_report(dest, report, input_bundle, home, dbdir, packages):
    check_chain(dest)
    if (dest.suffix.lower() != ".json" or dest == input_bundle or
            any(dest.is_relative_to(p) for p in (home, dbdir, *(r for j in packages for r in j.roots)))):
        raise MigrationError(f"请选择项目目录和 Codex 存储以外的 JSON 报告路径：{dest}")
    if dest.exists():
        previous = json.loads(dest.read_text(encoding="utf-8"))
        if (not isinstance(previous, dict) or previous.get("format") != REPORT_FORMAT
                or previous.get("sha256") != report["sha256"] or not isinstance(previous.get("workspace"), str)
                or sorted(previous.get("project_zips", [])) != sorted(report["project_zips"])
                or [(r["name"], r["roots"]) for r in previous["projects"]] !=
                   [(r["name"], r["roots"]) for r in report["projects"]]
                or Path(previous["workspace"]).resolve() != Path(report["workspace"]).resolve()):
            raise MigrationError(f"报告路径已有其他文件：{dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=dest.parent, delete=False, encoding="utf-8") as f:
        temporary = Path(f.name)
        try:
            json.dump(report, f, ensure_ascii=False, indent=2)
            f.write("\n")
        except BaseException:
            f.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, dest)
    finally:
        temporary.unlink(missing_ok=True)


def check_history(server, home, dbdir, job, state, apply, verify_files):
    with zipfile.ZipFile(job.path) as archive:
        observed = verify_imported_files(archive, job.manifest, home, job.roots, verify_files, db_dir=dbdir)
        originals = bundled_turn_ids(archive, job.manifest)
    key = sidebar.desktop_id(state, job.roots)
    preferred, imported = sidebar.native_ids(home, dbdir, state, key, job.imported_key, job.roots)
    if key and not preferred and apply:
        raise MigrationError(f"{job.name} 的桌面项目与本机索引还未同步。稍后运行 --sidebar。")
    counts = {}
    target = register(server, job.manifest, job.roots, home, apply, observed, originals,
                      preferred=preferred, imported=imported, turn_counts=counts)
    cwds = {i: server.call("thread/read", {"threadId": i})["thread"]["cwd"] for i in job.ids}
    return target, counts, cwds


def workspace_status(home, job, row):
    state = sidebar.read_settings(home)
    if state is None:
        row.update(desktop_status="unsupported", pending_ids=job.ids)
        return False
    key = sidebar.desktop_id(state, job.roots)
    linked = set(sidebar.linked_ids(state, key, job.ids)) if key else set()
    row.update(desktop_project_id=key, pending_ids=[i for i in job.ids if i not in linked])
    row["desktop_status"] = "verified" if key and not row["pending_ids"] else ("needs_membership" if key else "needs_project")
    return row["desktop_status"] == "verified"


def preflight_offline_sidebar(server, home, dbdir, jobs, rows, trusted):
    state = sidebar.read_settings(home)
    pending = []
    for job, row in zip(jobs, rows):
        native_id, counts, cwds = check_history(server, home, dbdir, job, state, False, False)
        row.update(native_project_id=native_id or None, verified_turns=sum(counts.values()), status="history_verified")
        workspace_status(home, job, row)
        group = {"name": job.name, "roots": job.roots, "ids": job.ids, "cwds": cwds}
        try:
            key, _ = sidebar.offline_selection(state, group, trusted)
            if key:
                preferred, _ = sidebar.native_ids(home, dbdir, state, key, job.imported_key, job.roots)
                if not preferred:
                    raise sidebar.NeedsDesktop(f"{job.name} 的桌面项目还未同步到本机索引。请在桌面端打开该项目。")
            elif native_id and native_id in state[sidebar.PROJECTS]:
                raise MigrationError(f"Desktop project ID conflict: {native_id}")
        except sidebar.NeedsDesktop as exc:
            row["desktop_action"] = str(exc)
            pending.append(str(exc))
    return pending


def desktop_plan(exe, home, dbdir, jobs, sha, bundle, initial):
    state = sidebar.read_settings(home)
    entries = []
    with open(os.devnull, "w", encoding="utf-8") as quiet, contextlib.redirect_stdout(quiet), Server(exe, home, dbdir) as server:
        for job in jobs:
            check_history(server, home, dbdir, job, state, False, False)
            entries.append({"name": job.name, "roots": list(map(str, job.roots)), "chat_ids": job.ids,
                            "desktop_project_id": sidebar.desktop_id(state, job.roots)})
    if bundle_signature(bundle) != initial:
        raise MigrationError("核对聊天期间源包发生变化")
    print(json.dumps({"format": "codex-sidebar-plan/1", "sha256": sha, "projects": entries}, separators=(",", ":")))
    return 0


def run(args):
    bundle = args.bundle.expanduser().resolve(strict=True)
    base = args.workspace.expanduser().absolute()
    check_chain(base)
    base = base.resolve()
    args.codex_home = (args.codex_home or Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))).expanduser().resolve()
    args.db_dir = (args.db_dir or Path(os.environ.get("CODEX_SQLITE_HOME", args.codex_home))).expanduser().resolve()
    home, dbdir = args.codex_home, args.db_dir
    exe = find_codex(args.codex_bin)
    if not exe and args.mode != "preview":
        raise MigrationError("找不到 Codex CLI。请用 --codex-bin 指定目标桌面端自带的 codex 可执行文件。")
    initial = bundle_signature(bundle)
    parts = [path for path, _ in initial]
    sha = bundle_hash(parts)
    if args.sha256 and sha != args.sha256.lower():
        raise MigrationError("迁移包 SHA-256 不匹配")
    args.sha256 = sha
    with tempfile.TemporaryDirectory(prefix="codex-import-packages-") as tmp, open_bundle(parts) as source:
        paths = package_paths(source, Path(tmp), args.project_zip)
        jobs = collect(paths, args, base)
        if any(part.is_relative_to(root) for part in parts for job in jobs for root in job.roots):
            raise MigrationError("请将迁移包放在目标项目目录之外")
        if args.mode == "desktop-plan":
            return desktop_plan(exe, home, dbdir, jobs, sha, bundle, initial)
        rows = [{"name": j.name, "roots": list(map(str, j.roots)), "file_count": len(j.manifest["files"]),
                 "chat_ids": j.ids, "status": "planned"} for j in jobs]
        report = {"format": REPORT_FORMAT, "bundle": str(bundle), "sha256": sha, "workspace": str(base),
                  "mode": args.mode, "projects": rows, "project_zips": args.project_zip}
        dest = args.report
        if dest is None and args.mode != "preview":
            wid = hashlib.sha256(str(base).encode()).hexdigest()[:8]
            subset = ""
            if args.project_zip:
                subset = "-" + hashlib.sha256(json.dumps(sorted(args.project_zip)).encode()).hexdigest()[:10]
            dest = Path.home() / "Documents/Codex-Migrations" / f"import-{sha[:16]}-{wid}{subset}.json"
        if dest:
            dest = dest.expanduser().absolute()
            args.report = dest
        def save():
            if dest:
                record_report(dest, report, bundle, home, dbdir, jobs)
        print(f"迁移包 SHA-256　{sha}\n工作区　{base}", flush=True)
        for job, row in zip(jobs, rows):
            print(f"{job.name}　{len(job.ids)} 段聊天，{row['file_count']} 个项目文件　{' | '.join(row['roots'])}", flush=True)
        applying = args.mode in ("apply", "sidebar")
        state = None if args.data_only else sidebar.read_settings(home)
        try:
            records, projects = catalog(dbdir)
            for job, row in zip(jobs, rows):
                wanted = [portable_path(str(p)) for p in job.roots]
                for ident in job.ids:
                    pid = records.get(ident, {}).get("project_id")
                    if pid and [portable_path(p) for p in projects.get(pid, {}).get("roots", [])] != wanted:
                        raise MigrationError(f"{job.name} 中的聊天已属于其他本地项目：{ident}")
                if state is not None:
                    key = sidebar.desktop_id(state, job.roots)
                    sidebar.linked_ids(state, key, job.ids)
                if args.mode != "sidebar":
                    row["preflight"] = check_storage(job, home, dbdir, exe, args.offline)
                    if args.mode == "verify" and any(row["preflight"][key] for key in
                            ("missing_directories", "new_files_and_rollouts", "new_paginated_chats")):
                        raise MigrationError(f"{job.name} 的目标目录、文件或分页记录有缺失。请运行 --apply 恢复。")
                else:
                    with zipfile.ZipFile(job.path) as archive:
                        verify_imported_files(archive, job.manifest, home, job.roots, False, db_dir=dbdir)
                        bundled_turn_ids(archive, job.manifest)
                row["status"] = "preflight_ok"
            if bundle_signature(bundle) != initial:
                raise MigrationError("预检期间源包发生变化")
            print(f"所选项目预检通过。共 {len(jobs)} 个项目、{sum(len(j.ids) for j in jobs)} 段聊天。", flush=True)
            if args.mode == "preview":
                if not args.data_only:
                    for job, row in zip(jobs, rows):
                        workspace_status(home, job, row)
                        status = {"needs_project": "待登记桌面项目", "needs_membership": "待关联聊天",
                                  "verified": "已保存归属", "unsupported": "需在桌面端核验"}[row["desktop_status"]]
                        print(f"{job.name}　{status}，待核对 {len(row['pending_ids'])} 段聊天")
                return 0
            save()
            if args.offline and applying and os.name == "nt" and sidebar.desktop_open():
                raise MigrationError("离线侧栏模式需要先正常退出 Codex 桌面端。在线运行时请省略 --offline。")
            if args.mode == "apply":
                for job, row in zip(jobs, rows):
                    if bundle_signature(bundle) != initial:
                        raise MigrationError("源包在导入过程中发生变化")
                    check_storage(job, home, dbdir, exe, args.offline, write=True)
                    row["status"] = "files_imported"
                    save()
            groups = []
            trusted = set()
            with Server(exe, home, dbdir) as server:
                if args.offline and applying and not args.data_only:
                    config = server.call("config/read", {"includeLayers": False})["config"]
                    trusted = {portable_path(k) for k, v in (config.get("projects") or {}).items()
                               if isinstance(v, dict) and v.get("trust_level") == "trusted"}
                    if args.mode == "sidebar":
                        pending = preflight_offline_sidebar(server, home, dbdir, jobs, rows, trusted)
                        if pending:
                            report["desktop_action"] = "\n".join(pending)
                            print(report["desktop_action"])
                            print("聊天均已读回。本次离线归属需先完成以上桌面确认。")
                            return 3
                for job, row in zip(jobs, rows):
                    if applying and not args.data_only and not args.offline and args.open_folders:
                        if len(job.roots) == 1 and not sidebar.desktop_id(sidebar.read_settings(home), job.roots):
                            print(f"请在 Codex 中确认打开　{job.roots[0]}", flush=True)
                            try:
                                sidebar.request_folder(job.roots[0], exe)
                            except (OSError, subprocess.SubprocessError) as exc:
                                print(f"自动打开未成功，可从桌面端添加本地项目。{exc}")
                            until = time.monotonic() + args.desktop_wait
                            while time.monotonic() < until and not sidebar.desktop_id(sidebar.read_settings(home), job.roots):
                                time.sleep(min(1, max(0, until - time.monotonic())))
                    state = None if args.data_only else sidebar.read_settings(home)
                    target, counts, cwds = check_history(server, home, dbdir, job, state, applying, args.mode != "sidebar")
                    row.update(native_project_id=target or None, verified_turns=sum(counts.values()),
                               status="history_verified", desktop_status="not_requested" if args.data_only else "pending")
                    if not target and args.data_only:
                        raise MigrationError(f"{job.name} 的本地索引归属尚未完成")
                    if not args.data_only:
                        workspace_status(home, job, row)
                    if target:
                        groups.append({"name": job.name, "roots": job.roots, "ids": job.ids, "native": target,
                                       "imported_key": job.imported_key, "cwds": cwds})
                    save()
            if args.offline and applying and not args.data_only and len(groups) == len(jobs):
                try:
                    sidebar.save_offline(home, dbdir, groups, trusted)
                except sidebar.NeedsDesktop as exc:
                    report["desktop_action"] = str(exc)
                    print(exc)
            if args.data_only:
                print("项目文件、聊天历史和本地索引已核验。")
                return 0
            for job, row in zip(jobs, rows):
                workspace_status(home, job, row)
            pending = [r["name"] for r in rows if r["desktop_status"] != "verified" or not r["native_project_id"]]
            if pending:
                print("聊天已就绪，桌面侧栏仍待归属　" + "、".join(pending))
                if not args.bulk_sidebar:
                    print("已创建本地项目后，可将报告拖到 bulk-sidebar.cmd 批量归入。")
                return 3
            print("项目工作目录、聊天历史、本地索引及已保存的桌面侧栏归属均已核验。")
            return 0
        except Exception as exc:
            report["error"] = str(exc)
            raise
        finally:
            save()
            if dest:
                print(f"核验报告　{dest}")


def wizard(path=None, bulk=False):
    print("Codex 项目聊天迁移")
    if path is None:
        try:
            import tkinter as tk
            from tkinter import filedialog
            try:
                parent = tk.Tk()
                parent.withdraw()
                try:
                    path = filedialog.askopenfilename(parent=parent, title="选择迁移 ZIP 或本机核验报告",
                                                      filetypes=[("迁移包和报告", "*.zip *.zip.001 *.json"), ("所有文件", "*.*")])
                finally:
                    parent.destroy()
            except (tk.TclError, RuntimeError):
                path = input("迁移 ZIP 的完整路径　").strip().strip('"')
        except ImportError:
            path = input("迁移 ZIP 的完整路径　").strip().strip('"')
    if not path:
        raise SystemExit("已取消")
    if bulk:
        if Path(path).suffix.lower() == ".json":
            return [str(path), "--bulk-sidebar"]
        default = "C:\\workspace" if os.name == "nt" else str(Path.home() / "workspace")
        base = input(f"已导入的工作区（回车使用 {default}）　").strip().strip('"') or default
        return [str(path), "--workspace", base, "--bulk-sidebar"]
    if Path(path).suffix.lower() == ".json":
        print("3  按报告批量归入桌面侧栏\n4  按报告重新验收\n5  已正常退出桌面端，离线补侧栏归属")
        choice = input("请选择（回车只补侧栏）　").strip() or "3"
        options = {"3": ["--bulk-sidebar"], "4": ["--verify"], "5": ["--sidebar", "--offline"]}
        if choice not in options:
            raise MigrationError("无效选项")
        return [str(path), *options[choice]]
    default = "C:\\workspace" if os.name == "nt" else str(Path.home() / "workspace")
    place = input(f"目标工作区（回车使用 {default}）　").strip().strip('"') or default
    print("1  只预检\n2  预检、导入并批量归入侧栏\n3  只批量归入侧栏"
          "\n4  验收文件、聊天和侧栏\n5  已退出桌面端，离线补侧栏归属"
          "\n6  已退出桌面端，离线导入并补侧栏")
    options = {"1": ["--preview"], "2": ["--apply", "--bulk-sidebar"], "3": ["--bulk-sidebar"], "4": ["--verify"],
               "5": ["--sidebar", "--offline"], "6": ["--apply", "--offline"]}
    choice = input("请选择（回车只预检）　").strip() or "1"
    if choice not in options:
        raise MigrationError("无效选项")
    return [str(path), "--workspace", place, *options[choice]]


def use_saved_report(args):
    report_file = args.bundle.expanduser().resolve(strict=True)
    report = json.loads(report_file.read_text(encoding="utf-8-sig"))
    if not isinstance(report, dict) or report.get("format") != REPORT_FORMAT:
        raise MigrationError("请选择本启动器生成的核验报告或原始迁移 ZIP。")
    if args.map_file or (args.mode in ("apply", "preview") and args.workspace is None):
        raise MigrationError("使用报告进行预检或写入文件时请明确指定 --workspace。变更项目映射请使用原 ZIP。")
    sha = report.get("sha256")
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-fA-F]{64}", sha) or (args.sha256 and sha.lower() != args.sha256.lower()):
        raise MigrationError("核验报告的整包 SHA-256 无效或不匹配")
    workspace = Path(report["workspace"])
    source = Path(report["bundle"])
    if not workspace.is_absolute() or not source.is_absolute() or not (source.suffix.lower() == ".zip" or source.name.lower().endswith(".zip.001")):
        raise MigrationError("核验报告中的包或工作区路径无效")
    if args.workspace and args.workspace.expanduser().resolve() != workspace.resolve():
        raise MigrationError("选择的目录和报告中的工作区不同。若要更换目录，请使用原始迁移 ZIP。")
    if not isinstance(report.get("projects"), list) or not report["projects"]:
        raise MigrationError("核验报告没有项目映射")
    for row in report["projects"]:
        if row["name"] in args.saved_mapping or not isinstance(row["roots"], list):
            raise MigrationError("核验报告中的项目映射无效")
        args.saved_mapping[row["name"]] = row["roots"]
    selected = report.get("project_zips", [])
    if not isinstance(selected, list) or not all(isinstance(name, str) for name in selected):
        raise MigrationError("核验报告中的子包选择无效")
    if args.project_zip and args.project_zip != selected:
        raise MigrationError("更换子包选择请使用原迁移包。")
    args.project_zip = selected
    args.bundle, args.workspace, args.sha256 = source, workspace, sha
    args.report = args.report or report_file


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, help="原始迁移 ZIP 或本启动器生成的核验报告 JSON")
    parser.add_argument("--workspace", type=Path)
    mode = parser.add_mutually_exclusive_group()
    for option in ("preview", "apply", "sidebar", "verify", "desktop-plan"):
        mode.add_argument("--" + option, action="store_const", dest="mode", const=option)
    parser.add_argument("--data-only", action="store_true", help="只操作项目文件、聊天和本地索引")
    parser.add_argument("--bulk-sidebar", action="store_true", help="按源包批量归入桌面侧栏，支持桌面打开和已退出两种状态")
    parser.add_argument("--bulk-wait", type=int, default=900, help="等候桌面端批量归属的秒数，默认 900，0 表示打开请求后返回")
    parser.add_argument("--offline", action="store_true", help="目标桌面端退出后使用离线存储及侧栏恢复")
    parser.add_argument("--wait-for-exit", action="store_true", help="在线处理后若侧栏仍待归属，等桌面正常退出再自动补齐（Windows 独立终端）")
    folders = parser.add_mutually_exclusive_group()
    folders.add_argument("--open-folders", dest="open_folders", action="store_true", help="通过桌面端请求打开缺失的单根项目")
    folders.add_argument("--no-open-folders", dest="open_folders", action="store_false", help="省略打开项目窗口")
    parser.set_defaults(open_folders=None)
    parser.add_argument("--desktop-wait", type=int, default=12, help="每个文件夹等待桌面确认的秒数")
    parser.add_argument("--sha256")
    parser.add_argument("--project-zip", action="append", default=[], help="只处理指定的项目子包文件名或包内路径，可重复")
    parser.add_argument("--map-file", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--codex-home", type=Path)
    parser.add_argument("--db-dir", type=Path)
    parser.add_argument("--codex-bin", default="codex")
    argv = sys.argv[1:]
    if argv == ["--bulk-sidebar"] and sys.stdin.isatty():
        argv = wizard(bulk=True)
    interactive = sys.stdin.isatty() and (not argv or (len(argv) == 1 and Path(argv[0]).suffix.lower() in (".zip", ".001", ".json")))
    if interactive:
        argv = wizard(argv[0] if argv else None)
    args = parser.parse_args(argv)
    args.interactive = interactive
    args.saved_mapping = {}
    if args.bulk_sidebar and args.mode is None:
        args.mode = "sidebar"
    elif args.mode is None:
        args.mode = "verify" if args.bundle.suffix.lower() == ".json" else "preview"
    if args.bundle.suffix.lower() == ".json":
        use_saved_report(args)
    if args.workspace is None:
        args.workspace = Path("C:/workspace") if os.name == "nt" else Path.home() / "workspace"
    if args.open_folders is None:
        custom_store = args.codex_home or args.db_dir or (
            os.environ.get("CODEX_HOME") and Path(os.environ["CODEX_HOME"]).expanduser().resolve() != (Path.home() / ".codex").resolve())
        args.open_folders = not (args.data_only or args.offline or custom_store) and args.mode in ("apply", "sidebar")
    if args.desktop_wait < 0 or (args.open_folders and (args.data_only or args.offline or args.mode not in ("apply", "sidebar"))):
        parser.error("--open-folders 适用于在线 --apply 或 --sidebar，等待秒数须为非负数")
    if args.wait_for_exit and (os.name != "nt" or args.data_only or args.offline or args.mode not in ("apply", "sidebar")):
        parser.error("--wait-for-exit 适用于 Windows 的在线 --apply 或 --sidebar")
    if args.bulk_wait < 0 or (args.bulk_sidebar and (args.data_only or args.wait_for_exit or args.mode not in ("sidebar", "apply"))):
        parser.error("--bulk-sidebar 可单独运行或配合 --apply，--bulk-wait 须为非负数")
    return args


def finish_live_batch(args):
    report = json.loads(args.report.read_text(encoding="utf-8"))
    if report["sha256"] != args.sha256:
        raise MigrationError("核验报告已被替换")
    standard = (Path.home() / ".codex").resolve()
    if args.codex_home != standard or args.db_dir != standard:
        print("当前使用自定义存储。请在该存储所属的桌面端运行侧栏批量脚本，或正常退出后离线归入。")
        return 3
    try:
        sidebar.request_batch(args.report, args.sha256)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"打开桌面批量请求失败。可将报告交给当前 Codex 聊天继续　{args.report}\n{exc}")
        return 3
    print("已打开 Codex 的批量归属草稿。请按一次发送，启动器会等候并核验。按 Ctrl+C 可结束等候。", flush=True)
    deadline = time.monotonic() + args.bulk_wait
    groups = [SimpleNamespace(roots=list(map(Path, row["roots"])), ids=row["chat_ids"]) for row in report["projects"]]
    last = None
    try:
        while args.bulk_wait:
            state = sidebar.read_settings(args.codex_home)
            assigned = projects = 0
            for g in groups:
                key = sidebar.desktop_id(state, g.roots)
                if key:
                    projects += 1
                    assigned += len(sidebar.linked_ids(state, key, g.ids))
            total = sum(len(g.ids) for g in groups)
            if (projects, assigned) != last:
                print(f"桌面已保存 {projects}/{len(groups)} 个项目，{assigned}/{total} 段聊天已归入。", flush=True)
                last = (projects, assigned)
            if projects == len(groups) and assigned == total:
                args.mode, args.open_folders = "sidebar", False
                return run(args)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(3, remaining))
    except KeyboardInterrupt:
        pass
    print(f"归属结果仍待核验，下次可使用同一报告继续　{args.report}")
    return 3


def main():
    args = arguments()
    if args.bulk_sidebar and os.name == "nt" and not args.offline and not sidebar.desktop_open():
        args.offline, args.open_folders = True, False
    result = run(args)
    if result == 3 and args.bulk_sidebar and not args.offline:
        return finish_live_batch(args)
    if result != 3 or args.offline or os.name != "nt" or args.mode not in ("apply", "sidebar"):
        return result
    wait = args.wait_for_exit
    if args.interactive and not wait:
        wait = input("要在本窗口等候 Codex 正常退出后自动补侧栏吗？先在桌面端确认文件夹。输入 Y 继续，回车保留报告退出　").strip().lower() == "y"
    if not wait:
        return result
    print("请在 Codex 确认各项目的文件夹，保存工作并正常退出桌面端。本窗口会自动继续。按 Ctrl+C 可结束等候。", flush=True)
    try:
        while sidebar.desktop_open():
            time.sleep(2)
    except KeyboardInterrupt:
        print("已结束等候。下次可以从 --sidebar 继续。")
        return 3
    args.mode, args.offline, args.open_folders = "sidebar", True, False
    return run(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, EOFError, RuntimeError,
            zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        sys.exit(f"导入停止　{exc}")
