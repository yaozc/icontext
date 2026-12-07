"""创建并离线核验父仓库引用的 Git 子模块备份。"""

import os
from pathlib import Path
import selectors
import subprocess
import tempfile
import time

from knowledge_writer import KnowledgeError, canonical_root, directory, safe_parts, source_version


HISTORY_ROOT_LIMIT = 1024
HISTORY_COMMIT_LIMIT = 10000
HISTORY_BYTE_LIMIT = 32 * 1024 * 1024
HISTORY_PIN_LIMIT = 4096


def _retained_refs(project, *, allow_unborn=False):
    from finalize import run_git

    refs, commits, trees = {}, set(), set()
    rows = run_git(project, "for-each-ref",
                   "--format=%(refname)%09%(objectname)%09%(objecttype)%09%(*objectname)%09%(*objecttype)")
    for row in rows.splitlines():
        name, oid, kind, peeled, peeled_kind = row.decode().split("\t")
        refs[name] = oid
        if kind == "tag":
            oid, kind = peeled, peeled_kind
            if kind == "tag":
                oid = run_git(project, "rev-parse", oid + "^{}").decode().strip()
                kind = run_git(project, "cat-file", "-t", oid).decode().strip()
        if kind == "commit":
            commits.add(oid)
        elif kind == "tree":
            trees.add(oid)
        elif kind != "blob":
            raise KnowledgeError(f"父仓库保留引用的对象类型无法核验: {name}")
    head = run_git(project, "rev-parse", "--verify", "--quiet", "HEAD",
                   allowed=(0, 1) if allow_unborn else (0,)).decode().strip()
    if head:
        refs["HEAD"] = head
        commits.add(head)
    if len(commits) + len(trees) > HISTORY_ROOT_LIMIT:
        raise KnowledgeError("父仓库的 Gitlink 历史核验超出引用数量上限")
    return refs, commits, trees


def _bounded_git(project, *args, deadline):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
    })
    command = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(project), *args]
    data = bytearray()
    try:
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=env) as child:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(child.stdout, selectors.EVENT_READ)
                    while True:
                        if not selector.select(max(0, deadline - time.monotonic())):
                            raise KnowledgeError("父仓库的 Gitlink 历史核验超时")
                        chunk = os.read(child.stdout.fileno(), min(65536, HISTORY_BYTE_LIMIT + 1 - len(data)))
                        if not chunk:
                            break
                        data.extend(chunk)
                        if len(data) > HISTORY_BYTE_LIMIT:
                            raise KnowledgeError("父仓库的 Gitlink 历史核验超出数据上限")
                if child.wait(timeout=max(0, deadline - time.monotonic())):
                    raise KnowledgeError(f"父仓库的 Gitlink 历史无法读取: git {args[0]}")
            finally:
                if child.poll() is None:
                    child.kill()
    except (OSError, subprocess.TimeoutExpired) as error:
        raise KnowledgeError(f"父仓库的 Gitlink 历史无法读取: git {args[0]}") from error
    return bytes(data)


def _tree_gitlinks(project, tree, *, deadline):
    for row in _bounded_git(project, "ls-tree", "-rz", "--full-tree", tree, deadline=deadline).split(b"\0"):
        if not row:
            continue
        fields, path = row.split(b"\t", 1)
        mode, _, oid = fields.split()
        if mode == b"160000":
            yield os.fsdecode(path), oid.decode()


def _historical_gitlinks(project, commits, trees, *, deadline):
    history = {}
    count = 0

    def add(path, oid):
        nonlocal count
        pins = history.setdefault(path, set())
        if oid not in pins:
            pins.add(oid)
            count += 1
            if count > HISTORY_PIN_LIMIT:
                raise KnowledgeError("父仓库的 Gitlink 历史核验超出路径和提交组合数量上限")

    if commits:
        revisions = sorted(commits)
        total = _bounded_git(project, "rev-list", "--count", f"--max-count={HISTORY_COMMIT_LIMIT + 1}",
                             *revisions, "--", deadline=deadline)
        if int(total) > HISTORY_COMMIT_LIMIT:
            raise KnowledgeError("父仓库的 Gitlink 历史核验超出父提交数量上限")
        # 根提交与每个提交相对第一父的变化，覆盖所有可达树中的 Gitlink。
        raw = _bounded_git(project, "log", "--format=", "--raw", "--no-abbrev", "--no-renames",
                           "--no-ext-diff", "--no-textconv", "--no-notes", "--no-decorate", "--no-show-signature",
                           "--diff-merges=first-parent", "--root", "--full-history", "-z",
                           *revisions, "--", deadline=deadline)
        records = raw.split(b"\0")
        if records[-1] or len(records) % 2 != 1:
            raise KnowledgeError("父仓库 Gitlink 历史的原始差异记录不完整")
        for fields, path in zip(records[:-1:2], records[1::2]):
            old_mode, new_mode, old_oid, new_oid, _ = fields.split()
            if old_mode == b":160000":
                add(os.fsdecode(path), old_oid.decode())
            if new_mode == b"160000":
                add(os.fsdecode(path), new_oid.decode())
    for tree in sorted(trees):
        for path, oid in _tree_gitlinks(project, tree, deadline=deadline):
            add(path, oid)
    return history


def _parent_gitlinks(project, *, allow_unborn=False, retained=None):
    from finalize import run_git

    refs, commits, trees = retained or _retained_refs(project, allow_unborn=allow_unborn)
    deadline = time.monotonic() + 120
    if _bounded_git(project, "rev-parse", "--is-shallow-repository", deadline=deadline).strip() == b"true":
        raise KnowledgeError("父仓库是浅克隆，无法核验保留历史的子模块")
    history = _historical_gitlinks(project, commits, trees, deadline=deadline)
    links = {path: {"head": None, "index": None, "retained": pins} for path, pins in history.items()}
    if "HEAD" in refs:
        for path, oid in _tree_gitlinks(project, refs["HEAD"], deadline=deadline):
            links.setdefault(path, {"head": None, "index": None, "retained": set()})["head"] = oid
    index = run_git(project, "ls-files", "--stage", "-z")
    for row in index.split(b"\0"):
        if not row:
            continue
        fields, path = row.split(b"\t", 1)
        mode, oid, stage = fields.split()
        path = os.fsdecode(path)
        if path in links or mode == b"160000":
            if stage != b"0":
                raise KnowledgeError(f"父仓库子模块索引存在未解决的冲突: {path}")
            if mode == b"160000":
                links.setdefault(path, {"head": None, "index": None, "retained": set()})["index"] = oid.decode()
    return links


def submodule_paths(project, *, allow_unborn=False, expected_refs=None):
    retained = _retained_refs(project) if expected_refs is not None else None
    if retained is not None and retained[0] != expected_refs:
        raise KnowledgeError("父仓库保留引用在准备子模块清单时变化")
    return sorted(_parent_gitlinks(project, allow_unborn=allow_unborn, retained=retained))


def _backup_child(project, relative, pins, assembly, verification):
    from finalize import create_backup, inventory, run_git

    parts = safe_parts(relative)
    if ".git" in parts:
        raise KnowledgeError("子模块路径进入了 Git 元数据")
    child = project.joinpath(*parts)
    try:
        with directory(project, parts):
            child_root = run_git(child, "rev-parse", "--show-toplevel").rstrip(b"\n")
    except (OSError, KnowledgeError):
        raise KnowledgeError("子模块未初始化或工作目录无法读取") from None
    if Path(os.fsdecode(child_root)).resolve() != child:
        raise KnowledgeError("子模块未初始化，当前只有父仓库引用")
    parent_dir = run_git(project, "rev-parse", "--path-format=absolute", "--git-common-dir")
    registered_root = Path(os.fsdecode(parent_dir.rstrip(b"\n"))).resolve() / "modules"
    for option in ("--git-dir", "--git-common-dir"):
        raw_dir = run_git(child, "rev-parse", "--path-format=absolute", option)
        git_dir = Path(os.fsdecode(raw_dir.rstrip(b"\n"))).resolve()
        if git_dir != child / ".git" and registered_root not in git_dir.parents:
            raise KnowledgeError("子模块的 Git 元数据不属于当前工程")
    if run_git(child, "rev-parse", "--is-shallow-repository").strip() == b"true":
        raise KnowledgeError("子模块是浅克隆，无法核验完整 Git 历史")
    promisor = run_git(child, "config", "--get-regexp",
                       r"^(extensions\.partialclone|remote\..*\.promisor)$", allowed=(0, 1))
    if any(line.split()[-1].lower() not in (b"false", b"no", b"off", b"0")
           for line in promisor.splitlines() if line.split()):
        raise KnowledgeError("子模块可能需要按需下载对象，不能验证离线备份")
    if run_git(child, "ls-files", "--unmerged", "-z"):
        raise KnowledgeError("子模块索引存在未解决的冲突")

    report = inventory(child, (), include_submodules=True)
    if report["blocking_items"]:
        raise KnowledgeError("子模块缺少备份覆盖: " + ", ".join(report["blocking_items"]))

    result = create_backup(child, assembly, report)
    saved = Path(result.pop("path"))
    if report["submodules"] and not (saved / "submodules").is_dir():
        raise KnowledgeError("嵌套子模块未生成可回读的备份")
    if not result["git_verified"]:
        raise KnowledgeError("子模块缺少已核验的 Git bundle")
    with tempfile.TemporaryDirectory(prefix="git-", dir=verification) as temporary:
        clean = Path(temporary)
        restored = clean / "repository"
        run_git(clean, "clone", "--no-local", "--no-checkout", "--template=", saved / "source.bundle", restored)
        head_and_index = {key: pins[key] for key in ("head", "index")}
        for pin in sorted(pins["retained"] | {oid for oid in head_and_index.values() if oid}):
            try:
                run_git(restored, "cat-file", "-e", pin + "^{commit}")
            except KnowledgeError:
                raise KnowledgeError(f"隔离恢复中缺失父仓库引用的提交 {pin}") from None
    return {
        **result, "path": relative, "backup_path": saved.relative_to(assembly).as_posix(),
        "parent_gitlinks": head_and_index, "retained_gitlink_commits": sorted(pins["retained"]),
        "source_version": report["source_version"],
    }


def backup_submodules(project: Path, relative_paths: list[str], destination: Path, *, expected_refs=None) -> list[dict]:
    """发布相对 destination 定位的子模块备份，返回验收记录。"""
    project = canonical_root(project)
    destination = canonical_root(destination.parent) / destination.name
    if destination == project or project in destination.parents or destination.exists() or destination.is_symlink():
        raise KnowledgeError("子模块备份需使用工程外尚不存在的目标目录")
    retained = _retained_refs(project)
    if expected_refs is not None and retained[0] != expected_refs:
        raise KnowledgeError("父仓库保留引用与备份清单不一致")
    links = _parent_gitlinks(project, retained=retained)
    if set(relative_paths) != set(links):
        raise KnowledgeError("子模块清单与父仓库保留历史或索引不一致，请重新评估退役范围")
    if not links:
        return []

    with tempfile.TemporaryDirectory(prefix=".icontext-submodules-", dir=destination.parent) as temporary:
        temporary = Path(temporary)
        assembly = temporary / "submodules"
        assembly.mkdir(mode=0o700)
        records = []
        for path in sorted(links):
            try:
                records.append(_backup_child(project, path, links[path], assembly, temporary))
            except (OSError, KnowledgeError, subprocess.TimeoutExpired) as error:
                raise KnowledgeError(f"子模块 {path}: {error}") from error
        if _retained_refs(project)[0] != retained[0] or _parent_gitlinks(project, retained=retained) != links:
            raise KnowledgeError("父仓库的子模块引用在备份期间变化")
        for record in records:
            if source_version(project / record["path"]) != record["source_version"]:
                raise KnowledgeError(f"子模块在备份期间发生变化: {record['path']}")
        if destination.exists() or destination.is_symlink():
            raise KnowledgeError("子模块备份目标已出现，请重新选择目录")
        assembly.rename(destination)
    return records
