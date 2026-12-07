"""离线保存当前 Git 备份范围引用的本地 LFS 对象。"""

import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from knowledge_writer import KnowledgeError, canonical_root, directory, safe_parts


# Git LFS 只把小于 1024 字节的普通 Git blob 当作潜在指针。
POINTER_LIMIT = 1024
POINTER_VERSIONS = (
    b"https://git-lfs.github.com/spec/v1",
    b"https://hawser.github.com/spec/v1",
    b"http://git-media.io/v/2",
)
GIT_OID = re.compile(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
POINTER_BODY = re.compile(rb"oid sha256:([a-f0-9]{64})\nsize (0|[1-9][0-9]*)\n\Z")


def _git(project, *command, data=b"", allowed=(0,)):
    env = {key: val for key, val in os.environ.items() if not key.startswith("GIT_")}
    env.update({
        "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1",
    })
    try:
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(project), *command],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise KnowledgeError(f"lfs_git_read_failed: {command[0]}") from error
    if result.returncode not in allowed:
        raise KnowledgeError(f"lfs_git_read_failed: {command[0]} (exit {result.returncode})")
    return result.stdout


def _refs(project):
    result = {}
    try:
        for row in _git(project, "for-each-ref", "--format=%(refname)%09%(objectname)").splitlines():
            name, oid = row.split(b"\t", 1)
            if not GIT_OID.fullmatch(oid):
                raise ValueError()
            result[name.decode()] = oid.decode()
        head = _git(project, "rev-parse", "--verify", "--quiet", "HEAD", allowed=(0, 1)).strip()
        if head:
            if not GIT_OID.fullmatch(head):
                raise ValueError()
            result["HEAD"] = head.decode()
    except ValueError as error:
        raise KnowledgeError("lfs_git_refs_unverified") from error
    return result


def _git_blobs(project, refs):
    roots = sorted(set(refs.values()))
    revision_input = "".join(oid + "\n" for oid in roots).encode()
    wanted = set(_git(project, "rev-list", "--objects", "--no-object-names", "--stdin",
                      data=revision_input).splitlines()) if roots else set()
    for row in _git(project, "ls-files", "--stage", "-z").split(b"\0"):
        if row:
            mode, object_id, _ = row.split(b"\t", 1)[0].split()
            if mode != b"160000":
                wanted.add(object_id)
    if not wanted:
        return
    if any(not GIT_OID.fullmatch(oid) for oid in wanted):
        raise KnowledgeError("lfs_git_object_identity_invalid")
    records = _git(project, "cat-file", "--batch-check", data=b"\n".join(sorted(wanted)) + b"\n").splitlines()
    if len(records) != len(wanted):
        raise KnowledgeError("lfs_git_object_coverage_incomplete")
    sizes = {}
    for row in records:
        fields = row.split()
        if len(fields) != 3 or not fields[2].isdigit():
            raise KnowledgeError(f"lfs_git_object_unavailable: {fields[0].decode()}")
        if fields[1] == b"blob" and int(fields[2]) < POINTER_LIMIT:
            sizes[fields[0]] = int(fields[2])
    small_blobs = list(sizes)
    for offset in range(0, len(small_blobs), 1024):
        batch = small_blobs[offset:offset + 1024]
        stream = io.BytesIO(_git(project, "cat-file", "--batch", data=b"\n".join(batch) + b"\n"))
        for oid in batch:
            if stream.readline().split() != [oid, b"blob", str(sizes[oid]).encode()]:
                raise KnowledgeError(f"lfs_git_blob_unverified: {oid.decode()}")
            raw = stream.read(sizes[oid])
            if stream.read(1) != b"\n":
                raise KnowledgeError(f"lfs_git_blob_truncated: {oid.decode()}")
            yield oid.decode(), raw


def _read_working_pointer(project, relative):
    parts = safe_parts(relative)
    if ".git" in parts:
        raise KnowledgeError("lfs_working_path_invalid")
    try:
        with directory(project, parts[:-1]) as parent:
            before = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode) or before.st_size >= POINTER_LIMIT:
                return None
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                raw = stream.read(POINTER_LIMIT)
                after = os.fstat(stream.fileno())
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
        ):
            raise KnowledgeError(f"lfs_working_path_changed: {relative}")
        return raw
    except FileNotFoundError:
        return None
    except OSError as error:
        raise KnowledgeError(f"lfs_working_path_unreadable: {relative}") from error


def _pointer(raw, source):
    signature = raw.lstrip().partition(b"\n")[0].split()
    if len(signature) < 2 or signature[0] != b"version":
        return None
    version = signature[1]
    if version not in POINTER_VERSIONS:
        if version.startswith((b"https://git-lfs.github.com/spec/", b"https://hawser.github.com/spec/")):
            raise KnowledgeError(f"lfs_pointer_unsupported_version: {source}")
        return None
    prefix = b"version " + version + b"\n"
    match = POINTER_BODY.fullmatch(raw[len(prefix):]) if raw.startswith(prefix) else None
    if match is None or int(match[2]) > 2 ** 63 - 1:
        raise KnowledgeError(f"lfs_pointer_unsupported: {source}")
    return match[1].decode(), int(match[2])


def _storage(project):
    common = Path(os.fsdecode(_git(project, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\n")))
    common = common.resolve(strict=True)
    raw = _git(project, "config", "--null", "--path", "--get", "lfs.storage", allowed=(0, 1))
    configured = Path(os.fsdecode(raw.removesuffix(b"\0"))) if raw.removesuffix(b"\0") else Path("lfs")
    root = Path(os.path.abspath(common / configured))
    if root != common and common not in root.parents:
        raise KnowledgeError("lfs_storage_outside_git_directory")
    return common, root.relative_to(common).parts + ("objects",)


def _copy_object(common, storage, destination, oid, size):
    parts = (oid[:2], oid[2:4], oid)
    target = destination.joinpath("objects", *parts)
    try:
        with directory(common, storage + parts[:-1]) as parent:
            fd = os.open(oid, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise KnowledgeError(f"lfs_object_not_regular: {oid}")
                if info.st_size != size:
                    raise KnowledgeError(f"lfs_object_size_mismatch: {oid}")
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with target.open("xb") as output:
                    remaining = size
                    while remaining:
                        chunk = source.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise KnowledgeError(f"lfs_object_size_mismatch: {oid}")
                        output.write(chunk)
                        remaining -= len(chunk)
                    if source.read(1):
                        raise KnowledgeError(f"lfs_object_size_mismatch: {oid}")
                    output.flush()
                    os.fsync(output.fileno())
    except FileNotFoundError as error:
        raise KnowledgeError(f"lfs_object_missing: {oid}") from error
    except OSError as error:
        raise KnowledgeError(f"lfs_object_copy_failed: {oid}") from error
    # 从备份本身独立回读，不能用源对象的摘要替代。
    hashed = hashlib.sha256()
    try:
        with target.open("rb") as stored:
            for block in iter(lambda: stored.read(1024 * 1024), b""):
                hashed.update(block)
        verified_size = target.stat().st_size
    except OSError as error:
        raise KnowledgeError(f"lfs_object_readback_failed: {oid}") from error
    if verified_size != size or hashed.hexdigest() != oid:
        raise KnowledgeError(f"lfs_object_checksum_mismatch: {oid}")
    return {"oid": oid, "size": size, "path": target.relative_to(destination).as_posix()}


def backup_lfs(project: Path, destination: Path, working_paths=(), *, working_root=None) -> dict:
    project = canonical_root(project)
    working_root = project if working_root is None else canonical_root(working_root)
    requested = Path(destination).expanduser()
    if requested.is_symlink() or not requested.name or requested.name == "..":
        raise KnowledgeError("lfs_destination_unavailable")
    destination = requested.parent.resolve() / requested.name
    if destination == project or project in destination.parents:
        raise KnowledgeError("lfs_destination_in_project")
    actual = Path(os.fsdecode(_git(project, "rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve()
    if actual != project:
        raise KnowledgeError("lfs_git_root_mismatch")
    refs = _refs(project)
    pointers = {}

    def collect(raw, source):
        pointer = _pointer(raw, source)
        if pointer is not None:
            oid, size = pointer
            if pointers.setdefault(oid, size) != size:
                raise KnowledgeError(f"lfs_pointer_size_conflict: {oid}")
        return pointer is not None

    for blob, raw in _git_blobs(project, refs):
        collect(raw, f"Git blob {blob}")
    paths = list(dict.fromkeys(os.fspath(path) for path in working_paths))
    working_pointers = 0
    for path in paths:
        raw = _read_working_pointer(working_root, path)
        if raw is not None and collect(raw, path):
            working_pointers += 1
    common, storage = _storage(project) if pointers else (None, None)
    try:
        destination.mkdir(mode=0o700)
    except OSError as error:
        raise KnowledgeError("lfs_destination_unavailable") from error
    try:
        objects = [_copy_object(common, storage, destination, oid, size)
                   for oid, size in sorted(pointers.items())]
        if _refs(project) != refs:
            raise KnowledgeError("lfs_git_refs_changed")
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return {
        "verified": True, "source_refs": refs, "objects": objects,
        "working_paths_examined": len(paths), "working_pointers": working_pointers,
    }
