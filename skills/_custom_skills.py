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
PACKAGE_RELATIVE = Path("agent-workspace/skills/custom/package.json5")
DEFAULT_PACKAGE_JSON5 = (
    "// 外部自定义 skill 路径清单（JSON 数组）。\n"
    "// 每项为单个外部 skill 目录路径（目录内必须包含 SKILL.md），支持绝对路径、~/ 路径或相对项目根目录的路径。\n"
    "// 启动 Agent 时自动按此清单装载外部 skill；加载失败、与数组内或 skills/custom/<name> 重名时报错，允许覆盖 skills/common/<name>。\n"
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
        return []
    data = json.loads(path.read_text(encoding="utf-8") or "[]")
    if not isinstance(data, list) or any(not isinstance(item, str) for item in data):
        raise ValueError(f"外部 skill 状态格式错误：{path}")
    return data


def parse_skill_summary(content, fallback_name=""):
    """从 SKILL.md 提取简短描述，优先取 YAML frontmatter 的 description。"""
    text = content.lstrip("\ufeff")
    frontmatter = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, flags=re.S)
    body = text
    if frontmatter:
        meta = frontmatter.group(1)
        body = text[frontmatter.end():]
        lines = meta.splitlines()
        for index, line in enumerate(lines):
            match = re.match(r"^description\s*:\s*(.*)$", line)
            if not match:
                continue
            value = match.group(1).strip()
            if value in {">", "|", ">-", "|-"}:
                parts = []
                for extra in lines[index + 1:]:
                    if extra.startswith((" ", "\t")):
                        parts.append(extra.strip())
                    elif not extra.strip():
                        continue
                    else:
                        break
                value = " ".join(part for part in parts if part).strip()
            elif len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1].strip()
            if value:
                return value[:240]
    for line in body.splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:240]
    return fallback_name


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
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"package.json5 第 {index} 项必须是非空字符串路径")
        raw_path = entry.strip()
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
        seen[name] = raw_path
        skills.append({
            "name": name,
            "entry": raw_path,
            "path": str(resolved),
            "skill_md": str(skill_md),
            "description": parse_skill_summary(content, name),
        })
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


def sync_external_skills(project):
    """校验并同步外部 skill 到 .claude/skills/ 与 .agents/skills/，同时清理或恢复已移除项。"""
    project = Path(project).absolute().resolve()
    ws = project / "agent-workspace"
    env = ws / ".agent/env"
    skills = resolve_external_skills(project)
    managed = _load_managed_links(env)
    previous = _load_external_state(env)
    check_mount_conflicts(project, skills, managed)

    if not skills and not previous:
        return []

    current_names = {skill["name"] for skill in skills}
    for skill in skills:
        source = Path(skill["path"])
        for directory in SKILL_DIRS:
            _mount_target(project / directory / skill["name"], source, managed, relative=False)

    for name in previous:
        if name in current_names:
            continue
        local_custom = ws / "skills/custom" / name
        common_skill = ws / "skills/common" / name
        restore = local_custom if local_custom.is_dir() else (common_skill if common_skill.is_dir() else None)
        for directory in SKILL_DIRS:
            target = project / directory / name
            if restore is not None:
                if _is_replaceable_target(target, restore.resolve(), managed):
                    _mount_target(target, restore, managed, relative=True)
            else:
                _remove_managed_target(target, managed)

    _write_if_changed(env / "managed-links.json", json.dumps(managed, indent=2, ensure_ascii=False) + "\n")
    _write_if_changed(
        env / "external-skills.json",
        json.dumps([skill["name"] for skill in skills], indent=2, ensure_ascii=False) + "\n",
    )
    return skills


def format_context(skills):
    """生成注入到 SessionStart additionalContext 的外部 skill 列表。"""
    if not skills:
        return ""
    lines = [
        "以下外部自定义 skill 已根据 `agent-workspace/skills/custom/package.json5` 自动装载"
        "（并同步至 `.claude/skills/` 与 `.agents/skills/`）。遇到相关任务时，请先读取对应 `SKILL.md` 并遵循其中的指令：",
        "",
    ]
    for skill in skills:
        desc = skill["description"]
        suffix = f"：{desc}" if desc and desc != skill["name"] else ""
        lines.append(f"- `{skill['name']}`（`{skill['skill_md']}`）{suffix}")
    return "\n".join(lines)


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
