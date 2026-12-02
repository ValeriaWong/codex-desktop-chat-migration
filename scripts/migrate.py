#!/usr/bin/env python3
"""Transfer one local Codex project, its working folders and selected threads."""

import argparse
import contextlib
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import unicodedata
import uuid
import zipfile
from pathlib import Path

from history import (MAPPINGS, MigrationError, ROLLOUT, UID, catalog, choose, components, indexed_continuation, dump_pages, line,
                     linked, map_pages, map_rollout, open_rollout, page_path, page_rows,
                     page_layout, page_schema, portable_path, read_db, rollout_paths, verify_checkpoint_span, walk_error)


FORMAT = "codex-local-project/1"
HANDOFF_NOTES = {"AGENTS.md", "HANDOFF.md"}
OMIT = {".git", ".codex", ".ssh", ".aws", ".gnupg", ".kube", ".azure", ".netrc", "_netrc",
        ".npmrc", ".pypirc", ".git-credentials", ".envrc", "auth.json", "credentials.json",
        "id_rsa", "id_dsa", "id_ed25519", "id_ecdsa", "__pycache__", "node_modules", ".venv", ".ds_store"}
PRIVATE_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".kdbx")


def omitted(name):
    n = name.casefold()
    return n in OMIT or n == ".env" or n.startswith(".env.") or n.endswith(PRIVATE_SUFFIXES)


def stream_copy(reader, writer=None):
    digest = hashlib.sha256()
    for chunk in iter(lambda: reader.read(1024 * 1024), b""):
        digest.update(chunk)
        if writer:
            writer.write(chunk)
    return digest.hexdigest()


def checksum(path):
    with path.open("rb") as stream:
        return stream_copy(stream)


def appended_to(original, current):
    if current.stat().st_size <= original.stat().st_size:
        return False
    with original.open("rb") as source, current.open("rb") as dest:
        return all(dest.read(len(block)) == block for block in iter(lambda: source.read(1024 * 1024), b""))


def verify_prior_pages(db, layout, ident, staged, rollout, segment):
    queries = {}
    for table, columns in layout.items():
        keys = [i for i, col in enumerate(columns) if col[4]]
        if not keys:
            raise MigrationError(f"Missing primary key in {table}")
        clause = " AND ".join('"' + columns[i][0].replace('"', '""') + '"=?' for i in keys)
        queries[table] = (f"SELECT * FROM {table} WHERE {clause}", keys)
    with staged.open("rb") as stream:
        for raw in stream:
            table, row = json.loads(raw)
            query, keys = queries[table]
            actual = db.execute(query, [row[i] for i in keys]).fetchone()
            if actual is None:
                raise MigrationError(f"Missing pagination row for {ident}")
            if table == "thread_history_projection_state":
                names = [c[0] for c in layout[table]]
                fields = ("next_rollout_byte_offset", "next_rollout_ordinal")
                if not all(f in names for f in fields):
                    raise MigrationError(f"Unrecognized continuation checkpoint for {ident}")
                indexes = [names.index(f) for f in fields]
                original = tuple(row[i] for i in indexes)
                current = tuple(actual[i] for i in indexes)
                if any(row[i] != actual[i] for i in range(len(row)) if i not in indexes):
                    raise MigrationError(f"Other checkpoint fields changed for {ident}")
                if segment:
                    part, base = segment
                    verify_checkpoint_span(rollout, original[0], original, base)
                    verify_checkpoint_span(part, 0, base, current)
                else:
                    verify_checkpoint_span(rollout, original[0], original, current)
            elif list(actual) != row:
                raise MigrationError(f"An existing pagination row differs from the snapshot for {ident}")


def signature(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def check_chain(path):
    for parent in (path, *path.parents):
        if linked(parent):
            raise MigrationError(f"Link or reparse point in destination: {parent}")
        if parent != path and parent.exists() and not parent.is_dir():
            raise MigrationError(f"Destination parent is a file: {parent}")


def exclusive_copy(src, dest):
    """Publish a complete file without replacing a destination created by another writer."""
    try:
        os.link(src, dest)
        return
    except FileExistsError:
        raise
    except OSError:
        pass
    # Cross-volume transfer. On Windows rename is exclusive, including FAT/exFAT.
    if os.name == "nt":
        fd, tmp = tempfile.mkstemp(prefix=".codex-transfer-", dir=dest.parent)
        os.close(fd)
        try:
            shutil.copy2(src, tmp)
            os.rename(tmp, dest)
        finally:
            Path(tmp).unlink(missing_ok=True)
    else:
        with src.open("rb") as source, dest.open("xb") as target:
            try:
                shutil.copyfileobj(source, target)
                target.flush()
                shutil.copystat(src, dest)
            except BaseException:
                dest.unlink(missing_ok=True)
                raise


def paths_for(args, source):
    codex_dir = Path(args.codex_home or os.getenv("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    db_dir = Path(args.db_dir or os.getenv("CODEX_SQLITE_HOME") or codex_dir).expanduser().resolve()
    roots = []
    for entry in args.root:
        p = Path(entry).expanduser().absolute()
        if not source:
            check_chain(p)
        p = p.resolve()
        if source and (not p.is_dir() or linked(Path(entry).expanduser().absolute())):
            raise MigrationError(f"Expected a physical project folder: {p}")
        under_worktrees = source and p.is_relative_to(codex_dir / "worktrees") and p != codex_dir / "worktrees"
        if (p == Path(p.anchor) or p == Path.home().resolve() or codex_dir.is_relative_to(p)
                or (p.is_relative_to(codex_dir) and not under_worktrees) or db_dir.is_relative_to(p)
                or (db_dir != codex_dir and p.is_relative_to(db_dir))):
            raise MigrationError(f"Select a project folder, separate from the Codex store: {p}")
        if any(part.casefold() in {".git", ".ssh", ".aws", ".gnupg", ".kube", ".azure"} for part in p.parts):
            raise MigrationError(f"Choose a project folder outside private configuration directories: {p}")
        if p in roots:
            raise MigrationError("Supply each distinct project root once")
        roots.append(p)
    return codex_dir, db_dir, roots


def folder_entries(roots, exclude, handoff_only=False):
    files, dirs, skipped = [], [], []
    for i, root in enumerate(roots):
        seen = set()
        entries = [(root, [], sorted(HANDOFF_NOTES))] if handoff_only else os.walk(root, onerror=walk_error)
        for here, folders, names in entries:
            current = Path(here)
            for name in sorted(folders + names):
                path = current / name
                rel = path.relative_to(root).as_posix()
                if name in folders and path in roots:
                    folders.remove(name)
                    continue
                reason = None
                if omitted(name) or any(fnmatch.fnmatch(rel, pattern) for pattern in exclude):
                    reason = "excluded"
                elif linked(path):
                    reason = "link"
                elif handoff_only and not path.is_file():
                    reason = "missing handoff document"
                elif not (path.is_dir() or path.is_file()):
                    reason = "special file"
                if reason:
                    skipped.append([i, rel, reason])
                    if name in folders:
                        folders.remove(name)
                    continue
                components(rel)
                key = unicodedata.normalize("NFC", rel).casefold()
                if key in seen:
                    raise MigrationError(f"Case or Unicode filename collision in the source tree: {rel}")
                seen.add(key)
                if name in folders:
                    dirs.append([i, rel])
                else:
                    s = path.stat()
                    files.append({"root": i, "path": rel, "bytes": s.st_size,
                                  "mtime_ns": s.st_mtime_ns, "mode": stat.S_IMODE(s.st_mode) & 0o777})
            folders.sort()
    return files, dirs, skipped


def show(m, details=False):
    data = {"project": m["name"], "roots": m["roots"], "selection": m["selection"],
            "files": len(m["files"]), "file_bytes": sum(f["bytes"] for f in m["files"]),
            "threads": len(m["threads"]), "archived": sum(s["rollout"].startswith("archived_sessions/")
                                                         for s in m["threads"]), "excluded_entries": len(m["skipped"])}
    if details:
        data["thread_list"] = [{k: s[k] for k in ("id", "title", "mode", "cwd", "rollout")} for s in m["threads"]]
        data["exclusions"] = m["skipped"]
    print(json.dumps(data, ensure_ascii=False, indent=2))


def source_manifest(args):
    codex_dir, db_dir, roots = paths_for(args, True)
    if args.handoff_only and (len(roots) != 1 or len(args.thread or []) != 1):
        raise MigrationError("--handoff-only requires one project root and one explicit --thread")
    sessions, name, selection = choose(codex_dir, db_dir, roots, args.project_id, args.thread)
    files, dirs, skipped = folder_entries(roots, args.exclude, args.handoff_only)
    if args.handoff_only:
        if {entry["path"] for entry in files} != HANDOFF_NOTES:
            raise MigrationError("Place both AGENTS.md and HANDOFF.md in the project root")
        for entry in files:
            path = roots[0] / entry["path"]
            if "\x00" in path.read_text(encoding="utf-8-sig"):
                raise MigrationError(f"Expected a UTF-8 text document: {path.name}")
    m = {"format": FORMAT, "name": args.name or name, "selection": selection, "roots": list(map(str, roots)),
         "files": files, "dirs": dirs, "threads": sessions, "skipped": skipped, "page_schema": {}}
    return m, db_dir, roots


def export(args):
    m, db_dir, roots = source_manifest(args)
    show(m, args.details)
    if args.command == "list":
        return
    if not m["threads"] and not args.allow_no_chats:
        raise MigrationError("No matching local chats. Check the selection, or use --allow-no-chats for an empty project.")
    dest = Path(args.bundle).expanduser().resolve()
    if dest.exists() or any(dest.is_relative_to(r) for r in roots):
        raise MigrationError("Choose a new bundle filename outside all selected roots")
    if not dest.parent.is_dir():
        raise MigrationError(f"Create or choose an existing output folder: {dest.parent}")
    pages = any(s["mode"] == "paginated" for s in m["threads"])
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".codex-pack-") as scratch:
        staged = Path(scratch) / "bundle.zip"
        with read_db(page_path(db_dir) if pages else None) as db, zipfile.ZipFile(
                staged, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=True) as archive:
            if pages:
                m["page_schema"] = page_schema(db)
                m["page_layout"] = page_layout(db, m["page_schema"])
            for n, f in enumerate(m["files"]):
                path = roots[f["root"]] / f["path"]
                if linked(path) or not path.is_file():
                    raise MigrationError(f"File changed type: {path}")
                before = signature(path)
                if before[2:] != (f["bytes"], f["mtime_ns"]):
                    raise MigrationError(f"File changed during export: {path}")
                with path.open("rb") as source, archive.open(f"files/{n}", "w", force_zip64=True) as out:
                    f["sha256"] = stream_copy(source, out)
                if signature(path) != before:
                    raise MigrationError(f"File changed during export: {path}")
            for s in m["threads"]:
                path = s.pop("_path")
                before = signature(path)
                ident = s["id"]
                with open_rollout(path) as source, archive.open(f"rollouts/{ident}", "w", force_zip64=True) as out:
                    s["sha256"] = stream_copy(source, out)
                s["mtime_ns"] = before[3]
                if s["mode"] == "paginated":
                    with archive.open(f"pages/{ident}", "w", force_zip64=True) as out:
                        s["pages_sha256"], s["counts"] = dump_pages(db, m["page_schema"], ident, out)
                if signature(path) != before:
                    raise MigrationError(f"Thread changed during export: {ident}")
            archive.writestr("manifest.json", line(m))
        exclusive_copy(staged, dest)
    print(f"Bundle: {dest}\nSHA-256: {checksum(dest)}")


def manifest(archive):
    names = archive.namelist()
    if len(names) != len(set(names)) or names.count("manifest.json") != 1:
        raise MigrationError("Duplicate archive members or missing manifest")
    m = json.loads(archive.read("manifest.json"))
    if not isinstance(m, dict) or m.get("format") != FORMAT or not isinstance(m.get("roots"), list) or not m["roots"]:
        raise MigrationError("Unsupported bundle format")
    if (not all(isinstance(m.get(k), list) for k in ("files", "dirs", "threads"))
            or not all(isinstance(row, dict) for k in ("files", "threads") for row in m[k])):
        raise MigrationError("Invalid project manifest")
    roots = [portable_path(value) for value in m["roots"]]
    if len(set(roots)) != len(roots):
        raise MigrationError("Duplicate source root in project manifest")
    expected = {"manifest.json"} | {f"files/{n}" for n in range(len(m["files"]))}
    ids = set()
    for s in m["threads"]:
        ident = s["id"]
        if not re.fullmatch(UID, ident) or ident in ids or s["mode"] not in {"legacy", "paginated"}:
            raise MigrationError("Unrecognized or duplicate thread")
        ids.add(ident)
        parts = components(s["rollout"])
        hit = ROLLOUT.fullmatch(parts[-1])
        dated = len(parts) == 5 and all(re.fullmatch(fmt, v) for fmt, v in zip((r"\d{4}", r"\d{2}", r"\d{2}"), parts[1:4]))
        if (not hit or hit[1].lower() != ident or not parts[-1].endswith(".jsonl")
                or not ((parts[0] == "sessions" and dated) or (parts[0] == "archived_sessions" and (len(parts) == 2 or dated)))):
            raise MigrationError("Invalid active/archived rollout location")
        expected.add(f"rollouts/{ident}")
        if s["mode"] == "paginated":
            expected.add(f"pages/{ident}")
    if set(names) != expected:
        raise MigrationError("Archive member list does not match manifest")
    return m


def stage_pages(archive, session, schema, offsets, path, rollout):
    ident = session["id"]
    with archive.open(f"pages/{ident}") as source, path.open("wb") as out:
        digest = map_pages(source, out, schema, session, offsets, rollout)
    if digest != session["pages_sha256"]:
        raise MigrationError(f"Pagination checksum mismatch: {ident}")


def target_page_status(db, schema, ident, staged):
    rows = iter(page_rows(db, schema, ident))
    first = next(rows, None)
    if first is None:
        return "new"
    digest = hashlib.sha256(line(first))
    for row in rows:
        digest.update(line(row))
    if checksum(staged) != digest.hexdigest():
        raise MigrationError(f"Different existing paginated history for {ident}")
    return "same"


def native_empty_pages(scratch, executable):
    """Ask the target build to initialize its own schema in a disposable Codex home."""
    exe = shutil.which(executable) if executable else None
    if not exe:
        raise MigrationError("A new paginated database needs the target Codex CLI. Supply --codex-bin.")
    # A Windows helper can retain this dummy directory briefly after app-server exits.
    # Keep it separate from the staging directory, which contains real imported files.
    probe = Path(tempfile.mkdtemp(prefix="codex-schema-probe-"))
    try:
        return initialize_pages(probe, scratch / "fresh-history.sqlite", exe)
    finally:
        for attempt in range(12):
            try:
                shutil.rmtree(probe)
                break
            except FileNotFoundError:
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) in (5, 32, 33) and attempt < 11:
                    time.sleep(0.4)
                    continue
                print(f"Temporary schema probe could not be removed: {probe} ({exc})", file=sys.stderr)
                break


def initialize_pages(probe, dbfile, exe):
    from native import Server
    ident = str(uuid.uuid4())
    folder = probe / "sessions/2026/01/01"
    folder.mkdir(parents=True)
    stamp = "2026-01-01T00:00:00.000Z"
    payload = {"id": ident, "cwd": str(probe), "timestamp": stamp, "originator": "codex_cli_rs",
               "cli_version": "0.1", "source": "cli", "model_provider": "openai", "history_mode": "paginated"}
    (folder / f"rollout-2026-01-01T00-00-00-{ident}.jsonl").write_bytes(
        line({"type": "session_meta", "timestamp": stamp, "payload": payload}))
    with Server(exe, probe, probe) as server:
        server.call("thread/list", {"limit": 1})
        server.call("thread/turns/list", {"threadId": ident, "itemsView": "summary"})
    with read_db(page_path(probe)) as source, contextlib.closing(sqlite3.connect(dbfile)) as target:
        if any(source.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in page_schema(source)):
            raise MigrationError("This build's temporary history database is not empty")
        source.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")
    return dbfile


def insert_pages(db, staged):
    with staged.open("rb") as stream:
        for raw in stream:
            table, row = json.loads(raw)
            placeholders = ",".join("?" for _ in row)
            db.execute(f"INSERT INTO {table} VALUES ({placeholders})", row)


def backup_history(db, codex_dir):
    backup_dir = codex_dir / "migration-backups"
    check_chain(backup_dir)
    backup_dir.mkdir(exist_ok=True, parents=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = backup_dir / f"thread_history_1-{stamp}-{uuid.uuid4().hex[:8]}.sqlite"
    with contextlib.closing(sqlite3.connect(backup)) as copy:
        db.backup(copy)
    print(f"Local pre-import history backup: {backup}")


class ImportPlan:
    def __init__(self):
        self.dirs = set()
        self.files = []
        self.existing = {}
        self.new_rollouts = {}
        self.claims = {}
        self.pages = {}
        self.new_pages = set()
        self.same = 0
        self.db_path = None
        self.fresh = False
        self.schema = {}
        self.layout = {}

    def claim(self, path, directory=False):
        check_chain(path)
        key = unicodedata.normalize("NFC", str(path)).casefold()
        old = self.claims.get(key)
        if old and (not directory or old != (str(path), True)):
            raise MigrationError(f"Duplicate or colliding destination: {path}")
        self.claims[key] = (str(path), directory)
        if directory:
            if path.exists() and not path.is_dir():
                raise MigrationError(f"Directory conflicts with an existing file: {path}")
            self.dirs.add(path)

    def add(self, staged, dest, mode, mtime):
        self.claim(dest)
        digest = checksum(staged)
        if dest.exists():
            if not dest.is_file() or checksum(dest) != digest:
                raise MigrationError(f"Content conflict; original kept: {dest}")
            self.existing[dest] = signature(dest)
            self.same += 1
        else:
            os.chmod(staged, 0o600 | (mode & 0o177))
            os.utime(staged, ns=(mtime, mtime))
            self.files.append((staged, dest))
        self.claim(dest.parent, True)

    def apply(self, codex_dir):
        created, dirs = [], []
        with contextlib.ExitStack() as stack:
            db = None
            if self.new_pages and not self.fresh:
                db = stack.enter_context(contextlib.closing(sqlite3.connect(self.db_path.as_uri() + "?mode=rw", uri=True, timeout=8)))
                backup_history(db, codex_dir)
                db.execute("BEGIN IMMEDIATE")
                if page_schema(db) != self.schema or page_layout(db, self.schema) != self.layout:
                    raise MigrationError("Pagination schema changed during preflight")
            try:
                if db:
                    for ident in self.new_pages:
                        staged = self.pages[ident]
                        if target_page_status(db, self.schema, ident, staged) == "same":
                            continue
                        insert_pages(db, staged)
                for path in sorted(self.dirs, key=lambda p: len(p.parts)):
                    check_chain(path)
                    if path.exists() and not path.is_dir():
                        raise MigrationError(f"Destination directory changed: {path}")
                    missing = []
                    current = path
                    while not current.exists():
                        missing.append(current)
                        current = current.parent
                    for new in reversed(missing):
                        new.mkdir()
                        dirs.append(new)
                for staged, dest in self.files:
                    check_chain(dest)
                    exclusive_copy(staged, dest)
                    created.append((dest, signature(dest)))
                if db:
                    db.commit()
            except BaseException:
                if db:
                    db.rollback()
                for path, before in reversed(created):
                    if path.exists() and not linked(path) and signature(path) == before:
                        path.unlink()
                for path in reversed(dirs):
                    with contextlib.suppress(OSError):
                        path.rmdir()
                raise

    def apply_online(self, codex_dir, db_dir):
        """Publish complete files without replacing active chats or exposing incomplete pagination."""
        for folder in sorted(self.dirs, key=lambda p: len(p.parts)):
            check_chain(folder)
            folder.mkdir(parents=True, exist_ok=True)
        with contextlib.ExitStack() as cleanup:
            ready = []
            for staged, dest in self.files:
                check_chain(dest)
                fd, name = tempfile.mkstemp(dir=dest.parent, prefix=".codex-import-", suffix=".tmp")
                os.close(fd)
                tmp = Path(name)
                cleanup.callback(tmp.unlink, missing_ok=True)
                shutil.copy2(staged, tmp)
                ready.append((tmp, dest))

            for dest, before in self.existing.items():
                check_chain(dest)
                if not dest.is_file() or signature(dest) != before:
                    raise MigrationError(f"Destination changed during preflight: {dest}")
            if self.new_rollouts:
                found = rollout_paths(codex_dir)
                indexed, _ = catalog(db_dir)
                for ident in self.new_rollouts:
                    if ident in found or ident in indexed:
                        raise MigrationError(f"Thread {ident} appeared during preflight. Recheck the bundle.")
            for _, dest in ready:
                check_chain(dest)
                if dest.exists():
                    raise MigrationError(f"Destination appeared during preflight: {dest}")

            rollouts = {dest: ident for ident, dest in self.new_rollouts.items()}
            for tmp, dest in ready:
                if dest not in rollouts:
                    publish_ready(tmp, dest)

            db = None
            if self.new_rollouts.keys() & self.pages.keys():
                db = cleanup.enter_context(contextlib.closing(sqlite3.connect(
                    self.db_path.as_uri() + "?mode=rw", uri=True, timeout=8)))
                if self.new_pages:
                    backup_history(db, codex_dir)
            for tmp, dest in ready:
                ident = rollouts.get(dest)
                if ident is None:
                    continue
                if ident not in self.pages:
                    publish_ready(tmp, dest)
                    continue
                self.publish_paginated(db, ident, tmp, dest, codex_dir, db_dir)

    def publish_paginated(self, db, ident, tmp, dest, codex_dir, db_dir):
        staged = self.pages[ident]
        with db:
            db.execute("BEGIN IMMEDIATE")
            if (db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal"
                    or page_schema(db) != self.schema or page_layout(db, self.schema) != self.layout):
                raise MigrationError("The live history store changed during preflight.")
            check_chain(dest)
            if dest.exists():
                raise MigrationError(f"Destination appeared during preflight: {dest}")
            inserted = target_page_status(db, self.schema, ident, staged) == "new"
            if inserted:
                if ident not in self.new_pages:
                    raise MigrationError(f"Pagination changed during preflight for {ident}")
                insert_pages(db, staged)
        # Readers must see committed pages before a rollout can be discovered. Hold a
        # second writer lock through publication so a simultaneous retry or compensation
        # cannot remove matching pages between the final verification and publication.
        with db:
            db.execute("BEGIN IMMEDIATE")
            if target_page_status(db, self.schema, ident, staged) != "same":
                raise MigrationError(f"Pagination changed before publication for {ident}. Re-run preflight.")
            try:
                publish_ready(tmp, dest)
            except (OSError, MigrationError):
                if inserted and ident not in rollout_paths(codex_dir) and ident not in catalog(db_dir)[0]:
                    for table in reversed(self.schema):
                        db.execute(f"DELETE FROM {table} WHERE thread_id=?", (ident,))
                    db.commit()
                else:
                    print(f"Publication stopped for {ident}. Preflight the same bundle to check existing history.",
                          file=sys.stderr)
                raise


def publish_ready(tmp, dest):
    check_chain(dest)
    if os.name == "nt":
        os.rename(tmp, dest)  # Windows refuses to replace a file at this name.
    else:
        os.link(tmp, dest)  # Both are in the destination directory.


def prepare(archive, m, codex_dir, db_dir, roots, scratch, executable, online=False, allow_continued=False):
    old_roots = [portable_path(v) for v in m["roots"]]
    if len(roots) != len(old_roots):
        raise MigrationError(f"Supply {len(old_roots)} target --root folders in manifest order")
    plan = ImportPlan()
    for root in roots:
        plan.claim(root, True)

    def target(i, name):
        if type(i) is not int or not 0 <= i < len(roots):
            raise MigrationError("Invalid project root number")
        parts = components(name)
        if any(omitted(p) for p in parts):
            raise MigrationError(f"Protected file in bundle: {name}")
        for depth in range(1, len(parts)):
            plan.claim(roots[i].joinpath(*parts[:depth]), True)
        return roots[i].joinpath(*parts)

    for i, name in m["dirs"]:
        plan.claim(target(i, name), True)
    for n, f in enumerate(m["files"]):
        dest = target(f["root"], f["path"])
        staged = scratch / f"file-{n}"
        with archive.open(f"files/{n}") as source, staged.open("xb") as out:
            digest = stream_copy(source, out)
        if digest != f["sha256"] or staged.stat().st_size != f["bytes"]:
            raise MigrationError(f"File checksum mismatch: {f['path']}")
        plan.add(staged, dest, f["mode"], f["mtime_ns"])
    seen = rollout_paths(codex_dir)
    registered, _ = catalog(db_dir)
    if any(s["mode"] == "paginated" for s in m["threads"]):
        if not any(db_dir.glob("thread_history_*.sqlite*")):
            if online:
                raise MigrationError("The target has no initialized pagination store. Use the offline import on this target.")
            plan.fresh = True
            plan.db_path = native_empty_pages(scratch, executable)
        else:
            plan.db_path = page_path(db_dir)
    with read_db(plan.db_path) as db:
        if db is not None:
            plan.schema = page_schema(db)
            plan.layout = page_layout(db, plan.schema)
            if plan.schema != m["page_schema"] or plan.layout != m.get("page_layout"):
                raise MigrationError("Source and target pagination schemas differ. Use compatible Codex builds.")
        for s in m["threads"]:
            ident = s["id"]
            dest = codex_dir.joinpath(*components(s["rollout"]))
            candidates = seen.get(ident, [])
            if candidates and candidates != [dest]:
                raise MigrationError(f"Thread ID {ident} already exists at another rollout path or archive state")
            if not candidates and ident in registered:
                raise MigrationError(f"Thread ID {ident} already exists in the target catalog")
            staged = scratch / f"rollout-{ident}"
            with archive.open(f"rollouts/{ident}") as source, staged.open("xb") as out:
                offsets, digest = map_rollout(source, out, ident, old_roots, roots)
            if digest != s["sha256"]:
                raise MigrationError(f"Rollout checksum mismatch: {ident}")
            continued = False
            if candidates:
                check_chain(dest)
                existing_hash = checksum(dest)
                if checksum(staged) != existing_hash:
                    continued = allow_continued and appended_to(staged, dest)
                    for mapping in MAPPINGS[1:]:
                        if continued:
                            break
                        older = scratch / f"previous-mapping-{ident}"
                        with archive.open(f"rollouts/{ident}") as source, older.open("wb") as out:
                            old_offsets, old_digest = map_rollout(source, out, ident, old_roots, roots, mapping=mapping)
                        if old_digest != s["sha256"]:
                            raise MigrationError(f"Rollout checksum mismatch: {ident}")
                        continued = allow_continued and appended_to(older, dest)
                        if checksum(older) == existing_hash or continued:
                            staged, offsets = older, old_offsets
                            break
            else:
                plan.new_rollouts[ident] = dest
            if continued:
                plan.claim(dest)
                plan.existing[dest] = signature(dest)
                plan.same += 1
            else:
                plan.add(staged, dest, 0o600, s["mtime_ns"])
            if s["mode"] == "paginated":
                page_file = scratch / f"pages-{ident}"
                stage_pages(archive, s, plan.schema, offsets, page_file, staged)
                indexed_path = registered.get(ident, {}).get("rollout_path")
                segment = indexed_continuation(codex_dir, s, indexed_path) if candidates else None
                if segment and not allow_continued:
                    raise MigrationError(f"Thread {ident} has a later rollout. Verify the continuation before importing.")
                if continued or segment:
                    verify_prior_pages(db, plan.layout, ident, page_file, dest, segment)
                    if segment:
                        plan.existing[segment[0]] = signature(segment[0])
                    continue
                status = target_page_status(db, plan.schema, ident, page_file)
                if status == "new":
                    if online and candidates:
                        raise MigrationError(f"Existing thread {ident} is missing its pagination. Repair it offline.")
                    plan.new_pages.add(ident)
                elif not candidates and not online:
                    raise MigrationError(f"Orphan paginated history already exists on target: {ident}")
                plan.pages[ident] = page_file
        if online and any(ident in plan.pages for ident in plan.new_rollouts):
            if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                raise MigrationError("This target uses a different SQLite journal mode. Use offline import.")
    if plan.fresh:
        with contextlib.closing(sqlite3.connect(plan.db_path)) as new_db:
            for page_file in plan.pages.values():
                insert_pages(new_db, page_file)
            new_db.commit()
        plan.add(plan.db_path, db_dir / "thread_history_1.sqlite", 0o600, plan.db_path.stat().st_mtime_ns)
    return plan


def print_transcript(archive, m):
    if len(m["threads"]) != 1:
        raise MigrationError("A transcript requires a bundle containing one thread")
    session = m["threads"][0]
    roles = {"UserMessage": "用户", "AgentMessage": "Codex",
             "user_message": "用户", "agent_message": "Codex"}
    digest, items, legacy = hashlib.sha256(), [], []
    with archive.open("rollouts/" + session["id"]) as stream:
        for raw in stream:
            digest.update(raw)
            event = json.loads(raw)
            if event.get("type") != "event_msg":
                continue
            payload = event["payload"]
            if payload["type"] == "item_completed":
                item = payload["item"]
                role = roles.get(item["type"])
                if role:
                    parts = [part["text"] for part in item["content"] if part["type"].lower() == "text"]
                    if parts:
                        items.append((role, "\n\n".join(parts)))
            elif payload["type"] in roles and payload.get("message"):
                legacy.append((roles[payload["type"]], payload["message"]))
    if digest.hexdigest() != session["sha256"]:
        raise MigrationError("Rollout checksum mismatch")
    messages = items or legacy
    if not messages:
        raise MigrationError("No supported saved message events in this thread")
    print("# " + (session["title"] or m["name"]))
    for role, text in messages:
        print(f"\n## {role}\n\n{text}")


def run_import(args):
    bundle = Path(args.bundle).expanduser().resolve()
    if args.sha256 and checksum(bundle).lower() != args.sha256.lower():
        raise MigrationError("Bundle SHA-256 differs from the source copy")
    with zipfile.ZipFile(bundle) as archive:
        m = manifest(archive)
        if args.command == "transcript":
            print_transcript(archive, m)
            return
        show(m, args.details)
        if args.command == "inspect":
            return
        codex_dir, db_dir, roots = paths_for(args, False)
        if any(bundle.is_relative_to(root) for root in roots):
            raise MigrationError("Keep the bundle outside the target project roots")
        with tempfile.TemporaryDirectory(prefix="codex-project-check-") as tmp:
            if sum(i.file_size for i in archive.infolist()) > shutil.disk_usage(tmp).free:
                raise MigrationError("Insufficient temporary space for preflight")
            plan = prepare(archive, m, codex_dir, db_dir, roots, Path(tmp), args.codex_bin, args.online, allow_continued=True)
            print(f"Preflight OK: {len(plan.files)} new files (including rollouts), {plan.same} identical, "
                  f"{len(plan.new_pages)} new paginated histories.")
            if args.apply:
                if args.online:
                    plan.apply_online(codex_dir, db_dir)
                else:
                    plan.apply(codex_dir)
                print("File import complete. Verify history and register project membership in Codex.")
            else:
                print("Preview only. Use --apply to import.")


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    commands = p.add_subparsers(dest="command", required=True)
    for name in ("list", "export", "inspect", "import", "transcript"):
        sub = commands.add_parser(name)
        if name != "transcript":
            sub.add_argument("--details", action="store_true", help="show thread IDs, source folders and exclusions")
        if name in ("list", "export", "import"):
            sub.add_argument("--root", required=True, action="append", help="project folder; repeat in matching order for multiple roots")
            sub.add_argument("--codex-home", help="Codex storage directory on this machine")
            sub.add_argument("--db-dir", help="SQLite directory when configured separately")
        if name in ("list", "export"):
            scope = sub.add_mutually_exclusive_group()
            scope.add_argument("--project-id", help="exact desktop project membership")
            scope.add_argument("--thread", action="append", help="explicit thread UUID; repeat to select several")
            sub.add_argument("--exclude", action="append", default=[], help="additional project-relative filename pattern")
            sub.add_argument("--name", help="display name for the destination project")
            sub.add_argument("--handoff-only", action="store_true",
                             help="export only root AGENTS.md, HANDOFF.md and one explicit thread")
        if name != "list":
            sub.add_argument("--bundle", required=True, help="portable ZIP path")
        if name == "export":
            sub.add_argument("--allow-no-chats", action="store_true", help="intentionally export a project containing only files")
        if name in ("import", "inspect", "transcript"):
            sub.add_argument("--sha256", help="whole ZIP hash from the source machine")
        if name == "import":
            sub.add_argument("--apply", action="store_true", help="write new files and paginated records after preflight")
            sub.add_argument("--online", action="store_true", help="publish new threads while Codex is running; use an initialized compatible pagination store")
            sub.add_argument("--codex-bin", default="codex", help="target Codex CLI for initializing a new history store")
    return p.parse_args()


if __name__ == "__main__":
    try:
        args = arguments()
        if args.command in ("list", "export"):
            export(args)
        else:
            run_import(args)
    except (MigrationError, OSError, sqlite3.Error, zipfile.BadZipFile, KeyError, TypeError, ValueError, EOFError) as e:
        sys.exit(f"Migration stopped: {e}")
