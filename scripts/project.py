#!/usr/bin/env python3
"""Verify imported history and restore membership using the local Codex app-server."""

import argparse
import tempfile
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

from history import (MAPPINGS, MigrationError, catalog, components, indexed_continuation, map_rollout, page_layout,
                     page_path, page_schema, portable_path, project_import_key, read_db, relative_root)
from native import Server
from migrate import check_chain, checksum, manifest, paths_for, stage_pages, stream_copy, target_page_status, verify_prior_pages


class Digest:
    def __init__(self):
        self.hash = hashlib.sha256()
        self.size = 0

    def write(self, raw):
        self.hash.update(raw)
        self.size += len(raw)


def matches_rollout(archive, session, path, original, roots, mapping):
    seen_cwds = set()
    expected, actual = Digest(), Digest()
    ident = session["id"]
    with archive.open("rollouts/" + ident) as source:
        offsets, source_hash = map_rollout(source, expected, ident, original, roots, mapping=mapping, seen_cwds=seen_cwds)
    if source_hash != session["sha256"]:
        raise MigrationError(f"Source rollout checksum mismatch: {ident}")
    with path.open("rb") as stream:
        while actual.size < expected.size:
            chunk = stream.read(min(1024 * 1024, expected.size - actual.size))
            if not chunk:
                break
            actual.write(chunk)
    if actual.hash.digest() == expected.hash.digest():
        return offsets, expected.size, seen_cwds
    return None


def verify_imported_files(archive, m, codex_dir, roots, verify_files=False, *, db_dir=None):
    original = [portable_path(p) for p in m["roots"]]
    if len(roots) != len(original) or not all(p.is_dir() for p in roots):
        raise MigrationError("Supply the imported project folders in manifest order")
    observed = {}
    db_dir = db_dir or codex_dir
    paginated = any(s["mode"] == "paginated" for s in m["threads"])
    records = catalog(db_dir)[0] if paginated else {}
    with read_db(page_path(db_dir) if paginated else None) as db, tempfile.TemporaryDirectory() as tmp:
        if paginated:
            schema = page_schema(db)
            layout = page_layout(db, schema)
            if schema != m["page_schema"] or layout != m.get("page_layout"):
                raise MigrationError("Source and target pagination schemas differ")
        for s in m["threads"]:
            ident = s["id"]
            path = codex_dir / s["rollout"]
            check_chain(path)
            for mapping in MAPPINGS:
                match = matches_rollout(archive, s, path, original, roots, mapping)
                if match:
                    break
            if not match:
                raise MigrationError(f"Imported rollout does not match this bundle: {ident}")
            offsets, size, observed[ident] = match
            if s["mode"] == "paginated":
                staged = Path(tmp) / "pages"
                stage_pages(archive, s, schema, offsets, staged, path)
                segment = indexed_continuation(codex_dir, s, records.get(ident, {}).get("rollout_path"))
                if segment or path.stat().st_size > size:
                    verify_prior_pages(db, layout, ident, staged, path, segment)
                elif target_page_status(db, schema, ident, staged) != "same":
                    raise MigrationError(f"Missing paginated history for {ident}")
    if verify_files:
        for number, entry in enumerate(m["files"]):
            i = entry["root"]
            if type(i) is not int or not 0 <= i < len(roots):
                raise MigrationError("Invalid project root number")
            path = roots[i].joinpath(*components(entry["path"]))
            check_chain(path)
            member = archive.getinfo(f"files/{number}")
            with archive.open(member) as source:
                if member.file_size != entry["bytes"] or stream_copy(source) != entry["sha256"]:
                    raise MigrationError(f"Source project file differs from manifest: {entry['path']}")
            if not path.is_file() or checksum(path) != entry["sha256"]:
                raise MigrationError(f"Project file differs from bundle: {path}")
        print(f"Verified SHA-256 for {len(m['files'])} project files.")
    return observed


def desktop_membership(codex_dir, roots, thread_ids):
    """Read saved desktop project memberships without starting or changing the desktop."""
    db_file = codex_dir / ".codex-global-state.sqlite"
    json_file = codex_dir / ".codex-global-state.json"
    try:
        if db_file.is_file():
            with read_db(db_file) as db:
                rows = db.execute("SELECT key, value FROM settings WHERE scope='global' AND key IN "
                                  "('local-projects', 'thread-project-assignments', 'projectless-thread-ids')")
                state = {k: json.loads(v) for k, v in rows}
        elif json_file.is_file():
            check_chain(json_file)
            state = json.loads(json_file.read_text(encoding="utf-8"))
        else:
            return False, "Desktop project settings are unavailable. Check Projects in the running app."
        projects = state.get("local-projects")
        assignments = state.get("thread-project-assignments", {})
        projectless = state.get("projectless-thread-ids", [])
        if not isinstance(projects, dict) or not isinstance(assignments, dict) or not isinstance(projectless, list):
            return False, "This desktop settings format requires checking Projects in the running app."
        wanted = [portable_path(str(p)) for p in roots]
        candidates = []
        for key, project in projects.items():
            if not isinstance(project, dict) or not isinstance(project.get("rootPaths"), list):
                continue
            if [portable_path(p) for p in project["rootPaths"]] == wanted:
                candidates.append(key)
        if not candidates:
            return False, "The target folder is missing from the desktop project list. Add it as a Local project."
        linked = []
        for ident in thread_ids:
            entry = assignments.get(ident)
            if isinstance(entry, dict) and entry.get("projectKind") == "local" and ident not in projectless:
                linked.append(entry.get("projectId"))
        if len(candidates) > 1 and (not linked or len(set(linked)) != 1):
            return False, "Several desktop projects use these folders. Check the intended project in the app."
        verified = max(linked.count(key) for key in candidates)
        if verified != len(thread_ids):
            return False, f"Desktop settings confirm {verified} of {len(thread_ids)} chat memberships. Check the project in the app."
        return True, f"Saved desktop project and {verified} chat memberships verified."
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        return False, "The desktop project list could not be read. Check the project and chats in the running app."


def bundled_turn_ids(archive, m):
    originals = {}
    for session in m["threads"]:
        if session["mode"] != "paginated":
            continue
        ident = session["id"]
        cols = m["page_schema"]["thread_turns"]
        owner, ordinal, turn_id = (cols.index(k) for k in ("thread_id", "rollout_ordinal", "turn_id"))
        digest = hashlib.sha256()
        turns = []
        with archive.open("pages/" + ident) as stream:
            for raw in stream:
                digest.update(raw)
                table, row = json.loads(raw)
                if table == "thread_turns":
                    if len(row) != len(cols) or row[owner] != ident:
                        raise MigrationError(f"Unexpected turn row for {ident}")
                    turns.append((row[ordinal], row[turn_id]))
        ids = [value for _, value in sorted(turns)]
        if (digest.hexdigest() != session["pages_sha256"] or len(ids) != len(set(ids))
                or len(ids) != session["counts"]["thread_turns"]):
            raise MigrationError(f"Invalid source turn index for {ident}")
        originals[ident] = ids
    return originals


def register(server, m, roots, codex_dir, apply, observed, originals, *, preferred=None, imported=None,
             turn_counts=None):
    source_roots = [portable_path(p) for p in m["roots"]]
    projects = list(server.pages("project/list", {}))
    wanted = [portable_path(str(r)) for r in roots]
    ordered = {p["id"]: [portable_path(r["path"]) for r in p["roots"]] for p in projects}
    matches = [p for p in projects if ordered[p["id"]] == wanted]
    if not matches and any(set(paths) == set(wanted) for paths in ordered.values()):
        raise MigrationError("A target project has these folders in a different order. Select the intended roots in Codex.")
    for archived in {s["rollout"].startswith("archived_sessions/") for s in m["threads"]}:
        # The default native listing can discover rollouts added since the last index scan.
        server.call("thread/list", {"archived": archived, "limit": 100, "modelProviders": []})
    metadata = {}
    for s in m["threads"]:
        ident = s["id"]
        thread = server.call("thread/read", {"threadId": ident})["thread"]
        root_index, rest = relative_root(s["cwd"], source_roots)
        expected_cwd = roots[root_index].joinpath(*rest.parts)
        path = thread.get("path")
        if (thread["id"] != ident or not path or (portable_path(path) != portable_path(str(codex_dir / s["rollout"]))
                and not indexed_continuation(codex_dir, s, path))):
            raise MigrationError(f"Unexpected rollout for {ident}: {thread.get('path')}")
        valid_cwds = observed[ident]
        if portable_path(thread["cwd"]) not in valid_cwds:
            raise MigrationError(f"Working directory mismatch for {ident}. Codex returned {thread['cwd']}. "
                                 f"The imported workspace is {expected_cwd}.")
        params = {"threadId": ident, "itemsView": "summary", "sortDirection": "asc"}
        turns = [t["id"] for t in server.pages("thread/turns/list", params)]
        if ident in originals:
            expected_turns = originals[ident]
            if turns[:len(expected_turns)] != expected_turns or len(turns) != len(set(turns)):
                raise MigrationError(f"Codex did not return the original turns in order for {ident}")
            if len(turns) > len(expected_turns):
                print(f"{ident}: all {len(expected_turns)} source turns verified; {len(turns) - len(expected_turns)} later turns retained.")
        metadata[ident] = thread
        if turn_counts is not None:
            turn_counts[ident] = len(turns)
        print(f"{ident}: {len(turns)} turns readable from the imported working directory")
    target = matches[0]["id"] if matches else None
    if preferred:
        if preferred not in {p["id"] for p in matches}:
            raise MigrationError("The desktop project is backed by a different set of folders")
        target = preferred
    elif len(matches) > 1:
        memberships = {t.get("projectId") for t in metadata.values()}
        if len(memberships) != 1 or not memberships.issubset({p["id"] for p in matches}):
            raise MigrationError("Several target projects have these roots; select the intended project in the desktop app")
        target = memberships.pop()
    for ident, thread in metadata.items():
        if thread.get("projectId") and thread["projectId"] != target and not (preferred and thread["projectId"] == imported):
            raise MigrationError(f"Thread {ident} already belongs to a different target project")
    if not apply:
        if target and all(t.get("projectId") == target for t in metadata.values()):
            print(f"Verified project {target} with {len(metadata)} imported threads.")
            return target
        print("History verified. Use --apply to register the missing project membership.")
        return False
    if not target:
        name = m["name"]
        if any(p["name"] == name for p in projects):
            name += " (imported)"
        result = server.call("project/import", {"name": name, "roots": [{"path": str(r)} for r in roots],
                                                "threads": list(metadata), "idempotencyKey": project_import_key(roots)})
        target = result["project"]["id"]
        actual = next((p for p in server.pages("project/list", {}) if p["id"] == target), None)
        if not actual or [portable_path(r["path"]) for r in actual["roots"]] != wanted:
            raise MigrationError("Codex returned a project with different ordered roots")
    else:
        for ident, thread in metadata.items():
            if thread.get("projectId") != target:
                server.call("thread/metadata/update", {"threadId": ident, "projectId": target})
    for s in m["threads"]:
        ident = s["id"]
        if s["title"] and not metadata[ident].get("name"):
            try:
                server.call("thread/name/set", {"threadId": ident, "name": s["title"]})
            except MigrationError as exc:
                if not s["rollout"].startswith("archived_sessions/") or "no rollout found" not in str(exc).lower():
                    raise
                print(f"Archived title retained in bundle only: {ident}  {s['title']}")
        final = server.call("thread/read", {"threadId": ident})["thread"]
        if final.get("projectId") != target:
            raise MigrationError(f"Project membership was not confirmed for {ident}")
    print(f"Verified project {target} with {len(metadata)} imported threads.")
    return target


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bundle", required=True)
    p.add_argument("--root", required=True, action="append")
    p.add_argument("--codex-home")
    p.add_argument("--db-dir")
    p.add_argument("--codex-bin", default="codex", help="Codex CLI executable from the target desktop build")
    p.add_argument("--sha256")
    p.add_argument("--verify-files", action="store_true", help="verify working files against the source snapshot and require confirmed project membership")
    p.add_argument("--verify-desktop", action="store_true", help="also check the saved desktop project list and chat assignments; exit 3 when unconfirmed")
    p.add_argument("--apply", action="store_true")
    args = p.parse_args()
    codex_dir, db_dir, roots = paths_for(args, False)
    bundle = Path(args.bundle).expanduser().resolve()
    if args.sha256 and checksum(bundle).lower() != args.sha256.lower():
        raise MigrationError("Bundle SHA-256 mismatch")
    with zipfile.ZipFile(bundle) as archive:
        m = manifest(archive)
        observed = verify_imported_files(archive, m, codex_dir, roots, args.verify_files, db_dir=db_dir)
        originals = bundled_turn_ids(archive, m)
    exe = shutil.which(args.codex_bin)
    if not exe:
        raise MigrationError("Codex CLI not on PATH; pass --codex-bin or use the target desktop project controls")
    with Server(exe, codex_dir, db_dir) as server:
        registered = register(server, m, roots, codex_dir, args.apply, observed, originals)
    if (args.verify_files or args.verify_desktop) and not registered:
        raise MigrationError("Project membership is pending. Run project.py with --apply to complete registration.")
    if args.verify_desktop:
        confirmed, message = desktop_membership(codex_dir, roots, [s["id"] for s in m["threads"]])
        print(message)
        if not confirmed:
            sys.exit(3)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        sys.exit(f"Project registration stopped: {exc}")
