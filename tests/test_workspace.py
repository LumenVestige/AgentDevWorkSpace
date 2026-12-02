"""Workspace rule references and source protections, isolated from real installations."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from support import isolated_env, snapshot

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from command import update as agentdev
from lib import workspace

class SourceWorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agentdev-source-update-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.home = self.base / "installation"
        self.source = self.home / "app"
        self.source.mkdir(parents=True)
        for name in ("scripts", "skills", "publish"):
            shutil.copytree(ROOT / name, self.source / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copy2(ROOT / "AGENTS.md", self.source / "AGENTS.md")
        (self.source / ".agentdev-app").touch()
        (self.home / "install.json").write_text(json.dumps({"repository": "test-repository"}))
        self.version = agentdev.read_version(self.source)
        for patcher in (
            mock.patch.dict(os.environ, isolated_env(self.base), clear=True),
            mock.patch.object(workspace, "runtime_errors", return_value=[]),
            mock.patch.object(workspace, "install_dependencies"),
            mock.patch.object(workspace, "project_settings", return_value={"personal": "tester"}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            patcher.__enter__()
            self.addCleanup(patcher.__exit__, None, None, None)

    def project(self, name="renamed-checkout", source=True):
        project = self.base / name
        project.mkdir()
        subprocess.run(["git", "-c", "init.templateDir=", "init", "-q", str(project)], check=True)
        (project / "agent-workspace").mkdir()
        if source:
            self.remote(project, "add", "origin", workspace.REPOSITORY)
        (project / "AGENTS.md").write_bytes(b"# Local rules\r\nKeep these exact bytes.")
        (project / ".gitignore").write_bytes(b"# Local ignores\r\n/keep-me")
        return project

    def remote(self, project, *args):
        subprocess.run(["git", "-C", str(project), "remote", *args], check=True)

    def snapshot(self, project):
        return {name: ((project / name).read_bytes(), (project / name).lstat().st_mtime_ns,
                       (project / name).is_symlink()) for name in ("AGENTS.md", ".gitignore")}

    def update(self, project, remote, current_directory=False):
        def run(args, **kwargs):
            if args[:2] == ["git", "clone"]:
                checkout = Path(args[-1])
                shutil.copytree(self.source, checkout)
                (checkout / "publish/version").write_text(agentdev.version_text(remote) + "\n")
            else:
                self.assertEqual(args[1:3], [self.source / "scripts/command/app.py", "init"])
                self.assertEqual(Path(args[-1]), project)
                workspace.initialize(self.source, self.home, Path(args[-1]))

        def install(checkout, home, **kwargs):
            self.assertEqual(home, self.home)
            shutil.copytree(checkout, self.source, dirs_exist_ok=True)

        # This fixture mocks downloads/installations, not Git recovery (real Git is
        # covered in test_repository); keep workspace protection independent of it.
        with mock.patch.object(agentdev, "missing_repository", return_value=False), \
                mock.patch.object(agentdev, "run", side_effect=run), \
                mock.patch("lib.installer.run", side_effect=run), \
                mock.patch.object(agentdev, "install", side_effect=install), \
                mock.patch.object(agentdev.Path, "cwd", return_value=project):
            agentdev.update(self.home, project=None if current_directory else str(project), remote=remote)

    def assert_workspace_refreshed(self, project):
        ws = project / "agent-workspace"
        self.assertEqual((ws / "skills/common/sdd/welcome.md").read_bytes(),
                         (self.source / "skills/sdd/welcome.md").read_bytes())
        self.assertEqual((ws / ".agent/env/agentskill-version").read_text(),
                         (self.source / "publish/version").read_text())
        for path in (project / ".claude/settings.local.json", project / ".codex/hooks.json"):
            self.assertIn("Stop", json.loads(path.read_text())["hooks"])
        self.assertIn('Stop', json.loads((project / '.agents/hooks.json').read_text())['agentdev-workspace'])
        self.assertTrue((project / '.agents/skills/sdd/SKILL.md').is_file())
        self.assertIn(json.dumps(str(project)), (project / workspace.OPENCODE_PLUGIN).read_text())

    def test_update_preserves_source_files_with_or_without_new_version(self):
        project = self.project()
        before = self.snapshot(project)
        versions = (self.version, (*self.version[:2], self.version[2] + 1))
        for index, remote in enumerate(versions):
            with self.subTest(remote=remote):
                self.update(project, remote, current_directory=index == 0)
                self.assertEqual(self.snapshot(project), before)
                self.assert_workspace_refreshed(project)

    def test_init_and_update_leave_legacy_notes_for_explicit_fix(self):
        project = self.project(source=False)
        notes = project / "agent-workspace/tester/notes"
        notes.mkdir(parents=True)
        legacy = notes / "26-11-17-10-20-30-topic.md"
        legacy.write_bytes(b"# Legacy note\r\n")
        for refresh in (lambda: workspace.initialize(self.source, self.home, project),
                        lambda: self.update(project, self.version),
                        lambda: self.update(project, (*self.version[:2], self.version[2] + 1))):
            refresh()
            self.assertEqual(legacy.read_bytes(), b"# Legacy note\r\n")
            self.assertFalse((notes / "git-commit-change").exists())

    def test_update_regular_project_still_updates_managed_files(self):
        project = self.project("AgentDevWorkSpace", source=False)
        gitignore = project / ".gitignore"
        self.update(project, self.version)
        self.assert_agent_reference(project)
        lines = gitignore.read_text().splitlines()
        self.assertEqual(lines[:2], ["# Local ignores", "/keep-me"])
        self.assertIn("/agent-workspace/workers/*/specs/", lines)
        self.assertEqual(lines.count("/agent-workspace/skills/"), 1)
        self.assertEqual(lines.count("/agent-workspace/AGENTS.md"), 1)
        ignored_paths = ["agent-workspace/skills/custom/package.json5", "agent-workspace/AGENTS.md"]
        ignored = subprocess.check_output(
            ["git", "-C", str(project), "check-ignore", "--", *ignored_paths], text=True,
        )
        self.assertEqual(ignored.splitlines(), ignored_paths)
        previous = gitignore.read_bytes()
        workspace.initialize(self.source, self.home, project)
        self.assertEqual(gitignore.read_bytes(), previous)
        self.assert_workspace_refreshed(project)

    def assert_agent_reference(self, project):
        agents = project / "AGENTS.md"
        text = agents.read_text()
        self.assertFalse(agents.is_symlink())
        self.assertEqual(text.count(workspace.MARK_BEGIN), 1)
        self.assertEqual(text.count("(agent-workspace/AGENTS.md)"), 1)
        self.assertNotIn("## 工作方式", text)
        self.assertEqual((project / "agent-workspace/AGENTS.md").read_bytes(),
                         (self.source / "AGENTS.md").read_bytes())
        for name in ("CLAUDE.md", "GEMINI.md"):
            self.assertEqual((project / name).read_text(), text)

    def test_init_hooks_use_installation_with_a_separate_template_directory(self):
        project = self.project(source=False)
        template = self.base / "template checkout"
        shutil.copytree(self.source, template)
        workspace.initialize(template, self.home, project)
        pointer = project / "agent-workspace/.agent/env/agentskill-path"
        self.assertEqual(pointer.read_text().strip(), str(self.source))
        for relative in workspace.HOOK_PATHS:
            path = project / relative
            cfg = json.loads(path.read_text())
            for event in workspace.SCRIPTS:
                for command in workspace.hook_commands(path, cfg, event):
                    args = shlex.split(command)
                    self.assertEqual(args[0], str(self.home / "venv/bin/python"))
                    launcher = "agy_hook.py" if path.parent.name == ".agents" else "run_skill.py"
                    self.assertEqual(args[2], str(self.source / "scripts/lib" / launcher))

    def test_init_references_rules_and_refreshes_only_referenced_file(self):
        project = self.project(source=False)
        workspace.initialize(self.source, self.home, project)
        self.assert_agent_reference(project)
        self.assertEqual((project / "GEMINI.md").readlink(), Path("AGENTS.md"))
        self.assertIn("/GEMINI.md", (project / ".git/info/exclude").read_text().splitlines())
        agents = project / "AGENTS.md"
        before = agents.read_bytes(), agents.stat().st_mtime_ns
        self.assertIn("# Local rules\nKeep these exact bytes.", agents.read_text())
        with (self.source / "AGENTS.md").open("a") as rules:
            rules.write("\nUpdated shared rules\n")
        workspace.initialize(self.source, self.home, project)
        self.assert_agent_reference(project)
        self.assertEqual((agents.read_bytes(), agents.stat().st_mtime_ns), before)

    def test_init_replaces_old_inline_blocks_preserving_surrounding_rules(self):
        project = self.project(source=False)
        agents = project / "AGENTS.md"
        block = (workspace.MARK_BEGIN + "\n\n" +
                 (self.source / "AGENTS.md").read_text() + workspace.MARK_END)
        agents.write_text("# Project rules\n\n" + block + "\n\nKeep this footer.\n\n" + block + "\n")
        workspace.initialize(self.source, self.home, project)
        self.assert_agent_reference(project)
        self.assertIn("# Project rules", agents.read_text())
        self.assertIn("Keep this footer.", agents.read_text())
        before = agents.read_bytes()
        workspace.initialize(self.source, self.home, project)
        self.assertEqual(agents.read_bytes(), before)

    def test_init_creates_reference_when_agents_is_missing(self):
        project = self.project(source=False)
        (project / "AGENTS.md").unlink()
        workspace.initialize(self.source, self.home, project)
        self.assert_agent_reference(project)

    def test_init_migrates_old_managed_agents_links_and_copies(self):
        for kind in ("symlink", "copy"):
            with self.subTest(kind=kind):
                project = self.project(kind, source=False)
                agents = project / "AGENTS.md"
                agents.unlink()
                if kind == "symlink":
                    agents.symlink_to(self.source / "AGENTS.md")
                    state = "symlink"
                else:
                    shutil.copy2(self.source / "AGENTS.md", agents)
                    state = workspace.fingerprint(agents)
                env = project / "agent-workspace/.agent/env"
                env.mkdir(parents=True)
                (env / "managed-links.json").write_text(json.dumps({str(agents): state}))
                original = (self.source / "AGENTS.md").read_bytes()
                workspace.initialize(self.source, self.home, project)
                self.assert_agent_reference(project)
                self.assertEqual((self.source / "AGENTS.md").read_bytes(), original)

    def test_init_preserves_user_modified_managed_agents_copy(self):
        project = self.project(source=False)
        agents = project / "AGENTS.md"
        shutil.copy2(self.source / "AGENTS.md", agents)
        state = workspace.fingerprint(agents)
        agents.write_text(agents.read_text() + "\nUser customizations\n")
        env = project / "agent-workspace/.agent/env"
        env.mkdir(parents=True)
        (env / "managed-links.json").write_text(json.dumps({str(agents): state}))
        before = agents.read_bytes(), agents.stat().st_mtime_ns
        workspace.initialize(self.source, self.home, project)
        self.assertEqual((agents.read_bytes(), agents.stat().st_mtime_ns), before)

    def test_init_preserves_unmanaged_agents_symlink(self):
        project = self.project(source=False)
        agents = project / "AGENTS.md"
        target = self.base / "user-agent-rules.md"
        agents.rename(target)
        agents.symlink_to(target)
        before = target.read_bytes(), target.stat().st_mtime_ns
        workspace.initialize(self.source, self.home, project)
        self.assertTrue(agents.is_symlink())
        self.assertEqual(agents.resolve(), target)
        self.assertEqual((target.read_bytes(), target.stat().st_mtime_ns), before)

    def test_init_reference_works_without_symlink_support(self):
        project = self.project(source=False)
        (project / "AGENTS.md").unlink()
        # 本测试只模拟规则/skill 链接的复制回退，避开共享运行时兼容链接。
        (project / "agent-workspace/.agent/env/venv").mkdir(parents=True)
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("no symlinks")):
            workspace.initialize(self.source, self.home, project)
            self.assert_agent_reference(project)
            workspace.initialize(self.source, self.home, project)
            self.assert_agent_reference(project)
        for name in ("CLAUDE.md", "GEMINI.md"):
            self.assertFalse((project / name).is_symlink())

    def test_init_preserves_source_symlinks_and_their_targets(self):
        project = self.project()
        for name in ("AGENTS.md", ".gitignore"):
            path = project / name
            target = self.base / (name + ".target")
            path.rename(target)
            path.symlink_to(target)
        env = project / "agent-workspace/.agent/env"
        env.mkdir(parents=True)
        (env / "managed-links.json").write_text(json.dumps({str(project / "AGENTS.md"): "symlink"}))
        before = self.snapshot(project)
        workspace.initialize(self.source, self.home, project)
        self.assertEqual(self.snapshot(project), before)
        self.assert_workspace_refreshed(project)

    def test_source_detection_supports_renamed_and_linked_directories(self):
        project = self.project("arbitrary-checkout-name")
        alias = self.base / "checkout-link"
        alias.symlink_to(project, target_is_directory=True)
        self.assertTrue(workspace.is_source_repository(project))
        self.assertTrue(workspace.is_source_repository(alias))
        self.assertFalse(workspace.is_source_repository(self.project("AgentDevWorkSpace", source=False)))

    def test_source_detection_excludes_managed_installations(self):
        project = self.project()
        (project / ".agentdev-app").touch()
        with mock.patch.object(workspace, "git") as git:
            self.assertFalse(workspace.is_source_repository(project))
            git.assert_not_called()

    def test_source_detection_normalizes_remote_urls(self):
        project = self.project()
        urls = (
            "https://github.com/LumenVestige/AgentDevWorkSpace.git",
            "https://github.com/LumenVestige/AgentDevWorkSpace/",
            "git@github.com:LumenVestige/AgentDevWorkSpace.git",
            "git@github.com:LumenVestige/AgentDevWorkSpace",
            "ssh://git@github.com/LumenVestige/AgentDevWorkSpace.git",
            "ssh://git@github.com:22/LumenVestige/AgentDevWorkSpace.git/",
            "git://github.com/LumenVestige/AgentDevWorkSpace.git",
            "https://GITHUB.COM/lumenvestige/AGENTDEVWORKSPACE.GIT",
        )
        for url in urls:
            with self.subTest(url=url):
                self.remote(project, "set-url", "origin", url)
                self.assertTrue(workspace.is_source_repository(project))

    def test_source_detection_checks_remotes_other_than_origin(self):
        project = self.project()
        self.remote(project, "set-url", "origin", "https://github.com/someone/AgentDevWorkSpace.git")
        self.assertFalse(workspace.is_source_repository(project))
        self.remote(project, "add", "upstream", workspace.REPOSITORY)
        self.assertTrue(workspace.is_source_repository(project))
        self.remote(project, "remove", "origin")
        self.assertTrue(workspace.is_source_repository(project))

    def test_source_detection_rejects_unrelated_and_invalid_remotes(self):
        project = self.project()
        urls = (
            "https://github.com/other/AgentDevWorkSpace.git",
            "https://example.com/LumenVestige/AgentDevWorkSpace.git",
            "https://github.com.evil.example/LumenVestige/AgentDevWorkSpace.git",
            "https://github.com/LumenVestige/AgentDevWorkSpace-extra.git",
            "https://github.com/LumenVestige/AgentDevWorkSpace/subdirectory",
            "file://github.com/LumenVestige/AgentDevWorkSpace.git",
            "/tmp/LumenVestige/AgentDevWorkSpace.git",
            "https://[invalid",
        )
        for url in urls:
            with self.subTest(url=url):
                self.remote(project, "set-url", "origin", url)
                self.assertFalse(workspace.is_source_repository(project))
        self.remote(project, "remove", "origin")
        self.assertFalse(workspace.is_source_repository(project))
        self.assertFalse(workspace.is_source_repository(self.base))

    def test_init_does_not_create_missing_source_files(self):
        project = self.project()
        for name in ("AGENTS.md", ".gitignore"):
            (project / name).unlink()
        workspace.initialize(self.source, self.home, project)
        for name in ("AGENTS.md", ".gitignore"):
            self.assertFalse((project / name).exists())
            self.assertFalse((project / name).is_symlink())
        self.assert_workspace_refreshed(project)

    def test_init_registers_all_clients_preserves_user_hooks_and_checks(self):
        project = self.project(source=False)
        path = project / '.agents/hooks.json'
        path.parent.mkdir()
        foreign = {'Stop': [{'type': 'command', 'command': 'echo USER'}]}
        custom_handler = {'type': 'command', 'command': 'echo CUSTOM'}
        path.write_text(json.dumps({'user': foreign, 'agentdev-workspace': {
            'Stop': [custom_handler, {'command': 'old/run_skill.py --agentdev notes/verify.py'}]}}))
        workspace.initialize(self.source, self.home, project)
        cfg = json.loads(path.read_text())
        self.assertEqual(cfg['user'], foreign)
        group = cfg['agentdev-workspace']
        self.assertIn(custom_handler, group['Stop'])
        for event, scripts in workspace.SCRIPTS.items():
            for script in scripts:
                handlers = [h for h in group[event] if script in h['command']]
                self.assertEqual(len(handlers), 1)
                self.assertIn('--client agy', handlers[0]['command'])
                self.assertIn('agy_hook.py', handlers[0]['command'])
        self.assertTrue((project / '.agents/skills/sdd/SKILL.md').is_file())
        before = path.read_bytes()
        workspace.initialize(self.source, self.home, project)
        self.assertEqual(path.read_bytes(), before)
        before = snapshot(project)
        self.assertEqual(workspace.check_workspace(project), 0)
        self.assertEqual(snapshot(project), before)

        cfg = json.loads(path.read_text())
        cfg['agentdev-workspace']['enabled'] = False
        path.write_text(json.dumps(cfg))
        workspace.initialize(self.source, self.home, project)
        self.assertFalse(json.loads(path.read_text())['agentdev-workspace']['enabled'])
        before = snapshot(project)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(workspace.check_workspace(project), 1)
        self.assertIn('.agents/hooks.json SessionStart sdd/welcome.py', output.getvalue())
        self.assertEqual(snapshot(project), before)


    def test_init_rejects_invalid_agy_configuration_before_refresh(self):
        for index, invalid in enumerate(('[]', '{"user":{"Stop":{}}}',
                                         '{"user":{"SessionStart":[{"command":5}]}}')):
            with self.subTest(invalid=invalid):
                project = self.project(f'invalid-agy-{index}', source=False)
                path = project / '.agents/hooks.json'
                path.parent.mkdir()
                path.write_text(invalid)
                before = snapshot(project)
                with self.assertRaises(ValueError):
                    workspace.initialize(self.source, self.home, project)
                self.assertEqual(snapshot(project), before)


    def test_init_uses_installed_runtime_when_templates_are_elsewhere(self):
        project = self.project(source=False)
        templates = self.base / 'templates'
        shutil.copytree(self.source, templates)
        workspace.initialize(templates, self.home, project)
        pointer = project / 'agent-workspace/.agent/env/agentskill-path'
        self.assertEqual(pointer.read_text().strip(), str(self.source))
        for name in ('.claude/settings.local.json', '.codex/hooks.json', '.agents/hooks.json'):
            text = (project / name).read_text()
            self.assertIn(str(self.source / 'scripts/lib'), text)
            self.assertNotIn(str(templates), text)

    def test_init_preserves_open_code_config_and_reports_plugin_conflict(self):
        project = self.project('OpenCode 项目', source=False)
        config = project / 'opencode.jsonc'
        config.write_text('{ // keep this comment\n"plugins": ["custom-plugin"],\n}\n')
        plugin = project / workspace.OPENCODE_PLUGIN
        workspace.initialize(self.source, self.home, project)
        before = snapshot(project)
        workspace.initialize(self.source, self.home, project)
        self.assertEqual(snapshot(project)[str(workspace.OPENCODE_PLUGIN)], before[str(workspace.OPENCODE_PLUGIN)])
        self.assertEqual(config.read_bytes(), before[config.name])
        plugin.write_text('// user customization\n')
        workspace.initialize(self.source, self.home, project)
        self.assertEqual(plugin.read_text(), '// user customization\n')
        before = snapshot(project)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(workspace.check_workspace(project), 1)
        self.assertIn('OpenCode 插件未受管或已修改', output.getvalue())
        self.assertEqual(snapshot(project), before)

    def test_init_preserves_symlinked_open_code_config_directory(self):
        project = self.project(source=False)
        elsewhere = self.base / 'other-config'
        elsewhere.mkdir()
        (project / '.opencode').symlink_to(elsewhere, target_is_directory=True)
        workspace.initialize(self.source, self.home, project)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_init_repairs_missing_plugin_without_replacing_custom_skill(self):
        project = self.project(source=False)
        workspace.initialize(self.source, self.home, project)
        plugin = project / workspace.OPENCODE_PLUGIN
        plugin.unlink()
        custom = project / 'agent-workspace/skills/custom/knowledge'
        custom.mkdir()
        (custom / 'SKILL.md').write_text('custom knowledge')
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(workspace.check_workspace(project), 1)
        self.assertIn('缺少或不安全的 OpenCode 插件', output.getvalue())
        self.assertFalse(plugin.exists())
        workspace.initialize(self.source, self.home, project)
        self.assertTrue(plugin.is_file())
        self.assertEqual((project / '.agents/skills/knowledge/SKILL.md').read_text(), 'custom knowledge')
        self.assertEqual(workspace.check_workspace(project), 0)



if __name__ == "__main__":
    unittest.main()
