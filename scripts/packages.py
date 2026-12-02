"""Read a portable project or a collection of project ZIPs, including byte-split ZIPs."""

import bisect
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import unicodedata
import zipfile
from pathlib import Path, PurePosixPath

from history import MigrationError, components
from migrate import FORMAT, manifest, signature, stream_copy


def bundle_parts(path):
    if path.suffix.lower() == ".zip":
        return [path]
    if not path.name.lower().endswith(".zip.001"):
        raise MigrationError("请选择迁移 ZIP 或按字节分割的第一卷 .zip.001。")
    prefix = path.name[:-3]
    pattern = re.compile(re.escape(prefix) + r"(\d{3,})$", re.I)
    numbered = sorted((int(m[1]), p) for p in path.parent.iterdir() if (m := pattern.fullmatch(p.name)))
    if [i for i, _ in numbered] != list(range(1, len(numbered) + 1)) or not numbered:
        raise MigrationError("分卷序号缺失或重复。请将同一 ZIP 的所有分卷放在同一目录。")
    parts = [p for _, p in numbered]
    if any(not p.is_file() or not p.stat().st_size for p in parts):
        raise MigrationError("迁移分卷不是有效的非空文件。")
    return parts


def bundle_signature(path):
    return tuple((p, signature(p)) for p in bundle_parts(path))


def bundle_hash(parts):
    digest = hashlib.sha256()
    for part in parts:
        with part.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
    return digest.hexdigest()


class SplitReader(io.RawIOBase):
    """A seekable read-only view of consecutive byte slices of a single ZIP."""

    def __init__(self, streams):
        super().__init__()
        self.streams = streams
        self.ends = []
        total = 0
        for stream in streams:
            total += os.fstat(stream.fileno()).st_size
            self.ends.append(total)
        self.position = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=os.SEEK_SET):
        if whence == os.SEEK_CUR:
            offset += self.position
        elif whence == os.SEEK_END:
            offset += self.ends[-1]
        elif whence != os.SEEK_SET:
            raise ValueError("Invalid seek mode")
        if offset < 0:
            raise OSError("Negative seek")
        self.position = offset
        return offset

    def readinto(self, buffer):
        view = memoryview(buffer)
        count = 0
        while count < len(view) and self.position < self.ends[-1]:
            i = bisect.bisect_right(self.ends, self.position)
            start = self.ends[i - 1] if i else 0
            stream = self.streams[i]
            stream.seek(self.position - start)
            n = stream.readinto(view[count:count + min(len(view) - count, self.ends[i] - self.position)])
            if not n:
                raise MigrationError("读取期间分卷发生截断。")
            self.position += n
            count += n
        return count


@contextlib.contextmanager
def open_bundle(parts):
    if len(parts) == 1:
        yield parts[0]
        return
    with contextlib.ExitStack() as stack:
        streams = [stack.enter_context(p.open("rb")) for p in parts]
        yield stack.enter_context(io.BufferedReader(SplitReader(streams)))


def member_name(raw):
    name = raw.replace("\\", "/").removeprefix("./")
    components(name)
    return name


def outer_index(archive):
    members, canonical = {}, set()
    for info in archive.infolist():
        if info.is_dir():
            continue
        name = member_name(info.filename)
        key = unicodedata.normalize("NFC", name).casefold()
        if key in canonical:
            raise MigrationError(f"合包成员重名：{name}")
        canonical.add(key)
        members[name] = info
    return members


# These are auxiliary directories in the existing bulk exporter. Other layouts
# are recognized by the format in each child archive, without running its tools.
AUX_DIRS = {"原版技能", "导入工具", "项目外附件", "attachments", "tools"}


def collection_root(members):
    parents = [PurePosixPath(p).parts[:-1] for p in members if p.lower().endswith((".zip", "sha256sums.txt"))]
    shared = []
    for names in zip(*parents):
        if len(set(names)) != 1:
            break
        shared.append(names[0])
    return PurePosixPath(*shared)


def auxiliary(name, root):
    path = PurePosixPath(name)
    return path.is_relative_to(root) and any(p.casefold() in AUX_DIRS for p in path.relative_to(root).parts[:-1])


def checksum_lists(archive, members, root):
    checks = {}
    for name, info in members.items():
        path = PurePosixPath(name)
        if path.name.casefold() != "sha256sums.txt" or auxiliary(name, root):
            continue
        records = checks[path.parent] = {}
        with archive.open(info) as src, io.TextIOWrapper(src, encoding="utf-8-sig") as lines:
            for raw in lines:
                if not raw.strip():
                    continue
                match = re.fullmatch(r"([0-9a-fA-F]{64})[ \t]+\*?(.+)", raw.rstrip("\r\n"))
                if not match:
                    raise MigrationError(f"{name} 的校验行格式不正确")
                key = str(path.parent / member_name(match[2]))
                if key in records or key not in members:
                    raise MigrationError(f"{name} 包含重复或缺失的成员：{key}")
                records[key] = match[1].lower()
    return checks


def project_members(members, selected, root):
    options = [name for name in members if name.lower().endswith(".zip")]
    if not selected:
        return [name for name in options if not auxiliary(name, root)]
    chosen = set()
    for raw in selected:
        name = member_name(raw)
        matches = [p for p in options if p == name] or [p for p in options if PurePosixPath(p).name == name]
        if len(matches) != 1:
            raise MigrationError(f"--project-zip 须唯一匹配一个项目子包：{name}")
        chosen.add(matches[0])
    return [p for p in options if p in chosen]


def is_project(path):
    with zipfile.ZipFile(path) as child:
        names = child.namelist()
        payload = any(n.startswith(("rollouts/", "pages/", "files/")) for n in names)
        if "manifest.json" not in names:
            if payload:
                raise MigrationError("项目子包缺少 manifest.json")
            return False
        value = json.loads(child.read("manifest.json"))
        fmt = value.get("format") if isinstance(value, dict) else None
        if fmt == FORMAT:
            manifest(child)
            return True
        if payload or str(fmt).startswith("codex-local-project/"):
            raise MigrationError(f"不支持的项目子包格式：{fmt}")
        return False


def package_paths(source, temporary, selected=()):
    with zipfile.ZipFile(source) as outer:
        if "manifest.json" in outer.namelist():
            header = json.loads(outer.read("manifest.json"))
            fmt = header.get("format") if isinstance(header, dict) else None
            if str(fmt).startswith("codex-local-project/") or not any(n.lower().endswith(".zip") for n in outer.namelist()):
                manifest(outer)
                if selected:
                    raise MigrationError("--project-zip 仅适用于外层合包。")
                return [source]
        members = outer_index(outer)
        root = collection_root(members)
        checks = checksum_lists(outer, members, root)
        paths = []
        for idx, name in enumerate(project_members(members, selected, root)):
            info = members[name]
            if info.file_size > shutil.disk_usage(temporary).free:
                raise MigrationError(f"临时空间不足以展开 {name}。可用 --project-zip 单独选择一个项目。")
            dest = temporary / f"project-{idx}.zip"
            with outer.open(info) as src, dest.open("xb") as out:
                digest = stream_copy(src, out)
            # Paths in SHA256SUMS are relative to that list, even under a wrapper folder.
            ancestors = PurePosixPath(name).parents
            expected = [rows[name] for directory, rows in checks.items() if directory in ancestors and name in rows]
            if any(value != digest for value in expected):
                raise MigrationError(f"子包 SHA-256 与合包清单不一致：{name}")
            if not is_project(dest):
                if selected:
                    raise MigrationError(f"所选 ZIP 不是项目迁移包：{name}")
                dest.unlink()
                continue
            if checks and not expected:
                raise MigrationError(f"合包清单缺少项目子包摘要：{name}")
            paths.append(dest)
        if not paths:
            raise MigrationError("没有找到包含受支持 manifest.json 的项目 ZIP。")
        return paths
