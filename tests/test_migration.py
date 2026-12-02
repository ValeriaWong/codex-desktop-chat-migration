"""Run with python -B -m unittest discover -s tests in the skill directory."""

import contextlib
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import migrate
import packages
import project
from history import MAPPINGS, MigrationError, line, map_rollout, page_layout, page_schema, project_import_key


class MigrationTests(unittest.TestCase):
    ident = "00000000-0000-4000-8000-000000000001"
    src = "/old/work"

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.home = self.base / "store"
        self.home.mkdir()
        self.root = self.base / "project"
        self.database = self.home / "thread_history_1.sqlite"
        self.zip = self.base / "project.zip"
        self.rel = f"sessions/2026/01/01/rollout-2026-01-01T00-00-00-{self.ident}.jsonl"
        self.rollout = self.home / self.rel
        self.opened = contextlib.ExitStack()
        self.addCleanup(self.opened.close)
        self.db = self.opened.enter_context(contextlib.closing(sqlite3.connect(self.database)))
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE thread_turns(thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER, PRIMARY KEY(thread_id, turn_id));
            CREATE TABLE thread_items(thread_id TEXT, item_id TEXT, PRIMARY KEY(thread_id, item_id));
            CREATE TABLE thread_history_projection_state(thread_id TEXT PRIMARY KEY,
                next_rollout_byte_offset INTEGER, next_rollout_ordinal INTEGER);
        """)
        self.db.execute("INSERT INTO thread_items VALUES ('unrelated', 'keep')")
        self.db.commit()
        self.make_bundle()

    def make_bundle(self):
        def access(path, value):
            return {"access": value, "path": {"type": "path", "path": path}}
        policy = {"entries": [access(self.src, "write"), access(self.src + "/.git", "read"),
                              access("/outside", "write"), access("/restricted", "none"),
                              {"access": "read", "path": {"type": "special", "value": {"kind": "root"}}}]}
        context = {"cwd": self.src, "runtime_workspace_roots": [self.src], "workspace_roots": [self.src],
                   "sandbox_policy": {"writable_roots": [self.src, "/outside"]},
                   "permission_profile": {"file_system": policy}, "file_system_sandbox_policy": policy}
        self.events = [
            {"type": "session_meta", "payload": {"id": self.ident, "cwd": self.src, "history_mode": "paginated"}},
            {"type": "turn_context", "payload": context},
            {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": context}},
            {"type": "world_state", "payload": {"state": {"environments": {"environments": {
                "local": context, "remote": {"cwd": self.src}}}}}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": self.src}},
        ]
        body = b"".join(line(e) for e in self.events)
        pages = (line(["thread_turns", [self.ident, "turn0", 1]]) +
                 line(["thread_history_projection_state", [self.ident, len(body), len(self.events)]]))
        digest = lambda data: hashlib.sha256(data).hexdigest()
        schema = page_schema(self.db)
        self.manifest = {"format": migrate.FORMAT, "name": "test", "roots": [self.src], "dirs": [],
                         "selection": "explicit IDs", "skipped": [], "page_schema": schema,
                         "page_layout": page_layout(self.db, schema),
                         "files": [{"root": 0, "path": "AGENTS.md", "bytes": 4, "sha256": digest(b"note"),
                                    "mode": 0o600, "mtime_ns": 1700000000000000000}],
                         "threads": [{"id": self.ident, "cwd": self.src, "title": None, "mode": "paginated",
                                      "rollout": self.rel, "sha256": digest(body), "pages_sha256": digest(pages),
                                      "mtime_ns": 1700000000000000000, "counts": {
                                          "thread_turns": 1, "thread_items": 0, "thread_history_projection_state": 1}}]}
        with zipfile.ZipFile(self.zip, "x") as z:
            z.writestr("manifest.json", line(self.manifest))
            z.writestr("files/0", b"note")
            z.writestr("rollouts/" + self.ident, body)
            z.writestr("pages/" + self.ident, pages)

    def plan(self):
        scratch = tempfile.TemporaryDirectory(dir=self.base)
        self.addCleanup(scratch.cleanup)
        with zipfile.ZipFile(self.zip) as z:
            return migrate.prepare(z, self.manifest, self.home, self.home, [self.root],
                                   Path(scratch.name), None, online=True, allow_continued=True)

    def apply(self):
        self.plan().apply_online(self.home, self.home)

    def count_pages(self):
        return self.db.execute("SELECT COUNT(*) FROM thread_turns WHERE thread_id=?", (self.ident,)).fetchone()[0]

    def verify(self):
        with zipfile.ZipFile(self.zip) as z:
            project.verify_imported_files(z, self.manifest, self.home, [self.root], True)

    def checkpoint(self, size, ordinal):
        self.db.execute("UPDATE thread_history_projection_state SET next_rollout_byte_offset=?, next_rollout_ordinal=? "
                        "WHERE thread_id=?", (size, ordinal, self.ident))
        self.db.commit()

    def test_structured_local_paths_and_idempotency(self):
        self.apply()
        rows = [json.loads(v)["payload"] for v in self.rollout.read_bytes().splitlines()]
        env = rows[3]["state"]["environments"]["environments"]
        for ctx in (rows[1], rows[2]["thread_settings"], env["local"]):
            self.assertEqual(ctx["workspace_roots"], [str(self.root)])
            self.assertEqual(ctx["sandbox_policy"]["writable_roots"], [str(self.root)])
            for acl in (ctx["permission_profile"]["file_system"], ctx["file_system_sandbox_policy"]):
                self.assertEqual([r["path"].get("path") for r in acl["entries"]],
                                 [str(self.root), str(self.root / ".git"), "/restricted", None])
        self.assertEqual(env["remote"]["cwd"], self.src)
        self.assertEqual(rows[4]["message"], self.src)
        self.assertEqual(self.plan().same, 2)
        self.verify()

    def test_workspace_race_before_sqlite_publication(self):
        publish = migrate.publish_ready
        def race(tmp, dest):
            if dest.name == "AGENTS.md":
                dest.write_bytes(b"local edit")
            publish(tmp, dest)
        with patch.object(migrate, "publish_ready", side_effect=race), self.assertRaises(FileExistsError):
            self.apply()
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), b"local edit")
        self.assertFalse(self.rollout.exists())
        self.assertEqual(self.count_pages(), 0)

    def test_existing_desktop_mapper_is_recognized_without_rewrite(self):
        with patch.object(migrate, "map_rollout", side_effect=lambda *a: map_rollout(*a, mapping=MAPPINGS[1])):
            self.apply()
        before = self.rollout.read_bytes()
        self.assertEqual(self.plan().same, 2)
        self.verify()
        self.assertEqual(self.rollout.read_bytes(), before)

    def test_rollout_publication_failure_and_retry(self):
        publish = migrate.publish_ready
        def fail(tmp, dest):
            if dest == self.rollout:
                self.assertEqual(self.count_pages(), 1)  # Visible from an independent connection.
                raise OSError("simulated destination error")
            publish(tmp, dest)
        with patch.object(migrate, "publish_ready", side_effect=fail), self.assertRaises(OSError):
            self.apply()
        self.assertEqual(self.count_pages(), 0)
        self.assertFalse(self.rollout.exists())
        self.assertEqual(self.db.execute("SELECT * FROM thread_items").fetchall(), [("unrelated", "keep")])
        self.apply()
        self.verify()

    def test_retry_after_interruption_between_commit_and_publication(self):
        original = self.plan()
        migrate.insert_pages(self.db, original.pages[self.ident])
        self.db.commit()
        self.assertFalse(self.rollout.exists())
        self.assertFalse(self.plan().new_pages)
        self.apply()
        self.verify()
        self.assertEqual(self.count_pages(), 1)

    def test_same_file_continuation_checkpoint(self):
        self.apply()
        with self.rollout.open("ab") as out:
            out.write(line({"type": "event_msg", "payload": {"type": "agent_message", "message": "later"}}))
        size, ordinal = self.rollout.stat().st_size, len(self.events) + 1
        self.checkpoint(size, ordinal)
        self.verify()
        self.assertEqual(self.plan().same, 2)
        for bad in ((0, ordinal), (size - 1, ordinal), (size, ordinal + 1), (size + 1, ordinal)):
            with self.subTest(bad=bad):
                self.checkpoint(*bad)
                for verify in (self.verify, self.plan):
                    with self.assertRaises(MigrationError):
                        verify()

    def test_segment_checkpoint_must_connect_to_original(self):
        self.apply()
        base_size = self.rollout.stat().st_size
        count = len(self.events)
        segment = self.rollout.with_name(self.rollout.stem + "_00000000-0000-4000-8000-000000000002.jsonl")
        base = {"thread_id": self.ident, "end_byte_offset": base_size, "end_ordinal_exclusive": count}
        head = {"type": "session_meta", "payload": {"id": self.ident, "session_id": self.ident,
                                                     "history_mode": "paginated", "history_base": base}}
        segment.write_bytes(line(head))
        with contextlib.closing(sqlite3.connect(self.home / "state_5.sqlite")) as state:
            state.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, cwd TEXT, rollout_path TEXT)")
            state.execute("INSERT INTO threads VALUES (?,?,?)", (self.ident, str(self.root), str(segment)))
            state.commit()
        self.checkpoint(base_size + segment.stat().st_size, count + 1)
        self.verify()
        self.assertEqual(self.plan().same, 2)
        base["end_byte_offset"] -= 1
        segment.write_bytes(line(head))
        with self.assertRaises(MigrationError):
            self.verify()
        with self.assertRaises(MigrationError):
            self.plan()

    def test_wrong_primary_root_never_receives_chats(self):
        roots = [self.base / "A", self.base / "B"]
        class Server:
            def pages(self, *args):
                return [{"id": "other", "roots": [{"path": str(p)} for p in reversed(roots)]}]
            def call(self, *args):
                raise AssertionError("unexpected mutation")
        with self.assertRaisesRegex(MigrationError, "order"):
            project.register(Server(), {"roots": list(map(str, roots)), "threads": []}, roots,
                             self.home, True, {}, {})
        self.assertNotEqual(project_import_key(roots), project_import_key(roots[::-1]))
        self.assertEqual(project_import_key(roots[:1]), project_import_key(roots[:1], legacy=True))


class PackageTests(unittest.TestCase):
    @staticmethod
    def archive(entries):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for name, data in entries.items():
                z.writestr(name, data)
        return out.getvalue()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.child = self.archive({"manifest.json": line({"name": "project", "format": migrate.FORMAT,
                                  "roots": ["/src/project"], "threads": [], "dirs": [], "files": []})})
        self.digest = hashlib.sha256(self.child).hexdigest()
        self.entries = {"tools/alpha.zip": self.child, "tools/原版技能/skill.zip": self.archive({"SKILL.md": "skill"}),
                        "tools/项目外附件/nested.zip": self.child, "tools/SHA256SUMS.txt": self.digest + " *alpha.zip\n"}

    def test_split_wrapped_collection_uses_relative_checksums(self):
        blob = self.archive(self.entries)
        pieces = (blob[:13], blob[13:-11], blob[-11:])
        for i, part in enumerate(pieces, 1):
            (self.root / f"all.zip.{i:03}").write_bytes(part)
        parts = packages.bundle_parts(self.root / "all.zip.001")
        self.assertEqual(packages.bundle_hash(parts), hashlib.sha256(blob).hexdigest())
        with packages.open_bundle(parts) as stream:
            paths = packages.package_paths(stream, self.root)
        self.assertEqual([p.read_bytes() for p in paths], [self.child])
        self.assertFalse((self.root / "all.zip").exists())
        (self.root / "all.zip.002").unlink()
        with self.assertRaises(MigrationError):
            packages.bundle_parts(parts[0])

    def test_bad_or_missing_child_checksum_stops_selection(self):
        for expected in ("0" * 64 + "  alpha.zip", "", self.digest + "  missing.zip",
                         self.digest + "  alpha.zip\n" + self.digest + "  ./alpha.zip"):
            with self.subTest(expected=expected[:12]), tempfile.TemporaryDirectory(dir=self.root) as out:
                entries = {**self.entries, "tools/SHA256SUMS.txt": expected}
                archive = io.BytesIO(self.archive(entries))
                with self.assertRaises(MigrationError):
                    packages.package_paths(archive, Path(out), ["alpha.zip"])


if __name__ == "__main__":
    unittest.main()
