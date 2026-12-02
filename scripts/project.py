#!/usr/bin/env python3
"""Verify imported history and restore membership using the local Codex app-server."""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from history import MigrationError, map_rollout, portable_path, relative_root
from native import Server
from migrate import check_chain, checksum, manifest, paths_for


class Digest:
    def __init__(self):
        self.hash = hashlib.sha256()
        self.size = 0

    def write(self, raw):
        self.hash.update(raw)
        self.size += len(raw)


def verify_imported_files(archive, m, codex_dir, roots):
    original = [portable_path(p) for p in m["roots"]]
    if len(roots) != len(original) or not all(p.is_dir() for p in roots):
        raise MigrationError("Supply the imported project folders in manifest order")
    for s in m["threads"]:
        path = codex_dir / s["rollout"]
        check_chain(path)
        expected, actual = Digest(), Digest()
        with archive.open("rollouts/" + s["id"]) as source:
            _, source_hash = map_rollout(source, expected, s["id"], original, roots)
        if source_hash != s["sha256"]:
            raise MigrationError("Source rollout checksum mismatch")
        with path.open("rb") as stream:
            while actual.size < expected.size:
                chunk = stream.read(min(1024 * 1024, expected.size - actual.size))
                if not chunk:
                    break
                actual.write(chunk)
        if actual.hash.digest() != expected.hash.digest():
            raise MigrationError(f"Imported rollout does not match this bundle: {s['id']}")


def register(server, m, roots, codex_dir, apply):
    original = [portable_path(p) for p in m["roots"]]
    projects = list(server.pages("project/list", {}))
    wanted = {portable_path(str(r)) for r in roots}
    matches = [p for p in projects if {portable_path(r["path"]) for r in p["roots"]} == wanted]
    if len(matches) > 1:
        raise MigrationError("Several target projects have these roots; select the intended project in the desktop app")
    target = matches[0]["id"] if matches else None
    for archived in {s["rollout"].startswith("archived_sessions/") for s in m["threads"]}:
        # The default native listing can discover rollouts added since the last index scan.
        server.call("thread/list", {"archived": archived, "limit": 100, "modelProviders": []})
    metadata = {}
    for s in m["threads"]:
        ident = s["id"]
        thread = server.call("thread/read", {"threadId": ident})["thread"]
        root_index, rest = relative_root(s["cwd"], original)
        expected_cwd = roots[root_index].joinpath(*rest.parts)
        if (thread["id"] != ident or portable_path(thread["cwd"]) != portable_path(str(expected_cwd))
                or not thread.get("path") or portable_path(thread["path"]) != portable_path(str(codex_dir / s["rollout"]))):
            raise MigrationError(f"Native thread path or working directory mismatch: {ident}")
        if thread.get("projectId") and thread["projectId"] != target:
            raise MigrationError(f"Thread {ident} already belongs to a different target project")
        turns = sum(1 for _ in server.pages("thread/turns/list", {"threadId": ident, "itemsView": "summary"}))
        if s["mode"] == "paginated" and turns != s["counts"]["thread_turns"]:
            raise MigrationError(f"Codex returned {turns} turns for {ident}; expected {s['counts']['thread_turns']}")
        metadata[ident] = thread
        print(f"{ident}: {turns} turns readable from the imported working directory")
    if not apply:
        print("Project checked. Use --apply to register missing membership and names.")
        return
    if not target:
        name = m["name"]
        if any(p["name"] == name for p in projects):
            name += " (imported)"
        key = hashlib.sha256(json.dumps(sorted(map(str, wanted))).encode()).hexdigest()
        result = server.call("project/import", {"name": name, "roots": [{"path": str(r)} for r in roots],
                                                "threads": list(metadata), "idempotencyKey": "codex-migration-" + key})
        target = result["project"]["id"]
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


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bundle", required=True)
    p.add_argument("--root", required=True, action="append")
    p.add_argument("--codex-home")
    p.add_argument("--db-dir")
    p.add_argument("--codex-bin", default="codex", help="Codex CLI executable from the target desktop build")
    p.add_argument("--sha256")
    p.add_argument("--apply", action="store_true")
    args = p.parse_args()
    codex_dir, db_dir, roots = paths_for(args, False)
    bundle = Path(args.bundle).expanduser().resolve()
    if args.sha256 and checksum(bundle).lower() != args.sha256.lower():
        raise MigrationError("Bundle SHA-256 mismatch")
    with zipfile.ZipFile(bundle) as archive:
        m = manifest(archive)
        verify_imported_files(archive, m, codex_dir, roots)
    exe = shutil.which(args.codex_bin)
    if not exe:
        raise MigrationError("Codex CLI not on PATH; pass --codex-bin or use the target desktop project controls")
    with Server(exe, codex_dir, db_dir) as server:
        register(server, m, roots, codex_dir, args.apply)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        sys.exit(f"Project registration stopped: {exc}")
