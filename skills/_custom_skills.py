"""外部自定义 skill（skills/custom/package.json5）解析、校验与受管装载。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys

sys.dont_write_bytecode = True

SKILL_DIRS = (".claude/skills", ".agents/skills")
CLAUDE_SKILL_DIR = ".claude/skills"
AGENT_SKILL_DIR = ".agents/skills"
CLAUDE_COMMAND_DIR = ".claude/commands"
OPENCODE_COMMAND_DIR = ".opencode/commands"
COMMAND_DIRS = (CLAUDE_COMMAND_DIR, OPENCODE_COMMAND_DIR)
AGY_SKILLS_MANIFEST = Path(".agents/skills.json")
ALLOWED_ENTRY_KEYS = frozenset({"dir", "cmd", "desc"})
CMD_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
PACKAGE_RELATIVE = Path("agent-workspace/skills/custom/package.json5")
DEFAULT_PACKAGE_JSON5 = (
    "// 外部自定义 skill 清单（JSON5 数组）。\n"
    "// 每项支持对象 { \"cmd\": \"auto-dev\", \"dir\": \"/path/to/skill\", \"desc\": \"命令说明\" }\n"
    "// （dir 必填且目录内须含 SKILL.md；cmd 可选，注册为前缀命令；desc 可选，作为命令描述及欢迎语表格用途说明），\n"
    "// 或兼容直接填写字符串目录路径（支持绝对路径、~/ 路径或相对项目根目录的路径）。\n"
    "// 启动 Agent 时自动按此清单装载外部 skill 并注册前缀命令；加载失败、与数组内或 skills/custom/<name> 重名时报错，允许覆盖 skills/common/<name>。\n"
    "[\n"
    "]\n"
)


def fingerprint(path):
    digest = hashlib.sha256()
    files = sorted(path.rglob("*")) if path.is_dir() else [path]
    for file in files:
        if file.is_file():
            digest.update(str(file.relative_to(path) if path.is_dir() else file.name).encode("utf-8"))
            digest.update(file.read_bytes())
    return digest.hexdigest()


def _write_if_changed(path, text):
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _load_managed_links(env):
    path = env / "managed-links.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8") or "{}")
    if not isinstance(data, dict):
        raise ValueError(f"受管链接状态格式错误：{path}")
    return data


def _load_external_state(env):
    path = env / "external-skills.json"
    if not path.exists():
        return {"skills": [], "commands": [], "command_skills": [], "agy_entries": []}
    data = json.loads(path.read_text(encoding="utf-8") or "[]")
    if isinstance(data, list) and all(isinstance(item, str) for item in data):
        return {"skills": data, "commands": [], "command_skills": [], "agy_entries": []}
    if isinstance(data, dict):
        state = {}
        for key in ("skills", "commands", "command_skills"):
            value = data.get(key, [])
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise ValueError(f"外部 skill 状态格式错误：{path}")
            state[key] = value
        agy_entries = data.get("agy_entries", [])
        if not isinstance(agy_entries, list) or any(not isinstance(item, dict) for item in agy_entries):
            raise ValueError(f"外部 skill 状态格式错误：{path}")
        state["agy_entries"] = agy_entries
        return state
    raise ValueError(f"外部 skill 状态格式错误：{path}")


def _build_agy_entries(skills):
    """生成 Antigravity（agy）官方 .agents/skills.json 外部 skill 声明条目。"""
    grouped = {}
    for skill in skills:
        resolved = Path(skill["path"]).resolve()
        parent = str(resolved.parent)
        names = grouped.setdefault(parent, [])
        if resolved.name not in names:
            names.append(resolved.name)
    return [{"path": parent, "include_only": names} for parent, names in grouped.items()]


def _load_agy_skills_manifest(path):
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Antigravity skills 配置不是普通文件或为符号链接：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise ValueError(f"Antigravity skills 配置格式错误：{path}（{error}）") from error
    if not isinstance(data, dict):
        raise ValueError(f"Antigravity skills 配置必须是 JSON 对象：{path}")
    if "entries" in data and not isinstance(data["entries"], list):
        raise ValueError(f"Antigravity skills 配置的 entries 必须是数组：{path}")
    return data


def _cleanup_legacy_agy_manifest(project, previous_entries):
    """清理旧版本在 .agents/skills.json 中写入的受管条目，保留用户自定义条目。"""
    if not previous_entries:
        return
    manifest_path = project / AGY_SKILLS_MANIFEST
    existing = _load_agy_skills_manifest(manifest_path)
    if existing is None:
        return
    data = dict(existing)
    kept = [entry for entry in data.get("entries", []) if entry not in previous_entries]
    if kept:
        data["entries"] = kept
        _write_if_changed(manifest_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    else:
        data.pop("entries", None)
        if data:
            _write_if_changed(manifest_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        elif manifest_path.exists():
            manifest_path.unlink()


def _extract_frontmatter(content):
    text = content.lstrip("\ufeff")
    frontmatter = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, flags=re.S)
    if not frontmatter:
        return [], text
    return frontmatter.group(1).splitlines(), text[frontmatter.end():]


def _strip_yaml_quotes(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1].strip()
    return value


def parse_skill_frontmatter_name(content):
    """从 SKILL.md 的 YAML frontmatter 提取 name 字段，未设置时返回空字符串。"""
    meta_lines, _ = _extract_frontmatter(content)
    for line in meta_lines:
        match = re.match(r"^name\s*:\s*(.*)$", line)
        if not match:
            continue
        value = match.group(1).strip()
        if value in {">", "|", ">-", "|-"}:
            return ""
        return _strip_yaml_quotes(value)
    return ""


def parse_skill_summary(content, fallback_name=""):
    """从 SKILL.md 提取简短描述，优先取 YAML frontmatter 的 description。"""
    meta_lines, body = _extract_frontmatter(content)
    for index, line in enumerate(meta_lines):
        match = re.match(r"^description\s*:\s*(.*)$", line)
        if not match:
            continue
        value = match.group(1).strip()
        if value in {">", "|", ">-", "|-"}:
            parts = []
            for extra in meta_lines[index + 1:]:
                if extra.startswith((" ", "\t")):
                    parts.append(extra.strip())
                elif not extra.strip():
                    continue
                else:
                    break
            value = " ".join(part for part in parts if part).strip()
        else:
            value = _strip_yaml_quotes(value)
        if value:
            return value[:240]
    for line in body.splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:240]
    return fallback_name


def _needs_command_skill_alias(skill):
    cmd = skill.get("cmd")
    if not cmd:
        return False
    effective = (skill.get("frontmatter_name") or skill["name"]).lower()
    return cmd.lower() != skill["name"].lower() and cmd.lower() != effective


def _yaml_quote(text):
    single_line = re.sub(r"\s+", " ", text or "").strip()
    return json.dumps(single_line, ensure_ascii=False)


def render_command_markdown(skill):
    """生成 Claude Code / OpenCode 受管 slash command 文件内容。"""
    cmd = skill["cmd"]
    name = skill["name"]
    desc = skill["description"] or f"Invoke external skill {name}"
    return (
        "---\n"
        f"description: {_yaml_quote(f'/{cmd}：{desc}')}\n"
        "---\n\n"
        f"<!-- managed by AgentDevWorkSpace package.json5 (skill: {name}) -->\n\n"
        f"用户已通过前缀命令 `/{cmd}` 明确唤起外部 skill `{name}`。\n"
        f"请先读取完整说明文件 `{skill['skill_md']}`（目录：`{skill['path']}`），"
        "并严格按照其中的步骤执行以下指令：\n\n"
        f"/{cmd} $ARGUMENTS\n"
    )


def render_external_skill_wrapper_markdown(skill):
    """为 .agents/skills/<name>/SKILL.md 生成受管入口（兼容 Antigravity/Codex/OpenCode，不依赖跨工作区目录软链）。"""
    name = skill["name"]
    cmd = skill.get("cmd")
    desc = skill["description"] or f"External skill {name}"
    lines = [
        "---",
        f"name: {name}",
        f"description: {_yaml_quote(desc)}",
        "---",
        "",
        f"<!-- managed by AgentDevWorkSpace package.json5 (skill: {name}) -->",
        "",
        f"# {name}",
        "",
        f"本入口由 `agent-workspace/skills/custom/package.json5` 自动生成，指向外部自定义 skill `{name}`。",
        "",
        f"- 外部技能目录：`{skill['path']}`",
        f"- 完整说明文件：`{skill['skill_md']}`",
        "",
    ]
    if cmd:
        lines.append(
            f"当用户通过 `/{cmd}` 或 `${cmd}`（Codex CLI 仅支持 `${cmd}`）唤起，或触发本技能时："
            f"请立即读取 `{skill['skill_md']}`，将 `/{cmd}` 与 `${cmd}` 均视为等价唤起前缀，"
            "剥离该前缀后严格按该 `SKILL.md` 中的步骤执行。"
        )
    else:
        lines.append(
            f"遇到相关任务需要激活本技能时，请立即读取 `{skill['skill_md']}` 并严格按其中的步骤执行。"
        )
    return "\n".join(lines) + "\n"


def render_command_skill_markdown(skill):
    """当 cmd 与 skill 名称不同时，为 Antigravity（agy）/ Codex 生成受管别名 SKILL.md。"""
    cmd = skill["cmd"]
    name = skill["name"]
    desc = skill["description"] or f"Invoke external skill {name}"
    return (
        "---\n"
        f"name: {cmd}\n"
        f"description: {_yaml_quote(f'通过 /{cmd} 前缀命令唤起外部 skill {name}：{desc}')}\n"
        "---\n\n"
        f"<!-- managed by AgentDevWorkSpace package.json5 (skill: {name}) -->\n\n"
        f"# /{cmd}\n\n"
        f"本入口由 `agent-workspace/skills/custom/package.json5` 自动生成，将前缀命令 `/{cmd}` 绑定到外部 skill `{name}`。\n\n"
        f"仅当用户通过 `/{cmd}` 或 `${cmd}`（Codex CLI 中自定义 skill 仅支持 `${cmd}` 前缀）唤起时激活：请立即读取 `{skill['skill_md']}`（目录：`{skill['path']}`），"
        f"将用户输入中的 `/{cmd}` 或 `${cmd}` 前缀均视为目标技能的等价唤起前缀，剥离该前缀后严格按该 `SKILL.md` 的流程执行。\n"
    )


def _parse_package_entry(entry, index):
    if isinstance(entry, str):
        if not entry.strip():
            raise ValueError(f"package.json5 第 {index} 项必须是非空字符串路径或包含 dir 的对象")
        return entry.strip(), None, None
    if isinstance(entry, dict):
        unknown = sorted(set(entry.keys()) - ALLOWED_ENTRY_KEYS)
        if unknown:
            raise ValueError(
                f"package.json5 第 {index} 项包含不支持的字段：{', '.join(unknown)}（仅支持 dir、cmd、desc）"
            )
        raw_dir = entry.get("dir")
        if not isinstance(raw_dir, str) or not raw_dir.strip():
            raise ValueError(f"package.json5 第 {index} 项缺少有效的非空字符串字段 dir")
        raw_path = raw_dir.strip()
        cmd = None
        if "cmd" in entry and entry["cmd"] is not None:
            raw_cmd = entry["cmd"]
            if not isinstance(raw_cmd, str) or not raw_cmd.strip():
                raise ValueError(f"package.json5 第 {index} 项的 cmd 必须是非空字符串")
            cmd = raw_cmd.strip()
            if "\x00" in cmd:
                raise ValueError(f"package.json5 第 {index} 项的 cmd 包含非法字符")
            if cmd.startswith("/"):
                raise ValueError(
                    f"package.json5 第 {index} 项的 cmd 不能包含前导 /，请直接填写命令名（如 auto-dev）：{cmd!r}"
                )
            if not CMD_PATTERN.match(cmd):
                raise ValueError(
                    f"package.json5 第 {index} 项的 cmd 格式无效（仅允许字母、数字、-、_，长度 1-64 且以字母或数字开头）：{cmd!r}"
                )
        desc = None
        if "desc" in entry and entry["desc"] is not None:
            raw_desc = entry["desc"]
            if not isinstance(raw_desc, str) or not raw_desc.strip():
                raise ValueError(f"package.json5 第 {index} 项的 desc 必须是非空字符串")
            if "\x00" in raw_desc:
                raise ValueError(f"package.json5 第 {index} 项的 desc 包含非法字符")
            desc = re.sub(r"\s+", " ", raw_desc).strip()
        return raw_path, cmd, desc
    raise ValueError(f"package.json5 第 {index} 项必须是非空字符串路径或包含 dir 的对象")


def resolve_external_skills(project):
    """读取并严格校验 agent-workspace/skills/custom/package.json5。"""
    import json5

    project = Path(project).absolute().resolve()
    ws = project / "agent-workspace"
    package = ws / "skills/custom/package.json5"
    if not package.exists() and not package.is_symlink():
        return []
    if package.is_symlink() and not package.exists():
        raise ValueError(f"package.json5 是失效的符号链接：{package}")
    if not package.is_file():
        raise ValueError(f"package.json5 不是文件：{package}")
    try:
        raw_text = package.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"无法读取 package.json5：{error}") from error
    if not raw_text.strip():
        raise ValueError("package.json5 不能为空，必须是 JSON 数组")
    try:
        entries = json5.loads(raw_text)
    except ValueError as error:
        raise ValueError(f"package.json5 JSON5 格式错误：{error}") from error
    if not isinstance(entries, list):
        raise ValueError("package.json5 顶层必须是 JSON 数组")

    skills = []
    seen = {}
    seen_cmds = {}
    for index, entry in enumerate(entries, 1):
        raw_path, cmd, desc = _parse_package_entry(entry, index)
        if "\x00" in raw_path:
            raise ValueError(f"package.json5 第 {index} 项包含非法字符")
        expanded = Path(raw_path).expanduser()
        candidate = expanded if expanded.is_absolute() else (project / expanded)
        normalized = Path(os.path.normpath(str(candidate)))
        if not candidate.exists():
            raise ValueError(f"外部 skill 路径不存在：{raw_path}（解析为 {normalized}）")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as error:
            raise ValueError(f"无法解析外部 skill 路径：{raw_path}（{error}）") from error
        if not resolved.is_dir():
            raise ValueError(f"外部 skill 路径不是目录（请填写包含 SKILL.md 的目录路径）：{raw_path}（解析为 {resolved}）")
        skill_md = resolved / "SKILL.md"
        if not skill_md.is_file():
            raise ValueError(f"外部 skill 目录缺少 SKILL.md：{raw_path}（{resolved}）")
        try:
            content = skill_md.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as error:
            raise ValueError(f"无法读取外部 skill 的 SKILL.md：{skill_md}（{error}）") from error
        if not content.strip():
            raise ValueError(f"外部 skill 的 SKILL.md 内容为空：{skill_md}")
        name = normalized.name or resolved.name
        if not name or name in {".", ".."} or "/" in name or "\\" in name or name.startswith("."):
            raise ValueError(f"外部 skill 目录名无效：{raw_path}（名称 {name!r}）")
        if name in seen:
            raise ValueError(f"外部 skill 重名冲突：{name}（{seen[name]} 与 {raw_path}）")
        local_custom = ws / "skills/custom" / name
        if local_custom.exists() or local_custom.is_symlink():
            raise ValueError(
                f"外部 skill 与本地 custom skill 重名冲突：{name}（agent-workspace/skills/custom/{name} 与 {raw_path}）"
            )
        if cmd is not None:
            cmd_key = cmd.lower()
            if cmd_key in seen_cmds:
                raise ValueError(f"外部 skill 前缀命令 cmd 重复冲突：/{cmd}（与 /{seen_cmds[cmd_key]} 冲突）")
            seen_cmds[cmd_key] = cmd
        seen[name] = raw_path
        skills.append({
            "name": name,
            "entry": raw_path,
            "cmd": cmd,
            "desc": desc,
            "frontmatter_name": parse_skill_frontmatter_name(content),
            "path": str(resolved),
            "skill_md": str(skill_md),
            "description": desc or parse_skill_summary(content, name),
        })

    # 校验需要生成别名 skill 目录的 cmd 不与其他外部/本地/通用 skill 名称冲突。
    skill_names_lower = {skill["name"].lower(): skill["name"] for skill in skills}
    for skill in skills:
        if not _needs_command_skill_alias(skill):
            continue
        cmd = skill["cmd"]
        cmd_key = cmd.lower()
        if cmd_key in skill_names_lower:
            raise ValueError(
                f"外部 skill 前缀命令 cmd 与其他外部 skill 重名冲突：/{cmd}（与 {skill_names_lower[cmd_key]} 冲突）"
            )
        local_custom_cmd = ws / "skills/custom" / cmd
        if local_custom_cmd.exists() or local_custom_cmd.is_symlink():
            raise ValueError(
                f"外部 skill 前缀命令 cmd 与本地 custom skill 重名冲突：/{cmd}（agent-workspace/skills/custom/{cmd}）"
            )
        common_cmd = ws / "skills/common" / cmd
        if common_cmd.exists() or common_cmd.is_symlink():
            raise ValueError(
                f"外部 skill 前缀命令 cmd 与通用 skill 重名冲突：/{cmd}（agent-workspace/skills/common/{cmd}）"
            )

    return skills


def _is_replaceable_target(target, source_resolved, managed):
    key = str(target)
    if not target.exists() and not target.is_symlink():
        return True
    if target.is_symlink():
        if managed.get(key) == "symlink":
            return True
        try:
            link_text = str(target.readlink())
        except OSError:
            return False
        if "agent-workspace" in link_text:
            return True
        try:
            return target.exists() and target.resolve() == source_resolved
        except OSError:
            return False
    return managed.get(key) == fingerprint(target)


def _is_replaceable_managed_file(target, managed):
    key = str(target)
    if not target.exists() and not target.is_symlink():
        return True
    if target.is_symlink() or not target.is_file():
        return False
    return managed.get(key) == fingerprint(target)


def _is_replaceable_managed_dir(target, managed):
    key = str(target)
    if not target.exists() and not target.is_symlink():
        return True
    if target.is_symlink():
        return managed.get(key) == "symlink"
    if not target.is_dir():
        return False
    return managed.get(key) == fingerprint(target)


def check_mount_conflicts(project, skills, managed):
    project = Path(project).absolute().resolve()
    for skill in skills:
        source_resolved = Path(skill["path"]).resolve()
        for directory in SKILL_DIRS:
            target = project / directory / skill["name"]
            if not _is_replaceable_target(target, source_resolved, managed):
                kind = "符号链接" if target.is_symlink() else "文件或目录"
                raise ValueError(
                    f"目标路径已存在未受管{kind}，无法装载外部 skill {skill['name']}：{target.relative_to(project)}"
                )
        cmd = skill.get("cmd")
        if cmd:
            opencode_target = project / OPENCODE_COMMAND_DIR / f"{cmd}.md"
            if not _is_replaceable_managed_file(opencode_target, managed):
                kind = "符号链接" if opencode_target.is_symlink() else "文件或目录"
                raise ValueError(
                    f"目标路径已存在未受管{kind}，无法注册前缀命令 /{cmd}：{opencode_target.relative_to(project)}"
                )
            if _needs_command_skill_alias(skill):
                claude_target = project / CLAUDE_COMMAND_DIR / f"{cmd}.md"
                if not _is_replaceable_managed_file(claude_target, managed):
                    kind = "符号链接" if claude_target.is_symlink() else "文件或目录"
                    raise ValueError(
                        f"目标路径已存在未受管{kind}，无法注册前缀命令 /{cmd}：{claude_target.relative_to(project)}"
                    )
                alias_target = project / ".agents/skills" / cmd
                if not _is_replaceable_managed_dir(alias_target, managed):
                    kind = "符号链接" if alias_target.is_symlink() else "文件或目录"
                    raise ValueError(
                        f"目标路径已存在未受管{kind}，无法注册前缀命令 /{cmd}：{alias_target.relative_to(project)}"
                    )


def check_external_skills(project):
    """只读校验 package.json5、外部 skill 目录及目标挂载位冲突。"""
    project = Path(project).absolute().resolve()
    env = project / "agent-workspace/.agent/env"
    skills = resolve_external_skills(project)
    managed = _load_managed_links(env)
    check_mount_conflicts(project, skills, managed)
    return skills


def _mount_target(target, source, managed, *, relative=False):
    key = str(target)
    link_value = os.path.relpath(source, target.parent) if relative else str(source)
    if target.is_symlink():
        try:
            if str(target.readlink()) == link_value:
                managed[key] = "symlink"
                return
        except OSError:
            pass
        target.unlink()
    elif target.exists():
        shutil.rmtree(target) if target.is_dir() else target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.symlink_to(link_value, target_is_directory=source.is_dir())
        managed[key] = "symlink"
    except OSError:
        shutil.copytree(source, target) if source.is_dir() else shutil.copy2(source, target)
        managed[key] = fingerprint(target)


def _write_managed_file(target, text, managed):
    key = str(target)
    _write_if_changed(target, text)
    managed[key] = fingerprint(target)


def _write_managed_skill_dir(target, text, managed):
    key = str(target)
    if target.is_symlink():
        target.unlink()
    elif target.is_dir():
        extra = [child for child in target.iterdir() if child.name != "SKILL.md"]
        if extra:
            shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)
    _write_if_changed(target / "SKILL.md", text)
    managed[key] = fingerprint(target)


def _remove_managed_target(target, managed):
    key = str(target)
    if target.is_symlink():
        if managed.get(key) == "symlink":
            target.unlink()
            managed.pop(key, None)
    elif target.exists():
        if managed.get(key) == fingerprint(target):
            shutil.rmtree(target) if target.is_dir() else target.unlink()
            managed.pop(key, None)
    else:
        managed.pop(key, None)


def _is_same_target(path, others):
    if not path.exists() and not path.is_symlink():
        return False
    for other in others:
        if path == other:
            return True
        try:
            if (other.exists() or other.is_symlink()) and os.path.samefile(path, other):
                return True
        except OSError:
            continue
    return False


def sync_external_skills(project):
    """校验并同步外部 skill 到客户端目录，注册 /<cmd> 前缀命令并清理或恢复已移除项。"""
    project = Path(project).absolute().resolve()
    ws = project / "agent-workspace"
    env = ws / ".agent/env"
    skills = resolve_external_skills(project)
    managed = _load_managed_links(env)
    previous = _load_external_state(env)
    check_mount_conflicts(project, skills, managed)

    if not skills and not (
        previous["skills"] or previous["commands"] or previous["command_skills"] or previous["agy_entries"]
    ):
        return []

    current_names = {skill["name"] for skill in skills}
    current_cmds = [skill["cmd"] for skill in skills if skill.get("cmd")]
    current_cmds_set = set(current_cmds)
    current_cmd_skills = [skill["cmd"] for skill in skills if _needs_command_skill_alias(skill)]
    current_cmd_skills_set = set(current_cmd_skills)

    active_agent_skill_targets = [project / ".agents/skills" / n for n in current_names] + [
        project / ".agents/skills" / c for c in current_cmd_skills
    ]
    active_command_targets = {
        CLAUDE_COMMAND_DIR: [project / CLAUDE_COMMAND_DIR / f"{c}.md" for c in current_cmd_skills],
        OPENCODE_COMMAND_DIR: [project / OPENCODE_COMMAND_DIR / f"{c}.md" for c in current_cmds],
    }

    for skill in skills:
        source = Path(skill["path"])
        _mount_target(project / CLAUDE_SKILL_DIR / skill["name"], source, managed, relative=False)
        # .agents/skills/<name>/ 使用工作区内真实受管目录，避免 Antigravity（agy）跳过跨工作区软链，
        # 同时在 agy/Codex/OpenCode 菜单中直接展示 desc 并兼容外部 SKILL.md frontmatter。
        _write_managed_skill_dir(
            project / AGENT_SKILL_DIR / skill["name"],
            render_external_skill_wrapper_markdown(skill),
            managed,
        )
        cmd = skill.get("cmd")
        if cmd:
            cmd_content = render_command_markdown(skill)
            _write_managed_file(project / OPENCODE_COMMAND_DIR / f"{cmd}.md", cmd_content, managed)
            if _needs_command_skill_alias(skill):
                # Claude Code 已自动将 .claude/skills/<name>/SKILL.md 暴露为 /<name>，
                # 仅当 cmd 与 skill 名称不同时写入 .claude/commands/<cmd>.md，避免重复显示两个同名命令。
                _write_managed_file(project / CLAUDE_COMMAND_DIR / f"{cmd}.md", cmd_content, managed)
                _write_managed_skill_dir(
                    project / AGENT_SKILL_DIR / cmd,
                    render_command_skill_markdown(skill),
                    managed,
                )

    for name in previous["skills"]:
        if name in current_names:
            continue
        local_custom = ws / "skills/custom" / name
        common_skill = ws / "skills/common" / name
        restore = local_custom if local_custom.is_dir() else (common_skill if common_skill.is_dir() else None)
        for directory in SKILL_DIRS:
            target = project / directory / name
            if directory == ".agents/skills" and _is_same_target(target, active_agent_skill_targets):
                continue
            if restore is not None:
                if _is_replaceable_target(target, restore.resolve(), managed):
                    _mount_target(target, restore, managed, relative=True)
            else:
                _remove_managed_target(target, managed)

    # 清理已移除的命令文件，以及旧版本为同名 skill 冗余写入的受管 .claude/commands/<cmd>.md。
    cleanup_cmds = list(dict.fromkeys([*previous["commands"], *current_cmds]))
    for cmd in cleanup_cmds:
        if cmd not in current_cmds_set:
            target = project / OPENCODE_COMMAND_DIR / f"{cmd}.md"
            if _is_same_target(target, active_command_targets[OPENCODE_COMMAND_DIR]):
                managed.pop(str(target), None)
            else:
                _remove_managed_target(target, managed)
        if cmd not in current_cmd_skills_set:
            target = project / CLAUDE_COMMAND_DIR / f"{cmd}.md"
            if _is_same_target(target, active_command_targets[CLAUDE_COMMAND_DIR]):
                managed.pop(str(target), None)
            else:
                _remove_managed_target(target, managed)

    for cmd in previous["command_skills"]:
        if cmd in current_cmd_skills_set or cmd in current_names:
            continue
        target = project / ".agents/skills" / cmd
        if _is_same_target(target, active_agent_skill_targets):
            managed.pop(str(target), None)
            continue
        _remove_managed_target(target, managed)

    _cleanup_legacy_agy_manifest(project, previous["agy_entries"])

    _write_if_changed(env / "managed-links.json", json.dumps(managed, indent=2, ensure_ascii=False) + "\n")
    _write_if_changed(
        env / "external-skills.json",
        json.dumps(
            {
                "skills": [skill["name"] for skill in skills],
                "commands": current_cmds,
                "command_skills": current_cmd_skills,
            },
            indent=2,
            ensure_ascii=False,
        ) + "\n",
    )
    return skills


def format_context(skills, client=None):
    """生成注入到 SessionStart additionalContext 的外部 skill 列表。"""
    if not skills:
        return ""
    has_cmd = any(skill.get("cmd") for skill in skills)
    if has_cmd:
        if client == "codex":
            header = (
                "以下外部自定义 skill 已根据 `agent-workspace/skills/custom/package.json5` 自动装载"
                "（并同步至 `.agents/skills/`）。注意：Codex CLI（>= 0.117.0）已移除自定义 `/` 命令，`/` 仅保留内置命令，"
                "用户需通过 `$<cmd>`（或 `/skills`）唤起外部 skill。"
                "当用户输入以 `$<cmd>` 或 `/<cmd>` 开头时，必须将其视为等价唤起前缀（即使目标 `SKILL.md` 仅写明 `/<cmd>` 门禁），"
                "先读取对应 `SKILL.md`，剥离 `$<cmd>` / `/<cmd>` 前缀后严格按其中指令执行；"
                "遇到其他相关任务时同样先读取对应 `SKILL.md`："
            )
        else:
            header = (
                "以下外部自定义 skill 已根据 `agent-workspace/skills/custom/package.json5` 自动装载"
                "（并同步至 `.claude/skills/` 与 `.agents/skills/`，前缀命令已注册至 `.claude/commands/`、"
                "`.opencode/commands/` 与 `.agents/skills/`）。"
                "当用户输入以已注册的前缀命令 `/<cmd>` 或 `$<cmd>` 开头时，均视为等价唤起前缀，必须先读取对应 `SKILL.md` 并严格按其中指令执行；"
                "遇到其他相关任务时同样先读取对应 `SKILL.md`："
            )
    else:
        header = (
            "以下外部自定义 skill 已根据 `agent-workspace/skills/custom/package.json5` 自动装载"
            "（并同步至 `.claude/skills/` 与 `.agents/skills/`）。遇到相关任务时，请先读取对应 `SKILL.md` 并遵循其中的指令："
        )
    lines = [header, ""]
    for skill in skills:
        desc = skill["description"]
        suffix = f"：{desc}" if desc and desc != skill["name"] else ""
        cmd = skill.get("cmd")
        if cmd:
            cmd_prefix = f"`${cmd}`（等价于 `/{cmd}`）→ " if client == "codex" else f"`/{cmd}` → "
        else:
            cmd_prefix = ""
        lines.append(f"- {cmd_prefix}`{skill['name']}`（`{skill['skill_md']}`）{suffix}")
    return "\n".join(lines)


def welcome_command_rows(project, client=None):
    """返回欢迎语表格中展示的扩展命令三列行：(快捷命令, 用途, 示例)；读取异常时静默返回空列表。"""
    try:
        skills = resolve_external_skills(project)
    except Exception:  # noqa: BLE001  欢迎语不因外部配置异常而中断
        return []
    prefix = "$" if client == "codex" else "/"
    rows = []
    for skill in skills:
        cmd = skill.get("cmd")
        if not cmd:
            continue
        purpose = skill.get("desc")
        if not purpose:
            summary = re.sub(r"\s+", " ", skill.get("description") or "").strip()
            purpose = (summary[:24].rstrip() + "…") if len(summary) > 24 else (summary or f"外部 skill {skill['name']}")
        rows.append([f"{prefix}{cmd}", purpose, f"{prefix}{cmd} <指令>"])
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="只读校验外部 skill 配置与目标冲突")
    group.add_argument("--sync", action="store_true", help="校验并同步外部 skill 到客户端目录")
    args = parser.parse_args(argv)
    if args.sync:
        skills = sync_external_skills(args.project)
    else:
        skills = check_external_skills(args.project)
    print(json.dumps(skills, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
