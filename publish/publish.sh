#!/bin/sh
# 用法：sh publish/publish.sh "<提交信息>" [MAJOR.MINOR.PATCH] [--msg "<10字以内说明>"]
# 发布主仓库：默认补丁号 +1；指定版本时使用该三段版本；自动填充 publish/msg（10 字以内）。只提交并推送当前仓库。
# 提交失败恢复版本与 msg 文件；推送失败保留已完成的提交并返回非零，便于重试。
set -e
unset GIT_DIR GIT_WORK_TREE
usage() {
  echo "用法：sh $0 \"<提交信息>\" [MAJOR.MINOR.PATCH] [--msg \"<10字以内说明>\"]" >&2
  exit 1
}
msg=
target_version=
release_msg_arg=
has_release_msg=
pos=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --msg)
      [ "$#" -ge 2 ] || usage
      release_msg_arg=$2
      has_release_msg=1
      shift 2 ;;
    --msg=*)
      release_msg_arg=${1#--msg=}
      has_release_msg=1
      shift ;;
    *)
      pos=$((pos + 1))
      if [ "$pos" -eq 1 ]; then
        msg=$1
      elif [ "$pos" -eq 2 ]; then
        target_version=$1
      else
        usage
      fi
      shift ;;
  esac
done
if [ "$pos" -lt 1 ] || [ -z "$msg" ]; then
  usage
fi
root=$(CDPATH= cd "$(dirname "$0")/.." && pwd -P)
lfile="$root/publish/version"
mfile="$root/publish/msg"
work=$(mktemp -d) || exit 1
trap 'rm -rf "$work"' EXIT
printf '%s\n' "$msg" > "$work/message"
sh "$root/skills/git-commit/commit-msg" "$work/message"
py="$root/agent-workspace/.agent/env/venv/bin/python"
[ ! -f "$root/agent-workspace/.agent/env/python-path" ] || py=$(cat "$root/agent-workspace/.agent/env/python-path")
[ -x "$py" ] || py=python3
"$py" - "$root" "$work" "$target_version" "$msg" "$release_msg_arg" "$has_release_msg" <<'PYVERSION' || exit 1
from pathlib import Path
import sys
root, work = Path(sys.argv[1]), Path(sys.argv[2])
target_ver, commit_msg, explicit_msg, has_explicit = sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6]
sys.path.insert(0, str(root / 'skills'))
from _version import (
    read_version_file,
    parse_version,
    next_patch,
    format_version,
    extract_publish_msg,
    validate_publish_msg,
)
try:
    file = root / 'publish/version'
    old = read_version_file(file) if file.is_file() else (0, 0, 0)
    new = parse_version(target_ver) if target_ver else next_patch(old)
    pub_msg = validate_publish_msg(explicit_msg) if has_explicit else extract_publish_msg(commit_msg)
    (work / 'old').write_text(format_version(old), encoding='utf-8')
    (work / 'new').write_text(format_version(new), encoding='utf-8')
    (work / 'msg').write_text(pub_msg, encoding='utf-8')
except (OSError, ValueError) as error:
    sys.exit(str(error))
PYVERSION
old=$(cat "$work/old")
new=$(cat "$work/new")
release_msg=$(cat "$work/msg")
existed=
if [ -f "$lfile" ]; then existed=1; cp "$lfile" "$work/previous-version"; fi
msg_existed=
if [ -f "$mfile" ]; then msg_existed=1; cp "$mfile" "$work/previous-msg"; fi
mkdir -p "$(dirname "$lfile")"
printf '%s\n' "$new" > "$lfile"
printf '%s\n' "$release_msg" > "$mfile"
restore() {
  if [ -n "$existed" ]; then
    cp "$work/previous-version" "$lfile"
    git -C "$root" add publish/version
  else
    git -C "$root" rm -q --cached --ignore-unmatch publish/version
    rm -f "$lfile"
  fi
  if [ -n "$msg_existed" ]; then
    cp "$work/previous-msg" "$mfile"
    git -C "$root" add publish/msg
  else
    git -C "$root" rm -q --cached --ignore-unmatch publish/msg
    rm -f "$mfile"
  fi
}
if ! git -C "$root" add -A; then
  restore
  echo "暂存失败，版本号已恢复为 ${old}" >&2
  exit 1
fi
if ! git -C "$root" commit -q -m "$msg"; then
  restore
  echo "提交失败，版本号已恢复为 $old" >&2
  exit 1
fi
hash=$(git -C "$root" rev-parse --short HEAD)
git -C "$root" push -q origin HEAD || {
  echo "推送失败（已提交 ${hash}），请重试 git push origin HEAD" >&2
  exit 1
}
echo "已发布：AgentDevWorkSpace ${hash}，version ${old} → ${new}（${release_msg}）"
