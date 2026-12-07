#!/usr/bin/env python3
"""安装和卸载 iContext 的宿主 SessionEnd Hook 与 macOS launchd 调度器。"""

import argparse
import copy
import fcntl
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from archive_queue import config as queue_config, update_config as queue_update_config
from knowledge_writer import KnowledgeError

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_SCRIPT = (REPO_ROOT / "hooks" / "on_session_event.py").resolve()
WORKER_SCRIPT = (REPO_ROOT / "tools" / "archive_cli.py").resolve()
LAUNCHD_LABEL = "com.icontext.archive-worker"
DEFAULT_SCHEDULER_INTERVAL = 60
MIN_SCHEDULER_INTERVAL = 10
ALL_AGENTS = ("codex-cli", "claude-cli", "antigravity-cli")
HOOK_AGENTS = ("codex-cli", "claude-cli")
CLI_BINARIES = {
    "codex-cli": "codex",
    "claude-cli": "claude",
    "antigravity-cli": "agy",
}


class InstallError(RuntimeError):
    """安装或卸载过程中的可预期错误。"""


def resolve_state_root(path=None):
    """解析运行状态根目录，优先 --state-dir，其次 ICONTEXT_STATE_DIR、XDG_STATE_HOME/icontext。"""
    candidate = path if path else os.environ.get("ICONTEXT_STATE_DIR")
    if not candidate:
        xdg = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
        candidate = str(Path(xdg) / "icontext")
    return Path(candidate).expanduser().resolve()


def resolved_python(python_path=None):
    """返回绝对定位的 Python 可执行文件路径。"""
    return str(Path(python_path or sys.executable).expanduser().resolve())


def host_config_path(agent):
    """返回宿主 Hook 配置文件路径，不支持自动 Hook 的宿主返回 None。"""
    if agent == "codex-cli":
        home = os.environ.get("CODEX_HOME") or "~/.codex"
        return Path(home).expanduser().resolve() / "hooks.json"
    if agent == "claude-cli":
        home = os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
        return Path(home).expanduser().resolve() / "settings.json"
    return None


def default_launch_agents_dir():
    """返回用户 LaunchAgents 目录。"""
    override = os.environ.get("ICONTEXT_LAUNCH_AGENTS_DIR")
    base = override if override else "~/Library/LaunchAgents"
    return Path(base).expanduser().resolve()


def build_launchd_path(python_bin=None):
    """采集安装时 PATH，确保 launchd 能定位 Homebrew/用户级 CLI。"""
    entries = []
    seen = set()

    def add(raw_dir):
        if not raw_dir:
            return
        expanded = str(Path(raw_dir).expanduser())
        if expanded not in seen:
            seen.add(expanded)
            entries.append(expanded)

    for part in os.environ.get("PATH", "").split(os.pathsep):
        add(part)

    if python_bin:
        add(str(Path(python_bin).parent))

    for binary in ("codex", "claude"):
        located = shutil.which(binary)
        if located:
            exe_path = Path(located)
            add(str(exe_path.parent))
            try:
                add(str(exe_path.resolve().parent))
            except OSError:
                pass

    for fallback in (
        "~/.local/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ):
        add(fallback)

    return os.pathsep.join(entries)


def inspect_cli(agent, *, dry_run=False):
    """检查宿主 CLI 可执行文件；dry-run 仅定位，不执行外部二进制。"""
    binary = CLI_BINARIES[agent]
    located = shutil.which(binary)
    if not located:
        return {"installed": False, "binary": binary}
    exe_path = Path(located)
    info = {
        "installed": True,
        "binary": binary,
        "executable": str(exe_path),
    }
    try:
        info["resolved"] = str(exe_path.resolve(strict=True))
    except OSError:
        pass
    if dry_run:
        info["version_probed"] = False
        return info
    try:
        proc = subprocess.run(
            [located, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
        info["version_probed"] = True
        if proc.returncode == 0:
            info["version"] = proc.stdout.decode("utf-8", errors="replace").strip()
        else:
            info["version_error"] = f"exit_{proc.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        info["version_probed"] = True
        info["version_error"] = str(exc)
    return info


def hook_command(python_bin, state_dir, agent):
    """构造带绝对路径的 Hook 启动命令。"""
    return (
        f"{shlex.quote(str(python_bin))} -B {shlex.quote(str(HOOK_SCRIPT))} "
        f"--agent {shlex.quote(agent)} --state-dir {shlex.quote(str(state_dir))}"
    )


def hook_entry(python_bin, state_dir, agent):
    """构造符合宿主文档的 SessionEnd command hook 对象。"""
    timeout = 3 if agent == "codex-cli" else 5
    return {
        "type": "command",
        "command": hook_command(python_bin, state_dir, agent),
        "timeout": timeout,
    }


def is_icontext_hook(item, agent):
    """严格按当前仓库 HOOK_SCRIPT 绝对路径与参数形状识别 iContext 入口。"""
    if not isinstance(item, dict) or item.get("type") != "command":
        return False
    command = item.get("command")
    if not isinstance(command, str) or not command.strip():
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if len(tokens) != 7:
        return False
    if not Path(tokens[0]).is_absolute() or tokens[1] != "-B":
        return False
    try:
        script_path = Path(tokens[2]).resolve()
    except OSError:
        return False
    if script_path != HOOK_SCRIPT:
        return False
    return (
        tokens[3] == "--agent"
        and tokens[4] == agent
        and tokens[5] == "--state-dir"
        and Path(tokens[6]).is_absolute()
    )


def _parse_json_object(raw_bytes, target_label):
    if raw_bytes is None or not raw_bytes.strip():
        return {}
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallError(f"{target_label} 不是有效 JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise InstallError(f"{target_label} 顶层必须是 JSON 对象")
    return parsed


def merge_hook(raw_bytes, agent, entry, target_label, event):
    """将指定事件幂等合并进既有配置。"""
    original = _parse_json_object(raw_bytes, target_label)
    data = copy.deepcopy(original)

    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
        data["hooks"] = hooks
    elif not isinstance(hooks, dict):
        raise InstallError(f"{target_label} 的 hooks 字段必须是对象")

    event_groups = hooks.get(event)
    if event_groups is None:
        event_groups = []
    elif not isinstance(event_groups, list):
        raise InstallError(f"{target_label} 的 hooks.{event} 字段必须是数组")

    placed = False
    new_groups = []
    for group in event_groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            new_groups.append(group)
            continue
        new_hooks = []
        had_ours = False
        for item in group["hooks"]:
            if is_icontext_hook(item, agent):
                had_ours = True
                if not placed:
                    new_hooks.append(copy.deepcopy(entry))
                    placed = True
            else:
                new_hooks.append(item)
        if had_ours and not new_hooks:
            continue
        updated_group = dict(group)
        updated_group["hooks"] = new_hooks
        new_groups.append(updated_group)

    if not placed:
        if agent == "codex-cli":
            new_groups.append({"matcher": "", "hooks": [copy.deepcopy(entry)]})
        else:
            new_groups.append({"hooks": [copy.deepcopy(entry)]})

    hooks[event] = new_groups
    if raw_bytes is not None and data == original:
        return None
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def unmerge_hook(raw_bytes, agent, target_label, event):
    """仅移除指定事件中属于 iContext 的入口。"""
    if raw_bytes is None or not raw_bytes.strip():
        return None
    original = _parse_json_object(raw_bytes, target_label)
    data = copy.deepcopy(original)

    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return None
    event_groups = hooks.get(event)
    if not isinstance(event_groups, list):
        return None

    removed_any = False
    new_groups = []
    for group in event_groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            new_groups.append(group)
            continue
        new_hooks = []
        group_removed = False
        for item in group["hooks"]:
            if is_icontext_hook(item, agent):
                removed_any = True
                group_removed = True
            else:
                new_hooks.append(item)
        if group_removed and not new_hooks:
            continue
        updated_group = dict(group)
        updated_group["hooks"] = new_hooks
        new_groups.append(updated_group)

    if not removed_any:
        return None

    if new_groups:
        hooks[event] = new_groups
    else:
        hooks.pop(event, None)
        if not hooks and agent == "claude-cli":
            data.pop("hooks", None)

    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def update_hooks(raw_bytes, agent, target_label, events, entry=None):
    updated = raw_bytes
    for event in events:
        if entry is None:
            change = unmerge_hook(updated, agent, target_label, event)
        else:
            change = merge_hook(updated, agent, entry, target_label, event)
        if change is not None:
            updated = change
    return updated if updated != raw_bytes else None


def has_icontext_hook_in_bytes(raw_bytes, agent):
    """检查是否仍有 iContext 注册的会话生命周期入口。"""
    if raw_bytes is None or not raw_bytes.strip():
        return False
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for event in ("SessionEnd", "PreCompact"):
        groups = hooks.get(event, ())
        if not isinstance(groups, list):
            continue
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                if any(is_icontext_hook(item, agent) for item in group["hooks"]):
                    return True
    return False


def _read_regular_nofollow(path):
    if path.is_symlink():
        raise InstallError(f"拒绝操作符号链接目标文件: {path}")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        raise InstallError(f"无法安全读取 {path}: {exc}") from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        return stream.read(), info.st_mode & 0o777


def locked_atomic_update(target_path, transform, *, create_parents, default_mode, dry_run):
    """带 POSIX 文件锁的原子读写更新；dry_run 下零文件系统副作用。"""
    if target_path.is_symlink():
        raise InstallError(f"拒绝修改符号链接目标文件: {target_path}")

    if dry_run:
        current_bytes, _ = _read_regular_nofollow(target_path)
        new_bytes = transform(current_bytes)
        changed = new_bytes is not None and new_bytes != current_bytes
        return {
            "changed": changed,
            "existed": current_bytes is not None,
            "would_create": changed and current_bytes is None,
            "new_bytes": new_bytes if changed else current_bytes,
        }

    if not create_parents and not target_path.exists():
        return {"changed": False, "existed": False, "would_create": False, "new_bytes": None}

    target_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target_path.parent / f".{target_path.name}.icontext.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        current_bytes, existing_mode = _read_regular_nofollow(target_path)
        new_bytes = transform(current_bytes)
        if new_bytes is None or new_bytes == current_bytes:
            return {
                "changed": False,
                "existed": current_bytes is not None,
                "would_create": False,
                "new_bytes": current_bytes,
            }

        mode = existing_mode if existing_mode is not None else default_mode
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target_path.parent,
                prefix=f".{target_path.name}.tmp.",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                os.fchmod(tmp.fileno(), mode)
                tmp.write(new_bytes)
                tmp.flush()
                os.fsync(tmp.fileno())
            current_after, _ = _read_regular_nofollow(target_path)
            if current_after != current_bytes:
                raise InstallError(f"目标文件在原子替换前被外部修改: {target_path}")
            os.replace(tmp_path, target_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except FileNotFoundError:
                    pass
        return {
            "changed": True,
            "existed": current_bytes is not None,
            "would_create": current_bytes is None,
            "new_bytes": new_bytes,
        }
    finally:
        os.close(lock_fd)


def locked_atomic_remove(target_path, *, dry_run, verify=None):
    """带 POSIX 文件锁移除文件；dry_run 下零副作用。"""
    if target_path.is_symlink():
        raise InstallError(f"拒绝删除符号链接目标文件: {target_path}")
    if not target_path.exists():
        return {"changed": False, "existed": False}
    if dry_run:
        if verify is not None:
            current_bytes, _ = _read_regular_nofollow(target_path)
            verify(current_bytes)
        return {"changed": True, "existed": True}

    lock_path = target_path.parent / f".{target_path.name}.icontext.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        current_bytes, _ = _read_regular_nofollow(target_path)
        if current_bytes is None:
            return {"changed": False, "existed": False}
        if verify is not None:
            verify(current_bytes)
        target_path.unlink()
        return {"changed": True, "existed": True}
    finally:
        os.close(lock_fd)


def ensure_state_config(state_dir, *, dry_run):
    """仅在状态配置不存在时初始化空的 config.json（复用 .config.lock，不授权工程）。"""
    config_path = state_dir / "config.json"
    if dry_run:
        current_bytes, _ = _read_regular_nofollow(config_path)
        if current_bytes is not None and current_bytes.strip():
            parsed = _parse_json_object(current_bytes, str(config_path))
            if parsed.get("schema_version") != 1 or not isinstance(parsed.get("projects"), dict):
                raise InstallError(f"{config_path} 格式无效")
            return {"path": str(config_path), "initialized": False, "existed": True}
        return {"path": str(config_path), "initialized": True, "existed": False}

    if config_path.is_symlink():
        raise InstallError(f"拒绝操作符号链接配置文件: {config_path}")
    existed = config_path.exists()
    try:
        if existed:
            queue_config(state_dir)
            initialized = False
        else:
            queue_update_config(state_dir, lambda _settings: None)
            initialized = True
    except (KnowledgeError, OSError, ValueError) as exc:
        raise InstallError(f"初始化状态配置失败: {exc}") from exc
    return {"path": str(config_path), "initialized": initialized, "existed": existed}


def _is_owned_launchd_plist(raw_bytes):
    """确认既有 plist 的 Label 与 ProgramArguments 属于本仓库 iContext Worker。"""
    try:
        parsed = plistlib.loads(raw_bytes)
    except Exception:
        return False
    if not isinstance(parsed, dict) or parsed.get("Label") != LAUNCHD_LABEL:
        return False
    args = parsed.get("ProgramArguments")
    if not isinstance(args, list) or len(args) < 6:
        return False
    if not isinstance(args[0], str) or not Path(args[0]).is_absolute():
        return False
    if args[1] != "-B" or not isinstance(args[2], str):
        return False
    try:
        script = Path(args[2]).resolve()
    except OSError:
        return False
    return script == WORKER_SCRIPT and args[-1] == "drain"


def _assert_owned_plist(plist_path, raw_bytes):
    if raw_bytes is not None and not _is_owned_launchd_plist(raw_bytes):
        raise InstallError(f"拒绝覆盖或卸载非 iContext Worker 管理的 plist: {plist_path}")


def build_launchd_plist(python_bin, state_dir, *, interval=DEFAULT_SCHEDULER_INTERVAL, env_path=None):
    """生成 macOS launchd LaunchAgent XML plist 字节串。"""
    if interval < MIN_SCHEDULER_INTERVAL:
        raise InstallError(f"调度周期不得小于 {MIN_SCHEDULER_INTERVAL} 秒")
    state_dir = Path(state_dir).resolve()
    log_path = str(state_dir / "logs" / "worker.launchd.log")
    queue_db = str(state_dir / "archive_queue.sqlite")

    env_vars = {
        "PATH": env_path or build_launchd_path(python_bin),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for env_key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        raw_val = os.environ.get(env_key)
        if raw_val:
            env_vars[env_key] = str(Path(raw_val).expanduser().resolve())

    plist_obj = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [
            str(python_bin),
            "-B",
            str(WORKER_SCRIPT),
            "--state-dir",
            str(state_dir),
            "drain",
        ],
        "EnvironmentVariables": env_vars,
        "WorkingDirectory": str(state_dir),
        "RunAtLoad": True,
        "KeepAlive": False,
        "StartInterval": int(interval),
        "WatchPaths": [queue_db],
        "ThrottleInterval": 5,
        "ProcessType": "Background",
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }
    return plistlib.dumps(plist_obj, fmt=plistlib.FMT_XML, sort_keys=True)


def _run_launchctl(*args):
    return subprocess.run(
        ["launchctl", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=15,
        check=False,
    )


def install_scheduler(
    python_bin,
    state_dir,
    *,
    launch_agents_dir,
    interval,
    dry_run,
    skip_launchctl,
):
    """安装或更新 macOS launchd 调度器；非 macOS 返回手动 drain 指引。"""
    manual_drain = (
        f"{shlex.quote(str(python_bin))} -B {shlex.quote(str(WORKER_SCRIPT))} "
        f"--state-dir {shlex.quote(str(state_dir))} drain"
    )
    if sys.platform != "darwin":
        return {
            "supported": False,
            "platform": sys.platform,
            "status": "unsupported_platform",
            "manual_drain_command": manual_drain,
            "message": "自动调度目前仅实现 macOS launchd；当前平台请手动或通过系统调度定期执行 drain 命令。",
        }

    plist_bytes = build_launchd_plist(python_bin, state_dir, interval=interval)
    plist_path = Path(launch_agents_dir) / f"{LAUNCHD_LABEL}.plist"
    logs_dir = Path(state_dir) / "logs"

    if not dry_run:
        logs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def update_owned_plist(current):
        _assert_owned_plist(plist_path, current)
        return None if current == plist_bytes else plist_bytes

    write_res = locked_atomic_update(
        plist_path,
        update_owned_plist,
        create_parents=True,
        default_mode=0o644,
        dry_run=dry_run,
    )

    loaded = False
    launchctl_action = "skipped"
    if not dry_run and not skip_launchctl:
        domain = f"gui/{os.getuid()}"
        service = f"{domain}/{LAUNCHD_LABEL}"
        probe = _run_launchctl("print", service)
        already_loaded = probe.returncode == 0
        if write_res["changed"] or not already_loaded:
            if already_loaded:
                _run_launchctl("bootout", service)
            boot = _run_launchctl("bootstrap", domain, str(plist_path))
            if boot.returncode != 0:
                stderr = boot.stderr.decode("utf-8", errors="replace").strip()
                raise InstallError(
                    f"launchctl bootstrap 失败 ({boot.returncode}): {stderr or 'unknown error'}"
                )
            _run_launchctl("enable", service)
            launchctl_action = "bootstrapped"
        else:
            launchctl_action = "unchanged"
        loaded = True
    elif dry_run:
        launchctl_action = "dry_run"

    return {
        "supported": True,
        "platform": sys.platform,
        "label": LAUNCHD_LABEL,
        "plist_path": str(plist_path),
        "changed": write_res["changed"],
        "loaded": loaded,
        "launchctl_action": launchctl_action,
        "interval_seconds": interval,
        "manual_drain_command": manual_drain,
        "plist_preview": plist_bytes.decode("utf-8") if dry_run else None,
    }


def uninstall_scheduler(*, launch_agents_dir, dry_run, skip_launchctl):
    """卸载 macOS launchd 调度器。"""
    if sys.platform != "darwin":
        return {
            "supported": False,
            "platform": sys.platform,
            "status": "unsupported_platform",
            "removed": False,
        }

    plist_path = Path(launch_agents_dir) / f"{LAUNCHD_LABEL}.plist"
    existing_raw, _ = _read_regular_nofollow(plist_path)
    _assert_owned_plist(plist_path, existing_raw)

    launchctl_action = "skipped"
    if existing_raw is not None and not dry_run and not skip_launchctl:
        service = f"gui/{os.getuid()}/{LAUNCHD_LABEL}"
        bootout = _run_launchctl("bootout", service)
        launchctl_action = "booted_out" if bootout.returncode == 0 else "not_loaded"
    elif dry_run:
        launchctl_action = "dry_run"

    remove_res = locked_atomic_remove(
        plist_path,
        dry_run=dry_run,
        verify=lambda raw: _assert_owned_plist(plist_path, raw),
    )
    return {
        "supported": True,
        "platform": sys.platform,
        "label": LAUNCHD_LABEL,
        "plist_path": str(plist_path),
        "removed": remove_res["changed"],
        "existed": remove_res["existed"],
        "launchctl_action": launchctl_action,
    }


def _expand_agents(values):
    ordered = []
    for value in values:
        items = ALL_AGENTS if value == "all" else (value,)
        for item in items:
            if item not in ordered:
                ordered.append(item)
    return ordered


def _any_hook_remaining(excluding=()):
    for agent in HOOK_AGENTS:
        if agent in excluding:
            continue
        path = host_config_path(agent)
        if path and path.is_file():
            raw, _ = _read_regular_nofollow(path)
            if has_icontext_hook_in_bytes(raw, agent):
                return True
    return False


def _preflight_verify(python_bin):
    if sys.version_info < (3, 9):
        raise InstallError("iContext 安装需要 Python 3.9+")
    if not HOOK_SCRIPT.is_file():
        raise InstallError(f"找不到 Hook 入口脚本: {HOOK_SCRIPT}")
    if not WORKER_SCRIPT.is_file():
        raise InstallError(f"找不到 Worker CLI 脚本: {WORKER_SCRIPT}")
    if not Path(python_bin).is_file():
        raise InstallError(f"指定的 Python 可执行文件不存在: {python_bin}")


def execute_action(args):
    """执行安装或卸载动作并返回结构化结果及退出码。"""
    python_bin = resolved_python(args.python)
    _preflight_verify(python_bin)
    state_dir = resolve_state_root(args.state_dir)
    launch_agents_dir = (
        Path(args.launch_agents_dir).expanduser().resolve()
        if args.launch_agents_dir
        else default_launch_agents_dir()
    )

    install_targets = _expand_agents(args.hooks or [])
    uninstall_targets = _expand_agents(args.uninstall_hooks or [])

    if not install_targets and not uninstall_targets and not args.scheduler and not args.uninstall_scheduler:
        if args.dry_run:
            install_targets = list(ALL_AGENTS)
        else:
            raise InstallError("请指定 --hooks、--uninstall-hooks、--scheduler 或 --uninstall-scheduler")

    report = {
        "dry_run": bool(args.dry_run),
        "repo_root": str(REPO_ROOT),
        "python": python_bin,
        "state_dir": str(state_dir),
        "hooks": {},
        "scheduler": None,
        "state_config": None,
        "notes": [],
    }
    exit_code = 0

    if install_targets:
        events = ("SessionEnd", "PreCompact") if args.with_compaction else ("SessionEnd",)
        installed_supported = 0
        for agent in install_targets:
            cli_info = inspect_cli(agent, dry_run=args.dry_run)
            if agent == "antigravity-cli":
                report["hooks"][agent] = {
                    "status": "unsupported_no_session_end",
                    "registered": False,
                    "cli": cli_info,
                    "reason": "Antigravity CLI 官方 Hook 没有 SessionEnd 事件；按安全契约不注册 Stop。",
                    "fallback": "请使用手动 Skill (`icontext handoff` / `icontext archive`)。",
                }
                continue

            target_path = host_config_path(agent)
            entry = hook_entry(python_bin, state_dir, agent)
            res = locked_atomic_update(
                target_path,
                lambda raw, a=agent, e=entry, p=target_path: update_hooks(raw, a, str(p), events, e),
                create_parents=True,
                default_mode=0o600,
                dry_run=args.dry_run,
            )
            installed_supported += 1
            host_report = {
                "status": "would_update" if (args.dry_run and res["changed"]) else (
                    "would_keep" if args.dry_run else ("updated" if res["changed"] else "unchanged")
                ),
                "registered": True,
                "config_path": str(target_path),
                "changed": res["changed"],
                "command": entry["command"],
                "events": list(events),
                "cli": cli_info,
            }
            if not cli_info["installed"]:
                host_report["warning"] = f"当前 PATH 中未找到 {cli_info['binary']} 可执行文件"
            report["hooks"][agent] = host_report

        if installed_supported == 0:
            # 显式只安装 antigravity-cli 时明确拒绝（非零退出），不注册 Stop。
            report["notes"].append("未注册任何 Hook：所选宿主没有官方 SessionEnd 支持。")
            exit_code = 1
        else:
            report["state_config"] = ensure_state_config(state_dir, dry_run=args.dry_run)
            report["notes"].append("安装仅注册 Hook 与状态框架，未自动授权任何工程；请按需执行 configure 与 probe-runner。")
            if "codex-cli" in report["hooks"]:
                report["notes"].append("若启用 Codex CLI，请在 Codex 中通过 /hooks 核查并信任新增命令。")

            if not args.no_scheduler:
                report["scheduler"] = install_scheduler(
                    python_bin,
                    state_dir,
                    launch_agents_dir=launch_agents_dir,
                    interval=args.scheduler_interval,
                    dry_run=args.dry_run,
                    skip_launchctl=args.skip_launchctl,
                )
    elif args.scheduler:
        if sys.platform != "darwin":
            report["scheduler"] = install_scheduler(
                python_bin,
                state_dir,
                launch_agents_dir=launch_agents_dir,
                interval=args.scheduler_interval,
                dry_run=args.dry_run,
                skip_launchctl=args.skip_launchctl,
            )
            exit_code = 1
        else:
            report["state_config"] = ensure_state_config(state_dir, dry_run=args.dry_run)
            report["scheduler"] = install_scheduler(
                python_bin,
                state_dir,
                launch_agents_dir=launch_agents_dir,
                interval=args.scheduler_interval,
                dry_run=args.dry_run,
                skip_launchctl=args.skip_launchctl,
            )

    if uninstall_targets:
        for agent in uninstall_targets:
            if agent == "antigravity-cli":
                report["hooks"][agent] = {
                    "status": "not_applicable",
                    "removed": False,
                    "reason": "Antigravity CLI 未注册过自动 Hook。",
                }
                continue
            target_path = host_config_path(agent)
            res = locked_atomic_update(
                target_path,
                lambda raw, a=agent, p=target_path: update_hooks(raw, a, str(p), ("SessionEnd", "PreCompact")),
                create_parents=False,
                default_mode=0o600,
                dry_run=args.dry_run,
            )
            report["hooks"][agent] = {
                "status": "would_remove" if (args.dry_run and res["changed"]) else (
                    "would_keep" if args.dry_run else ("removed" if res["changed"] else "not_installed")
                ),
                "config_path": str(target_path),
                "removed": res["changed"],
            }

        if not args.no_scheduler:
            should_remove_scheduler = bool(args.uninstall_scheduler) or (
                set(uninstall_targets) >= set(HOOK_AGENTS)
            )
            if not should_remove_scheduler:
                should_remove_scheduler = not _any_hook_remaining(
                    excluding=uninstall_targets if args.dry_run else ()
                )
            if should_remove_scheduler:
                report["scheduler"] = uninstall_scheduler(
                    launch_agents_dir=launch_agents_dir,
                    dry_run=args.dry_run,
                    skip_launchctl=args.skip_launchctl,
                )
    elif args.uninstall_scheduler:
        report["scheduler"] = uninstall_scheduler(
            launch_agents_dir=launch_agents_dir,
            dry_run=args.dry_run,
            skip_launchctl=args.skip_launchctl,
        )

    return report, exit_code


def build_parser():
    parser = argparse.ArgumentParser(
        prog="install.sh",
        description="安装或卸载 iContext 的 Codex CLI / Claude Code SessionEnd Hook 与 macOS launchd 调度器。",
    )
    hook_group = parser.add_mutually_exclusive_group()
    hook_group.add_argument(
        "--hooks",
        action="append",
        choices=(*ALL_AGENTS, "all"),
        help="安装指定宿主的 SessionEnd Hook（antigravity-cli 官方无 SessionEnd，将明确拒绝或降级）",
    )
    hook_group.add_argument(
        "--uninstall-hooks",
        action="append",
        choices=(*ALL_AGENTS, "all"),
        help="仅移除 iContext 注册的 Hook 入口，保留宿主原有配置",
    )
    parser.add_argument("--with-compaction", action="store_true",
                        help="安装时额外注册 PreCompact，需在工程中单独启用")

    sched_group = parser.add_mutually_exclusive_group()
    sched_group.add_argument(
        "--scheduler",
        action="store_true",
        help="独立安装或刷新 macOS launchd 调度器（--hooks 安装有效宿主时默认联动）",
    )
    sched_group.add_argument(
        "--uninstall-scheduler",
        action="store_true",
        help="独立卸载 macOS launchd 调度器",
    )
    sched_group.add_argument(
        "--no-scheduler",
        action="store_true",
        help="执行 --hooks / --uninstall-hooks 时不改动调度器",
    )

    parser.add_argument(
        "--scheduler-interval",
        type=int,
        default=DEFAULT_SCHEDULER_INTERVAL,
        help=f"macOS launchd StartInterval 周期（秒，默认 {DEFAULT_SCHEDULER_INTERVAL}）",
    )
    parser.add_argument(
        "--state-dir",
        help="状态目录（默认优先 ICONTEXT_STATE_DIR，再 XDG_STATE_HOME/icontext，否则 ~/.local/state/icontext）",
    )
    parser.add_argument(
        "--launch-agents-dir",
        help="覆盖 LaunchAgents 目录（默认 ~/Library/LaunchAgents，测试隔离用）",
    )
    parser.add_argument(
        "--skip-launchctl",
        action="store_true",
        help="只生成或移除 plist，不调用 launchctl（测试或离线预生成用）",
    )
    parser.add_argument(
        "--python",
        help="指定写入 Hook 与 plist 的 Python 解释器路径（默认当前解析后的 sys.executable）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="预览将执行的变更，不写入文件、不创建目录也不调用 launchctl",
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.with_compaction and (args.uninstall_hooks or args.scheduler or args.uninstall_scheduler
                                 or not (args.hooks or args.dry_run)):
        parser.error("--with-compaction 仅用于安装 Hook 或预览安装")
    if (
        not args.hooks
        and not args.uninstall_hooks
        and not args.scheduler
        and not args.uninstall_scheduler
        and not args.dry_run
    ):
        parser.print_help()
        return 2
    try:
        report, exit_code = execute_action(args)
    except InstallError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
