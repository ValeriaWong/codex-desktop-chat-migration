"""Codex rollout discovery, path mapping and scoped paginated-history transfer."""

import bisect
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath


class MigrationError(ValueError):
    pass


UID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ROLLOUT = re.compile(rf"rollout-[\w.-]+-({UID})\.jsonl(?:\.zst)?", re.I)
TABLES = ("thread_turns", "thread_items", "thread_realtime_items", "thread_history_projection_state")
OFFSETS = {"rollout_byte_offset", "rollout_end_byte_offset", "next_rollout_byte_offset"}


def line(value):
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def linked(path):
    try:
        s = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(s.st_mode) or bool(getattr(s, "st_file_attributes", 0) & 0x400)


def walk_error(exc):
    raise exc


def components(text):
    if not isinstance(text, str):
        raise MigrationError("Invalid relative path type")
    parts = text.split("/")
    for part in parts:
        if (not part or part in {".", ".."} or part.endswith((" ", ".")) or
                re.search(r'[<>:"\\|?*\x00-\x1f]', part) or
                re.fullmatch(r"(?i:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])", part.split(".")[0])):
            raise MigrationError(f"Filename is not portable: {text!r}")
    return parts


def portable_path(value):
    if not isinstance(value, str):
        raise MigrationError("Expected an absolute workspace path")
    if value.startswith("\\\\?\\UNC\\"):
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    path = PureWindowsPath(value) if PureWindowsPath(value).drive else PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts:
        raise MigrationError(f"Ambiguous workspace path: {value}")
    return path


def relative_root(value, roots):
    path = portable_path(value)
    for i, root in sorted(enumerate(roots), key=lambda pair: len(pair[1].parts), reverse=True):
        if type(root) is type(path) and path.is_relative_to(root):
            return i, path.relative_to(root)
    return None


@contextlib.contextmanager
def read_db(path):
    if path is None:
        yield None
        return
    if not path.is_file() or linked(path):
        raise MigrationError(f"Database unavailable: {path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=8)
    try:
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def catalog_path(db_dir):
    choices = [(int(m[1]), p) for p in db_dir.glob("state_*.sqlite")
               if (m := re.fullmatch(r"state_(\d+)\.sqlite", p.name))]
    return max(choices)[1] if choices else None


def page_path(db_dir):
    paths = sorted(db_dir.glob("thread_history_*.sqlite"))
    if len(paths) != 1 or paths[0].name != "thread_history_1.sqlite":
        raise MigrationError(f"Need a compatible initialized thread_history_1.sqlite in {db_dir}. "
                             "Check this Codex version and the configured SQLite directory.")
    return paths[0]


def catalog(db_dir):
    records, projects = {}, {}
    with read_db(catalog_path(db_dir)) as db:
        if db is None:
            return records, projects
        cols = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
        if not {"id", "cwd"} <= cols:
            raise MigrationError("Unrecognized Codex thread catalog")
        fields = [c for c in ("id", "cwd", "project_id", "history_mode", "name", "archived") if c in cols]
        for row in db.execute("SELECT " + ",".join(fields) + " FROM threads"):
            records[row[0]] = dict(zip(fields, row))
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {"projects", "project_roots"} <= tables:
            for key, name in db.execute("SELECT id,name FROM projects"):
                projects[key] = {"name": name, "roots": []}
            for key, path in db.execute("SELECT project_id,path FROM project_roots ORDER BY position"):
                if key in projects:
                    projects[key]["roots"].append(path)
    return records, projects


def rollout_paths(codex_dir):
    result = {}
    for folder in ("sessions", "archived_sessions"):
        top = codex_dir / folder
        if linked(top):
            raise MigrationError(f"Use the physical session directory: {top}")
        if not top.exists():
            continue
        for current, dirs, names in os.walk(top, onerror=walk_error):
            base = Path(current)
            dirs[:] = [d for d in dirs if not linked(base / d)]
            for name in names:
                m = ROLLOUT.fullmatch(name)
                if m:
                    result.setdefault(m[1].lower(), []).append(base / name)
    return result


@contextlib.contextmanager
def open_rollout(path):
    if linked(path) or not path.is_file():
        raise MigrationError(f"Expected a regular rollout: {path}")
    with path.open("rb") as raw:
        if path.suffix != ".zst":
            yield raw
            return
        try:
            from compression import zstd
        except ImportError:
            try:
                import zstandard
            except ImportError as exc:
                raise MigrationError("This selected .zst rollout needs Python with compression.zstd "
                                     "or an already available zstandard module.") from exc
            reader = zstandard.ZstdDecompressor().stream_reader(raw)
        else:
            reader = zstd.ZstdFile(raw, "rb")
        import io
        with io.BufferedReader(reader) as stream:
            yield stream


def first_meta(path, ident):
    with open_rollout(path) as stream:
        first = json.loads(stream.readline())
    meta = first.get("payload", {})
    if first.get("type") != "session_meta" or meta.get("id") != ident:
        raise MigrationError(f"Unrecognized rollout header or mismatched thread ID: {path.name}")
    return meta


def choose(codex_dir, db_dir, roots, project_id, requested):
    records, projects = catalog(db_dir)
    paths = rollout_paths(codex_dir)
    requested = set(requested or [])
    path_roots = [portable_path(str(p)) for p in roots]
    if not project_id and not requested:
        matches = [k for k, project in projects.items()
                   if any(portable_path(r) in path_roots for r in project["roots"])]
        if len(matches) > 1:
            raise MigrationError(f"Several projects share these folders; select --project-id from {matches}")
        project_id = next(iter(matches), None)
    if project_id:
        if project_id not in projects:
            raise MigrationError(f"Project not in this local catalog: {project_id}")
        missing = [r for r in projects[project_id]["roots"] if portable_path(r) not in path_roots]
        if missing:
            raise MigrationError(f"Add --root for each additional project folder: {missing}")
    selected = []
    for ident in sorted(requested or (set(paths) | set(records))):
        row = records.get(ident, {})
        if not requested:
            if project_id and row.get("project_id") != project_id:
                continue
            if not project_id and row.get("cwd") and not relative_root(row["cwd"], path_roots):
                continue
        candidates = paths.get(ident, [])
        if len(candidates) != 1:
            raise MigrationError(f"Expected one local rollout for {ident}, found {len(candidates)}")
        path = candidates[0]
        meta = first_meta(path, ident)
        if not requested and not project_id and not relative_root(row.get("cwd") or meta["cwd"], path_roots):
            continue
        if not relative_root(meta["cwd"], path_roots):
            raise MigrationError(f"Thread {ident} also uses {meta['cwd']}; include its working folder with --root")
        modes = {row.get("history_mode") or "legacy", meta.get("history_mode") or "legacy"}
        if modes - {"legacy", "paginated"}:
            raise MigrationError(f"Unrecognized history mode for {ident}: {modes}")
        rel = path.relative_to(codex_dir).as_posix().removesuffix(".zst")
        selected.append({"id": ident, "rollout": rel, "mode": "paginated" if "paginated" in modes else "legacy",
                         "title": row.get("name"), "cwd": meta["cwd"], "_path": path})
    titles_file = codex_dir / "session_index.jsonl"
    titles = {}
    wanted = {s["id"] for s in selected if not s["title"]}
    if wanted and titles_file.is_file() and not linked(titles_file):
        with titles_file.open(encoding="utf-8-sig") as stream:
            for raw in stream:
                entry = json.loads(raw)
                if entry.get("id") in wanted and entry.get("thread_name"):
                    titles[entry["id"]] = entry["thread_name"]
    for s in selected:
        s["title"] = s["title"] or titles.get(s["id"])
    name = projects[project_id]["name"] if project_id else roots[0].name
    return selected, name, project_id or ("explicit IDs" if requested else "working directory")


def page_schema(db):
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
             if not r[0].startswith(("_", "sqlite_"))}
    if not {"thread_turns", "thread_items", "thread_history_projection_state"} <= names or names - set(TABLES):
        raise MigrationError("Unrecognized paginated history schema; use compatible Codex versions")
    schema = {}
    for table in TABLES:
        if table not in names:
            continue
        cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
        if "thread_id" not in cols or any("byte_offset" in c and c not in OFFSETS for c in cols):
            raise MigrationError(f"Unrecognized paginated columns in {table}")
        schema[table] = cols
    return schema


def page_layout(db, schema):
    return {t: [list(r[1:]) for r in db.execute(f"PRAGMA table_info({t})")] for t in schema}


def page_rows(db, schema, ident):
    for table in schema:
        pk = sorted((r[5], r[1]) for r in db.execute(f"PRAGMA table_info({table})") if r[5])
        order = ",".join('"' + c.replace('"', '""') + '"' for _, c in pk)
        for row in db.execute(f"SELECT * FROM {table} WHERE thread_id=? ORDER BY {order}", (ident,)):
            yield table, list(row)


def dump_pages(db, schema, ident, sink):
    digest, counts = hashlib.sha256(), dict.fromkeys(schema, 0)
    for table, row in page_rows(db, schema, ident):
        raw = line([table, row])
        sink.write(raw)
        digest.update(raw)
        counts[table] += 1
    if not counts["thread_history_projection_state"]:
        raise MigrationError(f"Missing pagination checkpoint for {ident}; reopen and verify the source history")
    return digest.hexdigest(), counts


class OffsetMap:
    def __init__(self):
        self.ends, self.starts, self.deltas = [], [], [0]
        self.size = 0

    def record(self, old_size, new_size):
        start = self.size
        self.size += old_size
        if new_size != old_size:
            self.starts.append(start)
            self.ends.append(self.size)
            self.deltas.append(self.deltas[-1] + new_size - old_size)

    def at(self, offset):
        if type(offset) is not int or not 0 <= offset <= self.size:
            raise MigrationError("Pagination checkpoint outside its source rollout")
        i = bisect.bisect_right(self.ends, offset)
        if i < len(self.starts) and self.starts[i] < offset:
            raise MigrationError("Unrecognized intra-record pagination offset")
        return offset + self.deltas[i]


def map_rollout(stream, sink, ident, old_roots, new_roots):
    offsets, digest = OffsetMap(), hashlib.sha256()
    first = True
    session_cwd = None

    def mapped(value):
        match = relative_root(value, old_roots)
        if match is None:
            raise MigrationError(f"Thread {ident} references another workspace, add its root: {value}")
        i, rest = match
        if rest.parts:
            components("/".join(rest.parts))
        return str(new_roots[i].joinpath(*rest.parts))

    for number, raw in enumerate(stream, 1):
        digest.update(raw)
        try:
            event = json.loads(raw)
        except ValueError as exc:
            raise MigrationError(f"Invalid record {number} in rollout {ident}") from exc
        if not isinstance(event, dict):
            raise MigrationError(f"Invalid record {number} in rollout {ident}")
        kind = event.get("type")
        p = event.get("payload")
        if first and (kind != "session_meta" or not isinstance(p, dict) or p.get("id") != ident):
            raise MigrationError(f"Invalid rollout header for {ident}")
        first = False
        updated = raw
        if kind in {"session_meta", "turn_context"} and isinstance(p, dict):
            changed = False
            if p.get("cwd"):
                if kind == "session_meta":
                    session_cwd = new = mapped(p["cwd"])
                elif relative_root(p["cwd"], old_roots) is not None:
                    new = mapped(p["cwd"])
                else:
                    new = session_cwd
                    if not new:
                        raise MigrationError(f"No mapped working directory for {ident}")
                changed = new != p["cwd"]
                p["cwd"] = new
            if kind == "session_meta" and p.get("runtime_workspace_roots"):
                # Only the explicitly mapped source folders become workspace roots on B.
                new = [mapped(r) for r in p["runtime_workspace_roots"] if relative_root(r, old_roots)]
                changed |= new != p["runtime_workspace_roots"]
                p["runtime_workspace_roots"] = new
            if kind == "session_meta" and p.get("project_id"):
                p.pop("project_id")
                changed = True
            if changed:
                updated = line(event)
        sink.write(updated)
        offsets.record(len(raw), len(updated))
    if first:
        raise MigrationError(f"Empty rollout for {ident}")
    return offsets, digest.hexdigest()


def map_pages(stream, sink, schema, session, offsets):
    digest, counts = hashlib.sha256(), dict.fromkeys(schema, 0)
    for raw in stream:
        digest.update(raw)
        table, row = json.loads(raw)
        if table not in schema or not isinstance(row, list) or len(row) != len(schema[table]):
            raise MigrationError("Unexpected pagination row")
        cols = schema[table]
        if row[cols.index("thread_id")] != session["id"]:
            raise MigrationError("Pagination data belongs to another thread")
        for i, col in enumerate(cols):
            if col in OFFSETS and row[i] is not None:
                row[i] = offsets.at(row[i])
        sink.write(line([table, row]))
        counts[table] += 1
    if counts != session["counts"] or not counts.get("thread_history_projection_state"):
        raise MigrationError("Incomplete paginated history")
    return digest.hexdigest()
