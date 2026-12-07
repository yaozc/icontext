import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

import install_hooks


class InstallHooksTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.codex_home = self.root / "codex_home"
        self.claude_dir = self.root / "claude_cfg"
        self.state_dir = self.root / "state"
        self.launch_dir = self.root / "LaunchAgents"

    def base_env(self, **extra):
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "CODEX_HOME": str(self.codex_home),
            "CLAUDE_CONFIG_DIR": str(self.claude_dir),
            "ICONTEXT_STATE_DIR": str(self.state_dir),
            "ICONTEXT_LAUNCH_AGENTS_DIR": str(self.launch_dir),
            "ICONTEXT_PYTHON": sys.executable,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.update(extra)
        return env

    def run_cli(self, *args, env=None, check=True):
        return subprocess.run(
            [sys.executable, "-B", str(REPO / "tools" / "install_hooks.py"), *args],
            env=env or self.base_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=check,
        )

    def test_state_root_precedence(self):
        with mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "ICONTEXT_STATE_DIR": str(self.root / "from_icontext"),
            "XDG_STATE_HOME": str(self.root / "from_xdg"),
        }, clear=True):
            self.assertEqual(
                install_hooks.resolve_state_root(str(self.root / "from_arg")),
                (self.root / "from_arg").resolve(),
            )
            self.assertEqual(
                install_hooks.resolve_state_root(None),
                (self.root / "from_icontext").resolve(),
            )

        with mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.root / "from_xdg"),
        }, clear=True):
            self.assertEqual(
                install_hooks.resolve_state_root(None),
                (self.root / "from_xdg" / "icontext").resolve(),
            )

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True):
            self.assertEqual(
                install_hooks.resolve_state_root(None),
                (self.home / ".local" / "state" / "icontext").resolve(),
            )

    def test_symlinked_install_sh_resolves_real_repo(self):
        link_dir = self.root / "magpie-links"
        link_dir.mkdir()
        link_path = link_dir / "install.sh"
        link_path.symlink_to(REPO / "install.sh")

        proc = subprocess.run(
            ["/bin/sh", str(link_path), "--hooks", "codex-cli", "--dry-run"],
            env=self.base_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        report = json.loads(proc.stdout)
        self.assertEqual(Path(report["repo_root"]).resolve(), REPO.resolve())
        self.assertTrue(report["dry_run"])
        self.assertFalse(self.codex_home.exists())
        self.assertFalse(self.state_dir.exists())
        self.assertFalse(self.launch_dir.exists())

    def test_dry_run_has_zero_side_effects_even_without_hooks_flag(self):
        proc = self.run_cli("--dry-run", "--skip-launchctl")
        report = json.loads(proc.stdout)
        self.assertTrue(report["dry_run"])
        self.assertIn("codex-cli", report["hooks"])
        self.assertIn("claude-cli", report["hooks"])
        self.assertIn("antigravity-cli", report["hooks"])
        self.assertFalse(self.codex_home.exists())
        self.assertFalse(self.claude_dir.exists())
        self.assertFalse(self.state_dir.exists())
        self.assertFalse(self.launch_dir.exists())

    def test_install_merges_existing_json_idempotently_and_uninstalls_cleanly(self):
        self.codex_home.mkdir(parents=True)
        codex_file = self.codex_home / "hooks.json"
        codex_original = {
            "hooks": {
                "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "echo user-stop"}]}],
                "SessionEnd": [{"matcher": "", "hooks": [{"type": "command", "command": "echo user-codex-end"}]}],
            }
        }
        codex_file.write_text(json.dumps(codex_original, indent=2) + "\n")

        self.claude_dir.mkdir(parents=True)
        claude_file = self.claude_dir / "settings.json"
        claude_original = {
            "model": "sonnet",
            "permissions": {"allow": ["Read"]},
            "hooks": {
                "SessionEnd": [{"hooks": [{"type": "command", "command": "echo user-claude-end"}]}]
            },
        }
        claude_file.write_text(json.dumps(claude_original, indent=2) + "\n")

        # 安装 all：Codex/Claude 注册，AGY 降级不注册 Stop
        first = json.loads(self.run_cli("--hooks", "all", "--skip-launchctl").stdout)
        self.assertTrue(first["hooks"]["codex-cli"]["changed"])
        self.assertTrue(first["hooks"]["claude-cli"]["changed"])
        self.assertEqual(first["hooks"]["antigravity-cli"]["status"], "unsupported_no_session_end")
        self.assertFalse(first["hooks"]["antigravity-cli"]["registered"])

        codex_data = json.loads(codex_file.read_text())
        self.assertEqual(codex_data["hooks"]["Stop"], codex_original["hooks"]["Stop"])
        self.assertEqual(len(codex_data["hooks"]["SessionEnd"]), 2)
        self.assertEqual(codex_data["hooks"]["SessionEnd"][1]["hooks"][0]["timeout"], 3)
        self.assertNotIn("Stop", json.dumps(codex_data["hooks"]["SessionEnd"]))

        claude_data = json.loads(claude_file.read_text())
        self.assertEqual(claude_data["model"], "sonnet")
        self.assertEqual(claude_data["permissions"], {"allow": ["Read"]})
        self.assertEqual(len(claude_data["hooks"]["SessionEnd"]), 2)
        self.assertEqual(claude_data["hooks"]["SessionEnd"][1]["hooks"][0]["timeout"], 5)

        # 不得自动授权任何工程
        cfg = json.loads((self.state_dir / "config.json").read_text())
        self.assertEqual(cfg["projects"], {})

        # 重复安装幂等
        second = json.loads(self.run_cli("--hooks", "all", "--skip-launchctl").stdout)
        self.assertFalse(second["hooks"]["codex-cli"]["changed"])
        self.assertFalse(second["hooks"]["claude-cli"]["changed"])
        self.assertEqual(len(json.loads(codex_file.read_text())["hooks"]["SessionEnd"]), 2)
        self.assertEqual(len(json.loads(claude_file.read_text())["hooks"]["SessionEnd"]), 2)

        # 只卸载 codex-cli 时保留 claude-cli 和调度器
        un_codex = json.loads(self.run_cli("--uninstall-hooks", "codex-cli", "--skip-launchctl").stdout)
        self.assertTrue(un_codex["hooks"]["codex-cli"]["removed"])
        self.assertIsNone(un_codex["scheduler"])
        self.assertEqual(json.loads(codex_file.read_text()), codex_original)
        if sys.platform == "darwin":
            self.assertTrue((self.launch_dir / f"{install_hooks.LAUNCHD_LABEL}.plist").is_file())

        # 再次卸载 codex-cli 幂等
        un_codex2 = json.loads(self.run_cli("--uninstall-hooks", "codex-cli", "--skip-launchctl").stdout)
        self.assertFalse(un_codex2["hooks"]["codex-cli"]["removed"])

        # 卸载 claude-cli 后无剩余 Hook，调度器一并卸载，用户原有配置完全保留
        un_claude = json.loads(self.run_cli("--uninstall-hooks", "claude-cli", "--skip-launchctl").stdout)
        self.assertTrue(un_claude["hooks"]["claude-cli"]["removed"])
        self.assertEqual(json.loads(claude_file.read_text()), claude_original)
        if sys.platform == "darwin":
            self.assertTrue(un_claude["scheduler"]["removed"])
            self.assertFalse((self.launch_dir / f"{install_hooks.LAUNCHD_LABEL}.plist").exists())

    def test_uninstall_nonexistent_creates_no_files(self):
        proc = self.run_cli("--uninstall-hooks", "all", "--skip-launchctl")
        report = json.loads(proc.stdout)
        self.assertFalse(report["hooks"]["codex-cli"]["removed"])
        self.assertFalse(report["hooks"]["claude-cli"]["removed"])
        self.assertFalse(self.codex_home.exists())
        self.assertFalse(self.claude_dir.exists())

    def test_antigravity_only_is_explicitly_refused(self):
        proc = self.run_cli("--hooks", "antigravity-cli", "--skip-launchctl", check=False)
        self.assertNotEqual(proc.returncode, 0)
        report = json.loads(proc.stdout)
        self.assertEqual(report["hooks"]["antigravity-cli"]["status"], "unsupported_no_session_end")
        self.assertFalse(self.codex_home.exists())
        self.assertFalse(self.claude_dir.exists())
        self.assertFalse(self.launch_dir.exists())

    def test_symlink_and_invalid_json_refused(self):
        self.codex_home.mkdir(parents=True)
        victim = self.root / "victim.json"
        victim.write_text("{}")
        (self.codex_home / "hooks.json").symlink_to(victim)
        proc = self.run_cli("--hooks", "codex-cli", "--skip-launchctl", check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(victim.read_text(), "{}")

        self.claude_dir.mkdir(parents=True)
        (self.claude_dir / "settings.json").write_text("{bad json")
        proc2 = self.run_cli("--hooks", "claude-cli", "--skip-launchctl", check=False)
        self.assertNotEqual(proc2.returncode, 0)
        self.assertEqual((self.claude_dir / "settings.json").read_text(), "{bad json")

    def test_plist_structure_path_and_plutil_validation(self):
        env_path = os.pathsep.join(["/usr/bin", "/bin"])
        custom_codex = self.root / "custom_codex"
        with mock.patch.dict(os.environ, {
            "PATH": env_path,
            "HOME": str(self.home),
            "CODEX_HOME": str(custom_codex),
        }, clear=True):
            launchd_path = install_hooks.build_launchd_path(sys.executable)
        parts = launchd_path.split(os.pathsep)
        self.assertIn("/opt/homebrew/bin", parts)
        self.assertIn(str((self.home / ".local" / "bin")), parts)
        self.assertFalse(any("~" in item for item in parts))

        with mock.patch.dict(os.environ, {
            "PATH": launchd_path,
            "HOME": str(self.home),
            "CODEX_HOME": str(custom_codex),
        }, clear=True):
            plist_bytes = install_hooks.build_launchd_plist(
                install_hooks.resolved_python(),
                self.state_dir,
                interval=45,
                env_path=launchd_path,
            )

        parsed = plistlib.loads(plist_bytes)
        self.assertEqual(parsed["Label"], install_hooks.LAUNCHD_LABEL)
        self.assertFalse(parsed["KeepAlive"])
        self.assertTrue(parsed["RunAtLoad"])
        self.assertEqual(parsed["StartInterval"], 45)
        self.assertEqual(parsed["WatchPaths"], [str(self.state_dir / "archive_queue.sqlite")])
        self.assertEqual(parsed["ProgramArguments"], [
            install_hooks.resolved_python(),
            "-B",
            str((REPO / "tools" / "archive_cli.py").resolve()),
            "--state-dir",
            str(self.state_dir),
            "drain",
        ])
        self.assertEqual(parsed["EnvironmentVariables"]["CODEX_HOME"], str(custom_codex.resolve()))

        plist_file = self.root / "test.plist"
        plist_file.write_bytes(plist_bytes)
        if shutil.which("plutil"):
            subprocess.run(["plutil", "-lint", str(plist_file)], check=True, stdout=subprocess.PIPE)

    def test_non_macos_scheduler_fallback_docs_manual_drain(self):
        with mock.patch.object(install_hooks.sys, "platform", "linux"):
            with mock.patch.dict(os.environ, self.base_env(), clear=True):
                parser = install_hooks.build_parser()
                args = parser.parse_args(["--hooks", "codex-cli", "--state-dir", str(self.state_dir)])
                report, code = install_hooks.execute_action(args)
                self.assertEqual(code, 0)
                self.assertFalse(report["scheduler"]["supported"])
                self.assertIn("drain", report["scheduler"]["manual_drain_command"])

                sched_only = parser.parse_args(["--scheduler", "--state-dir", str(self.state_dir)])
                sched_report, sched_code = install_hooks.execute_action(sched_only)
                self.assertNotEqual(sched_code, 0)
                self.assertFalse(sched_report["scheduler"]["supported"])

    def test_is_icontext_hook_rejects_foreign_same_basename(self):
        foreign = {
            "type": "command",
            "command": "/usr/bin/python3 -B /tmp/other-repo/hooks/on_session_event.py --agent codex-cli --state-dir /tmp/state",
        }
        self.assertFalse(install_hooks.is_icontext_hook(foreign, "codex-cli"))

        self.codex_home.mkdir(parents=True)
        codex_file = self.codex_home / "hooks.json"
        codex_file.write_text(json.dumps({
            "hooks": {"SessionEnd": [{"matcher": "", "hooks": [foreign]}]}
        }, indent=2) + "\n")

        self.run_cli("--hooks", "codex-cli", "--skip-launchctl")
        installed = json.loads(codex_file.read_text())["hooks"]["SessionEnd"]
        self.assertEqual(len(installed), 2)

        self.run_cli("--uninstall-hooks", "codex-cli", "--skip-launchctl")
        remaining = json.loads(codex_file.read_text())["hooks"]["SessionEnd"]
        self.assertEqual(remaining, [{"matcher": "", "hooks": [foreign]}])

    def test_dry_run_never_executes_host_cli_version(self):
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        marker = self.root / "version_ran.txt"
        codex_bin = fake_bin / "codex"
        codex_bin.write_text(f"#!/bin/sh\necho ran > {shlex.quote(str(marker))}\nexit 0\n")
        codex_bin.chmod(0o755)

        env = self.base_env(PATH=f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}")
        proc = self.run_cli("--hooks", "codex-cli", "--dry-run", "--skip-launchctl", env=env)
        report = json.loads(proc.stdout)
        self.assertFalse(marker.exists())
        self.assertFalse(report["hooks"]["codex-cli"]["cli"]["version_probed"])

    def test_foreign_plist_with_same_label_is_refused_on_install_and_uninstall(self):
        if sys.platform != "darwin":
            self.skipTest("launchd plist test is macOS-specific")
        self.launch_dir.mkdir(parents=True)
        plist_path = self.launch_dir / f"{install_hooks.LAUNCHD_LABEL}.plist"
        foreign_bytes = plistlib.dumps({
            "Label": install_hooks.LAUNCHD_LABEL,
            "ProgramArguments": ["/usr/bin/python3", "/tmp/foreign/worker.py", "drain"],
        })
        plist_path.write_bytes(foreign_bytes)

        proc_install = self.run_cli("--scheduler", "--skip-launchctl", check=False)
        self.assertNotEqual(proc_install.returncode, 0)
        self.assertEqual(plist_path.read_bytes(), foreign_bytes)

        proc_uninstall = self.run_cli("--uninstall-scheduler", "--skip-launchctl", check=False)
        self.assertNotEqual(proc_uninstall.returncode, 0)
        self.assertEqual(plist_path.read_bytes(), foreign_bytes)

    def test_ensure_state_config_preserves_existing_authorized_projects(self):
        self.state_dir.mkdir(parents=True)
        cfg_path = self.state_dir / "config.json"
        existing = {"schema_version": 1, "projects": {"/tmp/proj": {"agents": ["codex-cli"], "allow_model": True}}, "runners": {}}
        cfg_path.write_text(json.dumps(existing, indent=2) + "\n")

        self.run_cli("--hooks", "codex-cli", "--skip-launchctl")
        self.assertEqual(json.loads(cfg_path.read_text()), existing)

    def test_installed_hook_and_worker_command_execute_end_to_end(self):
        self.run_cli("--hooks", "codex-cli", "--skip-launchctl")
        codex_data = json.loads((self.codex_home / "hooks.json").read_text())
        hook_cmd = codex_data["hooks"]["SessionEnd"][0]["hooks"][0]["command"]

        project = self.root / "proj"
        project.mkdir()
        sessions = self.codex_home / "sessions"
        sessions.mkdir(parents=True)
        transcript = sessions / "rollout-1.jsonl"
        transcript.write_text(json.dumps({
            "type": "session_meta",
            "payload": {"id": "sess-1", "cwd": str(project)},
        }) + "\n")

        # 显式授权该测试工程（安装本身不会自动授权）
        subprocess.run(
            [
                sys.executable, "-B", str(REPO / "tools" / "archive_cli.py"),
                "--state-dir", str(self.state_dir),
                "configure", "--project", str(project), "--agent", "codex-cli",
            ],
            env=self.base_env(),
            check=True,
            stdout=subprocess.PIPE,
        )

        # 用安装进 hooks.json 的命令直接投递 SessionEnd 载荷
        payload = json.dumps({
            "session_id": "sess-1",
            "transcript_path": str(transcript),
            "cwd": str(project),
            "hook_event_name": "SessionEnd",
            "reason": "other",
        })
        subprocess.run(shlex.split(hook_cmd), input=payload, env=self.base_env(), text=True, check=True)

        status = json.loads(subprocess.run(
            [
                sys.executable, "-B", str(REPO / "tools" / "archive_cli.py"),
                "--state-dir", str(self.state_dir), "status",
            ],
            env=self.base_env(),
            check=True,
            stdout=subprocess.PIPE,
            text=True,
        ).stdout)
        self.assertEqual(len(status), 1)
        self.assertEqual(status[0]["session_id"], "sess-1")

        # 验证 plist 里的 drain 命令可直接运行
        plist_bytes = install_hooks.build_launchd_plist(install_hooks.resolved_python(), self.state_dir)
        worker_cmd = plistlib.loads(plist_bytes)["ProgramArguments"]
        drain_out = json.loads(subprocess.run(
            worker_cmd,
            env=self.base_env(),
            check=True,
            stdout=subprocess.PIPE,
            text=True,
        ).stdout)
        self.assertIn("processed", drain_out)


if __name__ == "__main__":
    unittest.main()
