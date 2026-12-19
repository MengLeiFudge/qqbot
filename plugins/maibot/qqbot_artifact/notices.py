from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

from .models import ArtifactRequestError


def find_repository(path: Path) -> Path | None:
    # .git 也可能是 worktree 或子模块的指针文件。
    for parent in path.parents:
        if (parent / '.git').exists():
            return parent
    return None


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    try:
        result = subprocess.run(
            ['git', '--no-pager', '-C', str(root), *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=True, env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
        return result.stdout.decode('utf-8').strip()
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise ArtifactRequestError('无法读取产物仓库的 Git 信息，请检查仓库或提供自定义说明。') from exc


def latest_notice(root: Path) -> str:
    branch = _git(root, 'branch', '--show-current')
    output = _git(root, 'log', '-1', '--no-show-signature', '--encoding=UTF-8', '--pretty=format:%H%x00%s%x00%b')
    parts = output.split('\0', 2)
    if len(parts) != 3 or not re.fullmatch('[a-f0-9]{40,64}', parts[0]):
        raise ArtifactRequestError('Git 提交信息格式异常，请检查仓库或提供自定义说明。')
    commit, subject, body = parts
    lines = [f'{branch} {commit[:7]}'.strip()]
    if subject.strip():
        lines.append(subject.strip())
    changes = [re.sub(r'^(?:[-*]\s*|\d+[.)、]\s*)', '', line.strip()).strip() for line in body.splitlines()]
    lines.extend(f'{i}.{change}' for i, change in enumerate(filter(None, changes), 1))
    return '\n'.join(lines)
