"""只读 Git 状态读取。

约束：这里只允许 rev-parse / branch / status / log 四类查询，绝不调用
checkout、reset、clean、pull、push、commit、stash 等写操作。
统一入口加 --no-optional-locks 并设置 GIT_OPTIONAL_LOCKS=0：即使只是读取状态，
Git 也不会刷新或改写 .git/index（索引文件的 mtime 缓存刷新也算磁盘写入）。
任何失败都收敛为返回值中的 error，不向上抛，避免一个仓库拖垮整个面板。
"""

from __future__ import annotations

import os
import subprocess
import time
from typing import Any

# Windows 下避免弹出控制台窗口
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class GitError(RuntimeError):
    pass


def _run(repo_path: str, args: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
    if not os.path.isdir(repo_path):
        raise GitError(f"目录不存在：{repo_path}")
    cmd = ["git", "--no-optional-locks", "-C", repo_path, "-c", "core.quotepath=false", *args]
    env = os.environ.copy()
    # 双保险：--no-optional-locks 覆盖 index 刷新，环境变量覆盖同一进程内的子命令。
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
            env=env,
        )
    except FileNotFoundError as exc:
        raise GitError("未找到 git 命令，请确认 Git 已安装并在 PATH 中。") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {args[0]} 超时（{timeout:.0f}s）。") from exc
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _ok(repo_path: str, args: list[str], timeout: float = 8.0) -> str:
    code, out, err = _run(repo_path, args, timeout)
    if code != 0:
        detail = err or out or f"exit {code}"
        raise GitError(detail)
    return out


def _not_repo(repo_path: str, message: str) -> dict[str, Any]:
    return {
        "path": repo_path,
        "available": False,
        "is_repo": False,
        "branch": None,
        "head": None,
        "head_short": None,
        "dirty": None,
        "change_count": None,
        "last_commit_time": None,
        "last_commit_subject": None,
        "error": message,
    }


def read_git(repo_path: str, timeout: float = 8.0) -> dict[str, Any]:
    """读取一个目录的 Git 状态；不可用时返回 available=False 的结构。"""
    if not repo_path:
        return _not_repo(repo_path or "", "未配置仓库路径")

    try:
        inside = _ok(repo_path, ["rev-parse", "--is-inside-work-tree"])
    except GitError as exc:
        return _not_repo(repo_path, str(exc))

    if inside.lower() != "true":
        return _not_repo(repo_path, "不是 Git 工作区")

    try:
        top = _ok(repo_path, ["rev-parse", "--show-toplevel"])
        branch = _ok(repo_path, ["branch", "--show-current"]) or "(detached HEAD)"
        head = _ok(repo_path, ["rev-parse", "HEAD"])
        status = _ok(repo_path, ["status", "--porcelain=v1", "--untracked-files=normal"])
        logline = _ok(
            repo_path,
            ["log", "-1", "--date=iso-strict", "--format=%H%x00%ad%x00%s"],
        )
        changes = [line for line in status.splitlines() if line.strip()]
        parts = logline.split("\x00")
        commit_hash = parts[0] if len(parts) > 0 else head
        commit_time = parts[1] if len(parts) > 1 else ""
        commit_subject = parts[2] if len(parts) > 2 else ""
        return {
            "path": repo_path,
            "available": True,
            "is_repo": True,
            "toplevel": top,
            "branch": branch,
            "head": commit_hash,
            "head_short": commit_hash[:7],
            "dirty": bool(changes),
            "change_count": len(changes),
            "changes_preview": changes[:20],
            "last_commit_time": commit_time,
            "last_commit_subject": commit_subject,
            "error": None,
        }
    except GitError as exc:
        # 空仓库（没有 HEAD）也走这里：仍然是 Git 仓库，只是还没有提交。
        return {
            "path": repo_path,
            "available": False,
            "is_repo": True,
            "branch": None,
            "head": None,
            "head_short": None,
            "dirty": None,
            "change_count": None,
            "last_commit_time": None,
            "last_commit_subject": None,
            "error": str(exc),
        }


def read_recent_commits(repo_path: str, count: int = 8, timeout: float = 8.0) -> list[str]:
    """读取最近提交，一行一条；失败返回空列表（不抛）。"""
    try:
        out = _ok(repo_path, ["log", f"-{count}", "--date=short", "--format=%h %s"], timeout)
    except GitError:
        return []
    return [line for line in out.splitlines() if line.strip()]


def read_git_cached(repo_path: str, cache: dict[str, Any], ttl: float = 5.0) -> dict[str, Any]:
    """带短 TTL 的缓存，避免总览页一次请求重复起 git 进程。"""
    now = time.monotonic()
    hit = cache.get(repo_path)
    if hit and now - hit[0] < ttl:
        return hit[1]
    data = read_git(repo_path)
    cache[repo_path] = (now, data)
    return data
