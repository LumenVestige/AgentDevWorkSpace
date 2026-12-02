"""External custom skills (skills/custom/package.json5) loading, mounting, error handling and check."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest import mock

from support import ROOT, Sandbox, snapshot
from lib import workspace


class ExternalCustomSkills(Sandbox):
    def setUp(self):
        super().setUp()
        self.home = self.base / "installation"
        self.source = self.home / "app"
        self.source.mkdir(parents=True)
        for name in ("scripts", "skills", "publish"):
            shutil.copytree(ROOT / name, self.source / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copy2(ROOT / "AGENTS.md", self.source / "AGENTS.md")
        (self.source / ".agentdev-app").touch()
        self.fake_home = self.base / "user-home"
        self.fake_home.mkdir()
        self.env["HOME"] = str(self.fake_home)
        self.root = self.make_project()
        (self.root / "agent-workspace/skills/custom").mkdir(parents=True, exist_ok=True)
        (self.root / "agent-workspace/skills/custom/package.json5").write_text("[]\n", encoding="utf-8")

    def make_external_skill(self, parent, name, content=None):
        directory = Path(parent) / name
        directory.mkdir(parents=True, exist_ok=True)
        if content is not None:
            (directory / "SKILL.md").write_text(content, encoding="utf-8")
        return directory

    def write_package(self, text):
        path = self.root / "agent-workspace/skills/custom/package.json5"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_hook(self, success=True, client="claude"):
        return self.run_command(
            [sys.executable, "-B", ROOT / "scripts/lib/run_skill.py", "--agentdev",
             "--client", client, "--project", self.root, "sdd/load_external_skills.py"],
            cwd=self.root, success=success,
        )

    def run_agy_hook(self):
        return self.run_command(
            [sys.executable, "-B", ROOT / "scripts/lib/agy_hook.py", "--agentdev",
             "--client", "agy", "--project", self.root, "--event", "SessionStart",
             "sdd/load_external_skills.py"],
            cwd=self.root, input="{}",
        )

    def init_project(self, project):
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(workspace, "runtime_errors", return_value=[]), \
                mock.patch.object(workspace, "install_dependencies"), \
                mock.patch.object(workspace, "project_settings", return_value={"personal": "tester"}), \
                contextlib.redirect_stdout(io.StringIO()):
            workspace.initialize(self.source, self.home, project)

    def assert_external_mounted(self, project, name, ext_dir, *, claude_symlink=True):
        claude = project / ".claude/skills" / name
        if claude_symlink:
            self.assertTrue(claude.is_symlink())
            self.assertEqual(claude.resolve(), ext_dir.resolve())
        else:
            self.assertTrue(claude.is_dir())
            self.assertFalse(claude.is_symlink())
        agent = project / ".agents/skills" / name
        self.assertTrue(agent.is_dir())
        self.assertFalse(agent.is_symlink())
        wrapper = (agent / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn(f"name: {name}", wrapper)
        self.assertIn(str((ext_dir / "SKILL.md").resolve()), wrapper)
        return wrapper

    def test_init_creates_default_package_json5_and_preserves_existing(self):
        project = self.base / "fresh-project"
        project.mkdir()
        self.git("init", "-q", "-b", "master", project)
        self.init_project(project)
        package = project / "agent-workspace/skills/custom/package.json5"
        self.assertTrue(package.is_file())
        import json5
        default_text = package.read_text(encoding="utf-8")
        self.assertEqual(json5.loads(default_text), [])
        self.assertNotIn("auto-dev", default_text)
        comments = "\n".join(line for line in default_text.splitlines() if line.startswith("//"))
        for detail in ('"cmd"', '"dir"', '"desc"', "SKILL.md", "绝对路径", "~/", "相对项目根目录", "skills/common/<name>"):
            with self.subTest(detail=detail):
                self.assertIn(detail, comments)

        ext = self.make_external_skill(self.base / "ext", "my-lint", "---\nname: my-lint\ndescription: 代码风格检查\n---\n# Lint\n")
        custom_text = f"// keep my comment\n[\n  {json.dumps(str(ext))},\n]\n"
        package.write_text(custom_text, encoding="utf-8")
        self.init_project(project)
        self.assertEqual(package.read_text(encoding="utf-8"), custom_text)
        self.assert_external_mounted(project, "my-lint", ext)

    def test_session_start_resolves_abs_tilde_and_relative_paths_and_injects_context(self):
        abs_skill = self.make_external_skill(
            self.base / "abs-store", "review-guide",
            "---\nname: review-guide\ndescription: 代码评审标准\n---\n# Review\n",
        )
        tilde_skill = self.make_external_skill(
            self.fake_home / "shared-skills", "release-helper",
            "# 发布助手\n详细步骤\n",
        )
        rel_skill = self.make_external_skill(
            self.root / "vendor-skills", "local-ext",
            "---\nname: local-ext\ndescription: |\n  多行描述\n  第二行\n---\n# Local\n",
        )
        self.write_package(
            "// external skills\n[\n"
            f"  {json.dumps(str(abs_skill))},\n"
            '  "~/shared-skills/release-helper",\n'
            '  "./vendor-skills/local-ext",\n'
            "]\n"
        )
        result = self.run_hook()
        payload = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(payload["hookEventName"], "SessionStart")
        context = payload["additionalContext"]
        for expected in (
            "review-guide", "代码评审标准", str((abs_skill / "SKILL.md").resolve()),
            "release-helper", "发布助手", str((tilde_skill / "SKILL.md").resolve()),
            "local-ext", "多行描述 第二行", str((rel_skill / "SKILL.md").resolve()),
        ):
            self.assertIn(expected, context)
        for name, expected_path in (
            ("review-guide", abs_skill),
            ("release-helper", tilde_skill),
            ("local-ext", rel_skill),
        ):
            self.assert_external_mounted(self.root, name, expected_path)

    def test_override_common_skill_and_restore_and_cleanup_on_removal(self):
        # Seed managed common links as init would.
        managed = {}
        common_sdd = self.root / "agent-workspace/skills/common/sdd"
        for directory in (".claude/skills", ".agents/skills"):
            workspace.link_or_copy(self.root / directory / "sdd", common_sdd, managed)
        env = self.root / "agent-workspace/.agent/env"
        (env / "managed-links.json").write_text(json.dumps(managed), encoding="utf-8")

        ext_sdd = self.make_external_skill(self.base / "ext", "sdd", "# External SDD Override\n")
        ext_extra = self.make_external_skill(self.base / "ext", "extra-tool", "# Extra Tool\n")
        self.write_package(json.dumps([str(ext_sdd), str(ext_extra)]))
        self.run_hook()

        self.assert_external_mounted(self.root, "sdd", ext_sdd)
        self.assert_external_mounted(self.root, "extra-tool", ext_extra)

        # Remove both from package.json5 -> sdd restored to common, extra-tool cleaned up.
        self.write_package("[]\n")
        result = self.run_hook()
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"], "")
        for directory in (".claude/skills", ".agents/skills"):
            self.assertEqual((self.root / directory / "sdd").resolve(), common_sdd.resolve())
            self.assertFalse((self.root / directory / "extra-tool").exists())
            self.assertFalse((self.root / directory / "extra-tool").is_symlink())

    def test_copy_fallback_when_symlinks_unavailable(self):
        ext = self.make_external_skill(self.base / "ext", "copied-skill", "# Copied V1\n")
        self.write_package(json.dumps([str(ext)]))
        from _custom_skills import sync_external_skills
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("no symlinks")):
            sync_external_skills(self.root)
            self.assert_external_mounted(self.root, "copied-skill", ext, claude_symlink=False)
            self.assertIn("Copied V1", (self.root / ".claude/skills/copied-skill/SKILL.md").read_text(encoding="utf-8"))
            self.assertIn("Copied V1", (self.root / ".agents/skills/copied-skill/SKILL.md").read_text(encoding="utf-8"))
            # Updating source refreshes unmodified managed copy and wrapper description.
            (ext / "SKILL.md").write_text("# Copied V2\n", encoding="utf-8")
            sync_external_skills(self.root)
            self.assertIn("Copied V2", (self.root / ".claude/skills/copied-skill/SKILL.md").read_text(encoding="utf-8"))
            self.assertIn("Copied V2", (self.root / ".agents/skills/copied-skill/SKILL.md").read_text(encoding="utf-8"))
            # Removing cleans up unmodified managed copy and wrapper dir.
            self.write_package("[]\n")
            sync_external_skills(self.root)
            for directory in (".claude/skills", ".agents/skills"):
                self.assertFalse((self.root / directory / "copied-skill").exists())

    def test_invalid_configs_and_paths_fail_visibly_without_partial_mount(self):
        valid = self.make_external_skill(self.base / "ext", "good-skill", "# Good\n")
        no_md = self.make_external_skill(self.base / "ext", "missing-md", content=None)
        empty_md = self.make_external_skill(self.base / "ext", "empty-md", content="   \n")
        bad_utf8 = self.make_external_skill(self.base / "ext", "bad-utf8", content="# temp\n")
        (bad_utf8 / "SKILL.md").write_bytes(b"\xff\xfe")
        dup_a = self.make_external_skill(self.base / "dup-a", "same-name", "# A\n")
        dup_b = self.make_external_skill(self.base / "dup-b", "same-name", "# B\n")
        local_custom = self.root / "agent-workspace/skills/custom/local-one"
        local_custom.mkdir(parents=True)
        (local_custom / "SKILL.md").write_text("# Local Custom\n", encoding="utf-8")
        ext_local_conflict = self.make_external_skill(self.base / "ext", "local-one", "# External Conflict\n")
        file_entry = self.base / "plain-file.md"
        file_entry.write_text("# File\n", encoding="utf-8")

        cases = [
            ("bad json5", "[unclosed", "格式错误"),
            ("empty file", "   // only comment\n", "格式错误"),
            ("not array", '{"skills": []}', "JSON 数组"),
            ("non-string item", "[123]", "非空字符串"),
            ("blank string item", '["   "]', "非空字符串"),
            ("missing path", json.dumps([str(valid), str(self.base / "does-not-exist")]), "路径不存在"),
            ("file instead of dir", json.dumps([str(valid), str(file_entry)]), "不是目录"),
            ("missing SKILL.md", json.dumps([str(valid), str(no_md)]), "缺少 SKILL.md"),
            ("empty SKILL.md", json.dumps([str(valid), str(empty_md)]), "内容为空"),
            ("unreadable SKILL.md", json.dumps([str(valid), str(bad_utf8)]), "无法读取"),
            ("duplicate in package", json.dumps([str(dup_a), str(dup_b)]), "重名冲突"),
            ("conflict with local custom", json.dumps([str(valid), str(ext_local_conflict)]), "本地 custom skill 重名冲突"),
        ]
        for label, content, expected_error in cases:
            with self.subTest(label=label):
                self.write_package(content)
                result = self.run_hook(success=False)
                self.assertIn("外部 skill 加载失败", result.stderr)
                self.assertIn(expected_error, result.stderr)
                # Atomic pre-flight: valid first skill must NOT be half-mounted.
                self.assertFalse((self.root / ".claude/skills/good-skill").exists())
                self.assertFalse((self.root / ".agents/skills/good-skill").exists())

    def test_unmanaged_target_conflict_fails_and_preserves_user_files(self):
        ext = self.make_external_skill(self.base / "ext", "user-owned", "# External\n")
        unmanaged = self.root / ".agents/skills/user-owned"
        unmanaged.mkdir(parents=True)
        (unmanaged / "SKILL.md").write_text("USER MANUAL FILE", encoding="utf-8")
        self.write_package(json.dumps([str(ext)]))

        result = self.run_hook(success=False)
        self.assertIn("未受管", result.stderr)
        self.assertEqual((unmanaged / "SKILL.md").read_text(encoding="utf-8"), "USER MANUAL FILE")
        self.assertFalse((self.root / ".claude/skills/user-owned").exists())

    def test_init_fails_when_existing_package_is_invalid(self):
        project = self.base / "broken-init"
        project.mkdir()
        self.git("init", "-q", "-b", "master", project)
        package = project / "agent-workspace/skills/custom/package.json5"
        package.parent.mkdir(parents=True)
        package.write_text('["/definitely/missing/skill-dir"]\n', encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            self.init_project(project)
        self.assertIn("路径不存在", str(ctx.exception))

    def test_hook_registration_and_agy_protocol_for_success_empty_and_error(self):
        for relative in (".claude/settings.local.json", ".codex/hooks.json", ".agents/hooks.json"):
            path = self.root / relative
            workspace.register_hooks(path, {}, sys.executable, ROOT, self.root)
            cfg = json.loads(path.read_text(encoding="utf-8"))
            commands = workspace.hook_commands(path, cfg, "SessionStart")
            self.assertTrue(any("sdd/load_external_skills.py" in cmd for cmd in commands), relative)
            if not relative.startswith(".agents/"):
                entries = [
                    e for e in cfg["hooks"]["SessionStart"]
                    if any("sdd/load_external_skills.py" in h["command"] for h in e["hooks"])
                ]
                self.assertEqual(len(entries), 1)
                self.assertNotIn("matcher", entries[0])

        # Empty package -> agy injects nothing (no noise).
        self.write_package("[]\n")
        empty_res = self.run_agy_hook()
        self.assertEqual(json.loads(empty_res.stdout), {"injectSteps": []})

        # Valid external skill -> agy injects systemMessage context.
        ext = self.make_external_skill(self.base / "ext", "agy-skill", "---\ndescription: AGY 外部技能\n---\n# AGY\n")
        self.write_package(json.dumps([str(ext)]))
        ok_res = self.run_agy_hook()
        steps = json.loads(ok_res.stdout)["injectSteps"]
        self.assertEqual(len(steps), 1)
        self.assertIn("AGY 外部技能", steps[0]["systemMessage"]["systemMessage"])
        self.assertIn("agy-skill", steps[0]["systemMessage"]["systemMessage"])

        # Broken package -> agy surfaces visible errorMessage.
        self.write_package('["./nonexistent-skill"]\n')
        err_res = self.run_agy_hook()
        err_steps = json.loads(err_res.stdout)["injectSteps"]
        self.assertIn("外部 skill 加载失败", err_steps[0]["errorMessage"]["userMessage"])
        self.assertIn("路径不存在", err_steps[0]["errorMessage"]["userMessage"])

    def test_check_workspace_validates_package_read_only(self):
        for relative in workspace.HOOK_PATHS:
            workspace.register_hooks(self.root / relative, {}, sys.executable, ROOT, self.root)
        managed = {}
        workspace.register_opencode(self.root, ROOT, managed)
        (self.root / "agent-workspace/.agent/env/managed-links.json").write_text(
            json.dumps(managed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
        )
        # Valid external skill passes check without mutating files.
        ext = self.make_external_skill(self.base / "ext", "check-ok", "# Check OK\n")
        self.write_package(json.dumps([str(ext)]))
        before = snapshot(self.root)
        with mock.patch.object(workspace, "runtime_errors", return_value=[]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = workspace.check_workspace(self.root)
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertEqual(snapshot(self.root), before)
        # Check is strictly read-only: did not create symlinks.
        self.assertFalse((self.root / ".agents/skills/check-ok").exists())

        # Invalid external skill fails check read-only.
        self.write_package('["./missing-check-skill"]\n')
        before = snapshot(self.root)
        with mock.patch.object(workspace, "runtime_errors", return_value=[]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = workspace.check_workspace(self.root)
        self.assertEqual(rc, 1)
        self.assertIn("外部 skill 配置错误", buf.getvalue())
        self.assertEqual(snapshot(self.root), before)

        # Missing package.json5 fails check read-only.
        (self.root / "agent-workspace/skills/custom/package.json5").unlink()
        before = snapshot(self.root)
        with mock.patch.object(workspace, "runtime_errors", return_value=[]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = workspace.check_workspace(self.root)
        self.assertEqual(rc, 1)
        self.assertIn("skills/custom/package.json5", buf.getvalue())
        self.assertEqual(snapshot(self.root), before)

    def test_symlink_alias_unicode_spaces_and_nested_cwd_resolution(self):
        real_target = self.make_external_skill(
            self.base / "外部 store", "real-skill-v2",
            "\ufeff---\nname: alias-skill\ndescription: \"带空格与中文描述\"\n---\n# Title\n",
        )
        alias = self.base / "外部 store" / "代码审查 skill"
        alias.symlink_to(real_target, target_is_directory=True)
        rel_dir = self.make_external_skill(
            self.root / "nested store", "子目录技能",
            "---\ndescription: '单引号说明'\n---\n正文\n",
        )
        self.write_package(json.dumps([str(alias), "nested store/子目录技能"], ensure_ascii=False))
        child = self.root / "sub dir/deep"
        child.mkdir(parents=True)
        result = self.run_command(
            [sys.executable, "-B", ROOT / "scripts/lib/run_skill.py", "--agentdev",
             "--client", "codex", "--project", self.base, "sdd/load_external_skills.py"],
            cwd=child,
        )
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("代码审查 skill", context)
        self.assertIn("带空格与中文描述", context)
        self.assertIn("子目录技能", context)
        self.assertIn("单引号说明", context)
        self.assert_external_mounted(self.root, "代码审查 skill", real_target)
        self.assert_external_mounted(self.root, "子目录技能", rel_dir)

    def test_edge_case_package_and_skill_failures(self):
        # Broken symlink entry
        broken_entry = self.base / "broken-skill-link"
        broken_entry.symlink_to(self.base / "no-such-target", target_is_directory=True)
        self.write_package(json.dumps([str(broken_entry)]))
        self.assertIn("路径不存在", self.run_hook(success=False).stderr)

        # Hidden skill directory name
        hidden = self.make_external_skill(self.base / "ext", ".hidden-skill", "# Hidden\n")
        self.write_package(json.dumps([str(hidden)]))
        self.assertIn("目录名无效", self.run_hook(success=False).stderr)

        # Broken symlink as package.json5 itself
        package = self.root / "agent-workspace/skills/custom/package.json5"
        package.unlink()
        package.symlink_to(self.base / "missing-package.json5")
        self.assertIn("失效的符号链接", self.run_hook(success=False).stderr)

        # Directory as package.json5
        package.unlink()
        package.mkdir()
        self.assertIn("不是文件", self.run_hook(success=False).stderr)

        # Missing package.json5 is tolerated by hook (empty context) for un-refreshed workspaces
        package.rmdir()
        result = self.run_hook(success=True)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"], "")

    def test_unmanaged_symlink_and_modified_managed_copy_are_protected(self):
        # Unmanaged symlink pointing to another directory
        other_target = self.make_external_skill(self.base / "other", "shared-name", "# Other\n")
        ext_target = self.make_external_skill(self.base / "ext", "shared-name", "# External\n")
        unmanaged_link = self.root / ".claude/skills/shared-name"
        unmanaged_link.parent.mkdir(parents=True, exist_ok=True)
        unmanaged_link.symlink_to(other_target, target_is_directory=True)
        self.write_package(json.dumps([str(ext_target)]))
        err = self.run_hook(success=False).stderr
        self.assertIn("未受管符号链接", err)
        self.assertEqual(unmanaged_link.resolve(), other_target.resolve())
        unmanaged_link.unlink()

        # User-modified managed copy is not overwritten and fails visibly
        from _custom_skills import sync_external_skills
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("no symlinks")):
            sync_external_skills(self.root)
            copied_md = self.root / ".agents/skills/shared-name/SKILL.md"
            copied_md.write_text("USER EDITED COPY", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                sync_external_skills(self.root)
            self.assertIn("未受管文件或目录", str(ctx.exception))
            self.assertEqual(copied_md.read_text(encoding="utf-8"), "USER EDITED COPY")

    def test_init_overrides_common_and_restores_on_reinit(self):
        project = self.base / "reinit-override"
        project.mkdir()
        self.git("init", "-q", "-b", "master", project)
        self.init_project(project)
        common_sdd = project / "agent-workspace/skills/common/sdd"
        ext_sdd = self.make_external_skill(self.base / "ext", "sdd", "# Override via init\n")
        package = project / "agent-workspace/skills/custom/package.json5"
        package.write_text(json.dumps([str(ext_sdd)]) + "\n", encoding="utf-8")

        self.init_project(project)
        self.assert_external_mounted(project, "sdd", ext_sdd)

        package.write_text("[]\n", encoding="utf-8")
        self.init_project(project)
        for directory in (".claude/skills", ".agents/skills"):
            self.assertEqual((project / directory / "sdd").resolve(), common_sdd.resolve())

    def test_custom_skills_cli_check_and_sync_modes(self):
        ext = self.make_external_skill(self.base / "ext", "cli-skill", "---\ndescription: CLI 测试\n---\n# CLI\n")
        self.write_package(json.dumps([str(ext)]))
        check_res = self.run_command([sys.executable, "-B", ROOT / "skills/_custom_skills.py", "--check", self.root])
        items = json.loads(check_res.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "cli-skill")
        self.assertFalse((self.root / ".agents/skills/cli-skill").exists())

        sync_res = self.run_command([sys.executable, "-B", ROOT / "skills/_custom_skills.py", "--sync", self.root])
        self.assertEqual(json.loads(sync_res.stdout)[0]["name"], "cli-skill")
        self.assert_external_mounted(self.root, "cli-skill", ext)

        self.write_package('["./nope"]\n')
        fail_res = self.run_command(
            [sys.executable, "-B", ROOT / "skills/_custom_skills.py", "--check", self.root],
            success=False,
        )
        self.assertIn("路径不存在", fail_res.stderr)

    def test_end_to_end_real_installed_cli_init_check_and_all_three_client_hooks(self):
        from support import copy_source
        src = copy_source(self.base / "repo-source", version="0.3.0")
        self.git("init", "-q", "-b", "master", src)
        self.git("add", ".", cwd=src)
        self.git("commit", "-qm", "[update] fixture source", cwd=src)
        install_home = self.base / "real-install"
        env = dict(self.env, AGENTDEV_HOME=str(install_home))
        subprocess.run(["bash", "--noprofile", "--norc", "-c", 'source "$1" --no-path', "setup", str(src / "setup.sh")],
                       cwd=self.base, env=env, capture_output=True, text=True, check=True, timeout=120)
        cli = install_home / "bin/agentdev"
        project = self.base / "e2e-project"
        project.mkdir()
        self.git("init", "-q", "-b", "master", project)

        init_res = subprocess.run([str(cli), "init"], cwd=project, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(init_res.returncode, 0, init_res.stdout + init_res.stderr)
        package = project / "agent-workspace/skills/custom/package.json5"
        self.assertTrue(package.is_file())

        # Add an external skill after init (without re-running init) and run registered SessionStart hooks.
        ext = self.make_external_skill(self.base / "ext", "e2e-ext", "---\ndescription: 端到端外部技能\n---\n# E2E\n")
        package.write_text(json.dumps([str(ext)]) + "\n", encoding="utf-8")

        for relative, is_agy in (
            (".claude/settings.local.json", False),
            (".codex/hooks.json", False),
            (".agents/hooks.json", True),
        ):
            cfg = json.loads((project / relative).read_text(encoding="utf-8"))
            commands = workspace.hook_commands(project / relative, cfg, "SessionStart")
            cmd = next(c for c in commands if "sdd/load_external_skills.py" in c)
            res = subprocess.run(cmd, shell=True, cwd=project, env=env, input="{}",
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(res.returncode, 0, f"{relative}: {res.stdout}{res.stderr}")
            data = json.loads(res.stdout)
            if is_agy:
                self.assertIn("端到端外部技能", data["injectSteps"][0]["systemMessage"]["systemMessage"])
            else:
                self.assertIn("端到端外部技能", data["hookSpecificOutput"]["additionalContext"])

        self.assert_external_mounted(project, "e2e-ext", ext)

        check_ok = subprocess.run([str(cli), "check"], cwd=project, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(check_ok.returncode, 0, check_ok.stdout + check_ok.stderr)

        # Break package.json5 -> check fails AND all three clients' SessionStart hooks report error.
        package.write_text('["./broken-e2e-skill"]\n', encoding="utf-8")
        check_fail = subprocess.run([str(cli), "check"], cwd=project, env=env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(check_fail.returncode, 0)
        self.assertIn("外部 skill 配置错误", check_fail.stdout)

        for relative, is_agy in (
            (".claude/settings.local.json", False),
            (".codex/hooks.json", False),
            (".agents/hooks.json", True),
        ):
            cfg = json.loads((project / relative).read_text(encoding="utf-8"))
            cmd = next(c for c in workspace.hook_commands(project / relative, cfg, "SessionStart")
                       if "sdd/load_external_skills.py" in c)
            res = subprocess.run(cmd, shell=True, cwd=project, env=env, input="{}",
                                 capture_output=True, text=True, timeout=30)
            if is_agy:
                self.assertEqual(res.returncode, 0, res.stderr)
                msg = json.loads(res.stdout)["injectSteps"][0]["errorMessage"]["userMessage"]
                self.assertIn("外部 skill 加载失败", msg)
                self.assertIn("路径不存在", msg)
            else:
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("外部 skill 加载失败", res.stderr)
                self.assertIn("路径不存在", res.stderr)

    def test_object_entry_cmd_same_name_registers_commands_and_context(self):
        ext = self.make_external_skill(
            self.base / "ext", "auto-dev",
            "---\nname: auto-dev\ndescription: 通过 /auto-dev 唤起外部能力\n---\n# Auto Dev\n",
        )
        self.write_package(
            "[{\n"
            '  "cmd": "auto-dev", // 前缀命令\n'
            f'  "dir": {json.dumps(str(ext))}, // 目录\n'
            "}]\n"
        )
        result = self.run_hook()
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("`/auto-dev` → `auto-dev`", context)
        self.assertIn(str((ext / "SKILL.md").resolve()), context)
        self.assertIn(".claude/commands/", context)
        self.assertIn(".opencode/commands/", context)

        # .claude/skills uses symlink; .agents/skills uses real managed wrapper dir (no duplicate alias directory).
        self.assert_external_mounted(self.root, "auto-dev", ext)

        # Claude Code already exposes .claude/skills/auto-dev as /auto-dev; do NOT duplicate in .claude/commands/.
        self.assertFalse((self.root / ".claude/commands/auto-dev.md").exists())
        opencode_cmd = self.root / ".opencode/commands/auto-dev.md"
        self.assertTrue(opencode_cmd.is_file())
        text = opencode_cmd.read_text(encoding="utf-8")
        self.assertIn("description:", text)
        self.assertNotIn("->", text.splitlines()[1])
        self.assertIn(str((ext / "SKILL.md").resolve()), text)
        self.assertIn("/auto-dev $ARGUMENTS", text)

        # Legacy managed duplicate .claude/commands/auto-dev.md is automatically cleaned up on sync.
        legacy_claude = self.root / ".claude/commands/auto-dev.md"
        legacy_claude.parent.mkdir(parents=True, exist_ok=True)
        legacy_claude.write_text("legacy managed duplicate\n", encoding="utf-8")
        managed_path = self.root / "agent-workspace/.agent/env/managed-links.json"
        managed = json.loads(managed_path.read_text(encoding="utf-8"))
        from _custom_skills import fingerprint
        managed[str(legacy_claude)] = fingerprint(legacy_claude)
        managed_path.write_text(json.dumps(managed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        self.run_hook()
        self.assertFalse(legacy_claude.exists())

        # agy SessionStart injects /auto-dev mapping.
        agy_res = self.run_agy_hook()
        agy_msg = json.loads(agy_res.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("`/auto-dev` → `auto-dev`", agy_msg)

    def test_object_entry_cmd_alias_creates_agent_skill_and_cleans_up_on_rename_or_removal(self):
        ext = self.make_external_skill(
            self.base / "ext", "auto-dev",
            "---\nname: auto-dev\ndescription: 自动开发能力\n---\n# Auto Dev\n",
        )
        self.write_package(json.dumps([{"cmd": "ad", "dir": str(ext)}]))
        self.run_hook()

        # Original skill mounted, plus alias skill under .agents/skills/ad/ and command files.
        self.assert_external_mounted(self.root, "auto-dev", ext)
        alias_md = self.root / ".agents/skills/ad/SKILL.md"
        self.assertTrue(alias_md.is_file())
        self.assertFalse((self.root / ".agents/skills/ad").is_symlink())
        alias_text = alias_md.read_text(encoding="utf-8")
        self.assertIn("name: ad", alias_text)
        self.assertIn(str((ext / "SKILL.md").resolve()), alias_text)
        self.assertTrue((self.root / ".claude/commands/ad.md").is_file())
        self.assertTrue((self.root / ".opencode/commands/ad.md").is_file())

        # Rename cmd: ad -> ad2
        self.write_package(json.dumps([{"cmd": "ad2", "dir": str(ext)}]))
        self.run_hook()
        self.assertFalse((self.root / ".agents/skills/ad").exists())
        self.assertFalse((self.root / ".claude/commands/ad.md").exists())
        self.assertFalse((self.root / ".opencode/commands/ad.md").exists())
        self.assertTrue((self.root / ".agents/skills/ad2/SKILL.md").is_file())
        self.assertTrue((self.root / ".claude/commands/ad2.md").is_file())
        self.assertTrue((self.root / ".opencode/commands/ad2.md").is_file())

        # Drop cmd while keeping object entry with dir only
        self.write_package(json.dumps([{"dir": str(ext)}]))
        self.run_hook()
        self.assertFalse((self.root / ".agents/skills/ad2").exists())
        self.assertFalse((self.root / ".claude/commands/ad2.md").exists())
        self.assertFalse((self.root / ".opencode/commands/ad2.md").exists())
        self.assert_external_mounted(self.root, "auto-dev", ext)

        # Remove entry completely
        self.write_package("[]\n")
        self.run_hook()
        self.assertFalse((self.root / ".agents/skills/auto-dev").exists())
        self.assertFalse((self.root / ".claude/skills/auto-dev").exists())

    def test_mixed_object_and_string_entries_and_legacy_state_migration(self):
        legacy = self.make_external_skill(self.base / "ext", "legacy-one", "# Legacy\n")
        self.write_package(json.dumps([str(legacy)]))
        self.run_hook()
        # Simulate old list-format external-skills.json state.
        state_file = self.root / "agent-workspace/.agent/env/external-skills.json"
        state_file.write_text(json.dumps(["legacy-one"]) + "\n", encoding="utf-8")

        new_obj = self.make_external_skill(self.base / "ext", "runner", "---\nname: runner\ndescription: 任务执行\n---\n# Runner\n")
        new_str = self.make_external_skill(self.base / "ext", "helper", "# Helper\n")
        self.write_package(json.dumps([{"cmd": "run-task", "dir": str(new_obj)}, str(new_str)]))
        result = self.run_hook()
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("`/run-task` → `runner`", context)
        self.assertIn("- `helper`", context)
        self.assertFalse((self.root / ".agents/skills/legacy-one").exists())
        self.assertTrue((self.root / ".claude/commands/run-task.md").is_file())
        self.assertTrue((self.root / ".opencode/commands/run-task.md").is_file())
        self.assertTrue((self.root / ".agents/skills/run-task/SKILL.md").is_file())
        state = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(state, {"skills": ["runner", "helper"], "commands": ["run-task"], "command_skills": ["run-task"]})

    def test_cmd_validation_and_conflict_errors_are_atomic(self):
        good = self.make_external_skill(self.base / "ext", "good-one", "# Good\n")
        other = self.make_external_skill(self.base / "ext", "other-one", "# Other\n")
        local_custom = self.root / "agent-workspace/skills/custom/local-cmd"
        local_custom.mkdir(parents=True)
        (local_custom / "SKILL.md").write_text("# Local\n", encoding="utf-8")

        cases = [
            ("unknown key", [{"dir": str(good), "command": "foo"}], "不支持的字段"),
            ("missing dir", [{"cmd": "foo"}], "缺少有效的非空字符串字段 dir"),
            ("blank dir", [{"dir": "   ", "cmd": "foo"}], "缺少有效的非空字符串字段 dir"),
            ("non-string cmd", [{"dir": str(good), "cmd": 42}], "cmd 必须是非空字符串"),
            ("blank cmd", [{"dir": str(good), "cmd": "   "}], "cmd 必须是非空字符串"),
            ("non-string desc", [{"dir": str(good), "cmd": "ok-cmd", "desc": 123}], "desc 必须是非空字符串"),
            ("blank desc", [{"dir": str(good), "cmd": "ok-cmd", "desc": "   "}], "desc 必须是非空字符串"),
            ("leading slash cmd", [{"dir": str(good), "cmd": "/auto-dev"}], "不能包含前导 /"),
            ("space in cmd", [{"dir": str(good), "cmd": "auto dev"}], "cmd 格式无效"),
            ("traversal in cmd", [{"dir": str(good), "cmd": "../bad"}], "cmd 格式无效"),
            ("duplicate cmd case-insensitive", [{"dir": str(good), "cmd": "Auto-Dev"}, {"dir": str(other), "cmd": "auto-dev"}], "cmd 重复冲突"),
            ("cmd collides with other external skill", [{"dir": str(good), "cmd": "other-one"}, {"dir": str(other)}], "与其他外部 skill 重名冲突"),
            ("cmd collides with local custom skill", [{"dir": str(good), "cmd": "local-cmd"}], "与本地 custom skill 重名冲突"),
            ("cmd collides with common skill", [{"dir": str(good), "cmd": "sdd"}], "与通用 skill 重名冲突"),
        ]
        for label, payload, expected in cases:
            with self.subTest(label=label):
                self.write_package(json.dumps(payload))
                res = self.run_hook(success=False)
                self.assertIn("外部 skill 加载失败", res.stderr)
                self.assertIn(expected, res.stderr)
                self.assertFalse((self.root / ".claude/skills/good-one").exists())
                self.assertFalse((self.root / ".claude/commands").exists())
                self.assertFalse((self.root / ".opencode/commands").exists())

    def test_unmanaged_command_file_and_alias_skill_conflict_protection(self):
        ext = self.make_external_skill(self.base / "ext", "auto-dev", "---\nname: auto-dev\ndescription: 自动开发\n---\n# Auto Dev\n")
        self.write_package(json.dumps([{"cmd": "ad", "dir": str(ext)}]))

        # Unmanaged .claude/commands/ad.md
        claude_cmd = self.root / ".claude/commands/ad.md"
        claude_cmd.parent.mkdir(parents=True, exist_ok=True)
        claude_cmd.write_text("USER CLAUDE CMD", encoding="utf-8")
        err = self.run_hook(success=False).stderr
        self.assertIn("未受管", err)
        self.assertEqual(claude_cmd.read_text(encoding="utf-8"), "USER CLAUDE CMD")
        self.assertFalse((self.root / ".opencode/commands/ad.md").exists())
        claude_cmd.unlink()

        # Unmanaged .opencode/commands/ad.md
        opencode_cmd = self.root / ".opencode/commands/ad.md"
        opencode_cmd.parent.mkdir(parents=True, exist_ok=True)
        opencode_cmd.write_text("USER OPENCODE CMD", encoding="utf-8")
        err = self.run_hook(success=False).stderr
        self.assertIn("未受管", err)
        self.assertEqual(opencode_cmd.read_text(encoding="utf-8"), "USER OPENCODE CMD")
        opencode_cmd.unlink()

        # Unmanaged .agents/skills/ad/
        alias_dir = self.root / ".agents/skills/ad"
        alias_dir.mkdir(parents=True, exist_ok=True)
        (alias_dir / "SKILL.md").write_text("USER ALIAS SKILL", encoding="utf-8")
        err = self.run_hook(success=False).stderr
        self.assertIn("未受管", err)
        self.assertEqual((alias_dir / "SKILL.md").read_text(encoding="utf-8"), "USER ALIAS SKILL")
        shutil.rmtree(alias_dir)

        # Sync cleanly, then simulate user editing managed .opencode/commands/ad.md -> protected on re-sync & check.
        self.run_hook(success=True)
        opencode_cmd.write_text("USER EDITED MANAGED CMD", encoding="utf-8")
        err = self.run_hook(success=False).stderr
        self.assertIn("未受管", err)
        self.assertEqual(opencode_cmd.read_text(encoding="utf-8"), "USER EDITED MANAGED CMD")

        before = snapshot(self.root)
        check_res = self.run_command(
            [sys.executable, "-B", ROOT / "skills/_custom_skills.py", "--check", self.root],
            success=False,
        )
        self.assertIn("未受管", check_res.stderr)
        self.assertEqual(snapshot(self.root), before)

    def test_init_excludes_command_dirs_and_syncs_object_entries(self):
        project = self.base / "cmd-init-project"
        project.mkdir()
        self.git("init", "-q", "-b", "master", project)
        ext = self.make_external_skill(
            self.base / "ext", "auto-dev",
            "---\nname: auto-dev\ndescription: 外部自动开发\n---\n# Auto Dev\n",
        )
        package = project / "agent-workspace/skills/custom/package.json5"
        package.parent.mkdir(parents=True)
        package.write_text(json.dumps([{"cmd": "auto-dev", "dir": str(ext)}]) + "\n", encoding="utf-8")

        self.init_project(project)
        exclude_lines = (project / ".git/info/exclude").read_text(encoding="utf-8").splitlines()
        self.assertIn("/.claude/commands/", exclude_lines)
        self.assertIn("/.opencode/commands/", exclude_lines)
        self.assertIn("/.agents/skills.json", exclude_lines)
        self.assertFalse((project / ".claude/commands/auto-dev.md").exists())
        self.assertTrue((project / ".opencode/commands/auto-dev.md").is_file())
        self.assert_external_mounted(project, "auto-dev", ext)

    def test_all_four_clients_claude_codex_agy_opencode_cmd_registration(self):
        ext = self.make_external_skill(
            self.base / "ext", "auto-dev",
            "---\nname: auto-dev\ndescription: 四端前缀命令测试\n---\n# Auto Dev\n",
        )
        self.write_package(json.dumps([{"cmd": "ad", "dir": str(ext)}]))
        for relative in workspace.HOOK_PATHS:
            workspace.register_hooks(self.root / relative, {}, sys.executable, ROOT, self.root)
        managed = {}
        workspace.register_opencode(self.root, ROOT, managed)
        (self.root / "agent-workspace/.agent/env/managed-links.json").write_text(
            json.dumps(managed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
        )

        # 1. Claude & 2. Codex SessionStart hooks
        claude_res = self.run_hook(client="claude")
        claude_ctx = json.loads(claude_res.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("`/ad` → `auto-dev`", claude_ctx)
        self.assertIn("四端前缀命令测试", claude_ctx)

        codex_res = self.run_hook(client="codex")
        codex_ctx = json.loads(codex_res.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("`$ad`（等价于 `/ad`）→ `auto-dev`", codex_ctx)
        self.assertIn("Codex CLI", codex_ctx)
        self.assertIn("四端前缀命令测试", codex_ctx)

        # 3. Antigravity (agy) SessionStart hook
        agy_res = self.run_agy_hook()
        agy_msg = json.loads(agy_res.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("`/ad` → `auto-dev`", agy_msg)
        self.assertIn("四端前缀命令测试", agy_msg)

        # Verify client-specific command / skill registration targets
        self.assertTrue((self.root / ".claude/commands/ad.md").is_file())
        self.assertTrue((self.root / ".opencode/commands/ad.md").is_file())
        self.assertTrue((self.root / ".agents/skills/ad/SKILL.md").is_file())
        self.assert_external_mounted(self.root, "auto-dev", ext)

        # 4. OpenCode V2 plugin context + compaction hooks
        if shutil.which("node"):
            source = (self.root / workspace.OPENCODE_PLUGIN).read_text(encoding="utf-8").replace(
                'import { Plugin } from "@opencode/plugin"',
                "const Plugin = { define: (plugin) => plugin }",
            )
            plugin_mod = self.base / "opencode-ext-plugin.mjs"
            plugin_mod.write_text(source, encoding="utf-8")
            runner = self.base / "run-opencode-ext.mjs"
            runner.write_text(
                "import assert from 'node:assert/strict'\n"
                "import plugin from './opencode-ext-plugin.mjs'\n"
                "const [directory] = process.argv.slice(2)\n"
                "const hooks = {}\n"
                "const close = await plugin.setup({\n"
                "  location: { directory },\n"
                "  session: { hook: async (n, cb) => { hooks[n] = cb }, get: async () => ({ parentID: 'p' }) },\n"
                "  event: { subscribe: async function* () {} },\n"
                "})\n"
                "for (const name of ['context', 'compaction']) {\n"
                "  const ev = { sessionID: 's1', system: [] }\n"
                "  await hooks[name](ev)\n"
                "  const text = ev.system.map((p) => p.text).join('\\n')\n"
                "  assert.match(text, /`\\/ad` → `auto-dev`/)\n"
                "  assert.match(text, /四端前缀命令测试/)\n"
                "}\n"
                "close()\n",
                encoding="utf-8",
            )
            self.run_command(["node", runner, self.root])

    def test_desc_overrides_command_description_and_appears_in_welcome_table(self):
        ext_with_desc = self.make_external_skill(
            self.base / "ext", "auto-dev",
            "---\nname: auto-dev\ndescription: 原始冗长 SKILL 描述\n---\n# Auto Dev\n",
        )
        ext_alias_desc = self.make_external_skill(
            self.base / "ext", "reviewer",
            "---\nname: reviewer\ndescription: 原始评审描述\n---\n# Reviewer\n",
        )
        ext_no_desc = self.make_external_skill(
            self.base / "ext", "quick-note",
            "---\nname: quick-note\ndescription: 无显式 desc 时回退的技能摘要\n---\n# Quick Note\n",
        )
        ext_no_cmd = self.make_external_skill(
            self.base / "ext", "bg-helper",
            "---\nname: bg-helper\ndescription: 后台技能\n---\n# BG\n",
        )
        self.write_package(json.dumps([
            {"cmd": "auto-dev", "dir": str(ext_with_desc), "desc": "调用桌面端 Hermes 能力"},
            {"cmd": "rv", "dir": str(ext_alias_desc), "desc": "快速代码评审"},
            {"cmd": "quick-note", "dir": str(ext_no_desc)},
            {"dir": str(ext_no_cmd), "desc": "不带 cmd 不上表"},
        ], ensure_ascii=False))

        res = self.run_hook(client="claude")
        ctx = json.loads(res.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("调用桌面端 Hermes 能力", ctx)
        self.assertNotIn("原始冗长 SKILL 描述", ctx)
        self.assertIn("快速代码评审", ctx)
        self.assertNotIn("原始评审描述", ctx)
        self.assertIn("无显式 desc 时回退的技能摘要", ctx)

        # Command files & .agents/skills/ wrapper SKILL.md use explicit desc
        opencode_auto = (self.root / ".opencode/commands/auto-dev.md").read_text(encoding="utf-8")
        self.assertIn("调用桌面端 Hermes 能力", opencode_auto)
        self.assertNotIn("原始冗长 SKILL 描述", opencode_auto)
        agent_auto = (self.root / ".agents/skills/auto-dev/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("调用桌面端 Hermes 能力", agent_auto)
        self.assertNotIn("原始冗长 SKILL 描述", agent_auto)
        claude_rv = (self.root / ".claude/commands/rv.md").read_text(encoding="utf-8")
        self.assertIn("快速代码评审", claude_rv)
        self.assertNotIn("原始评审描述", claude_rv)
        alias_rv = (self.root / ".agents/skills/rv/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("快速代码评审", alias_rv)

        # Welcome hook appends external commands into the SDD shortcut table (Claude: /cmd, Codex: $cmd).
        for client, prefix in (("claude", "/"), ("codex", "$")):
            welcome_res = self.run_command(
                [sys.executable, "-B", ROOT / "scripts/lib/run_skill.py", "--agentdev",
                 "--client", client, "--project", self.root, "sdd/welcome.py"],
                cwd=self.root,
            )
            msg = json.loads(welcome_res.stdout)["systemMessage"]
            self.assertIn(f"{prefix}auto-dev", msg)
            self.assertIn("调用桌面端 Hermes 能力", msg)
            self.assertIn(f"{prefix}auto-dev <指令>", msg)
            self.assertIn(f"{prefix}rv", msg)
            self.assertIn("快速代码评审", msg)
            self.assertIn(f"{prefix}quick-note", msg)
            self.assertIn("无显式 desc 时回退的技能摘", msg)
            self.assertNotIn("不带 cmd 不上表", msg)
            table_lines = [line for line in msg.splitlines() if line.startswith(("│", "┌", "├", "└"))]
            self.assertTrue(table_lines)
            from sdd.render_welcome import display_width
            self.assertEqual(len({display_width(line) for line in table_lines}), 1)

    def test_agent_skill_wrapper_upgrades_legacy_symlink_and_cleans_legacy_manifest(self):
        ext = self.make_external_skill(
            self.base / "ext", "auto-dev",
            "---\nname: auto-dev\ndescription: 原始描述\n---\n# Auto Dev\n",
        )
        # Simulate pre-0.3.31 managed symlink under .agents/skills/auto-dev and legacy .agents/skills.json.
        legacy_link = self.root / ".agents/skills/auto-dev"
        legacy_link.parent.mkdir(parents=True, exist_ok=True)
        legacy_link.symlink_to(ext, target_is_directory=True)
        env = self.root / "agent-workspace/.agent/env"
        (env / "managed-links.json").write_text(json.dumps({str(legacy_link): "symlink"}), encoding="utf-8")
        legacy_entry = {"path": str(ext.resolve().parent), "include_only": ["auto-dev"]}
        user_entry = {"path": "/custom/user/skills", "include_only": ["my-own"]}
        manifest = self.root / ".agents/skills.json"
        manifest.write_text(json.dumps({"entries": [user_entry, legacy_entry]}), encoding="utf-8")
        (env / "external-skills.json").write_text(
            json.dumps({"skills": ["auto-dev"], "commands": ["auto-dev"], "command_skills": [], "agy_entries": [legacy_entry]}),
            encoding="utf-8",
        )

        self.write_package(json.dumps([{"cmd": "auto-dev", "dir": str(ext), "desc": "AgentWorkFlow 工作流"}], ensure_ascii=False))
        self.run_hook(client="agy")

        wrapper = self.assert_external_mounted(self.root, "auto-dev", ext)
        self.assertIn("AgentWorkFlow 工作流", wrapper)
        self.assertIn("/auto-dev", wrapper)
        self.assertIn("$auto-dev", wrapper)
        # Legacy managed entry removed from .agents/skills.json while preserving user's entry.
        self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), {"entries": [user_entry]})

