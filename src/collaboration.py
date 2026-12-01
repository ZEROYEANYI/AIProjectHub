"""协作层：修改范围、领取快照、讨论、测试复用。

设计约束：
- Hub 从不执行测试命令，只记录命令、快照摘要、环境和证据；
- 范围只阻止“另一个任务正在改同一处”，不替代 Git 合并；
- 掉线/超时不会自动释放范围；
- 旧任务 scope_policy=legacy，不强制补范围。
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import uuid
from datetime import datetime
from typing import Any

from database import now_text

DRIVE_RE = re.compile(r"^[A-Za-z]:")
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "data", "logs", "backups", "dist", "target", "bin", "obj", ".idea",
    ".vscode", ".pytest_cache", ".mypy_cache",
}
MAX_FILES = 5000
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_EXACT_FILES = 20000
MAX_EXACT_BYTES = 512 * 1024 * 1024
SCOPE_KINDS = {"file", "dir"}
SCOPE_STATES = {"active", "released", "needs_review"}
COMMENT_KINDS = {"question", "blocker", "handoff"}


class CollaborationError(Exception):
    def __init__(self, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def _clean_rel(value: str) -> str:
    raw = (value or "").strip().replace("\\", "/")
    if not raw or raw == ".":
        return "."
    if raw.startswith("/") or DRIVE_RE.match(raw):
        raise CollaborationError("invalid_scope_path", "修改范围必须是仓库内相对路径。", {"path": value})
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise CollaborationError("invalid_scope_path", "修改范围不能包含 .. 越界。", {"path": value})
        if "\x00" in part:
            raise CollaborationError("invalid_scope_path", "路径包含非法字符。", {"path": value})
        parts.append(part)
    if not parts:
        return "."
    return "/".join(parts).casefold()


def _repo_list(project: dict[str, Any]) -> list[dict[str, Any]]:
    repos = project.get("repos") or []
    if repos:
        result = []
        for repo in repos:
            path = os.path.abspath(str(repo.get("path") or ""))
            if not path:
                continue
            result.append({
                "id": str(repo.get("id") or repo.get("name") or "repo"),
                "name": str(repo.get("name") or repo.get("id") or "repo"),
                "path": path,
            })
        return result
    root = os.path.abspath(str(project.get("root") or ""))
    return [{"id": "root", "name": "项目根目录", "path": root}]


def _hash_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest_repo(repo_path: str) -> dict[str, str]:
    root = os.path.realpath(repo_path)
    files: dict[str, str] = {}
    if not os.path.isdir(root):
        return files
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                if os.path.getsize(full) > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            rel = os.path.relpath(full, root).replace("\\", "/").casefold()
            try:
                files[rel] = _hash_file(full)
            except OSError:
                continue
            count += 1
            if count >= MAX_FILES:
                return files
    return files


def _manifest_repo_exact(repo_path: str) -> tuple[dict[str, str], bool, str]:
    """完整快照：不因单文件大小跳过，任何无法确认的输入都标记不完整。"""
    root = os.path.realpath(repo_path)
    files: dict[str, str] = {}
    if not os.path.isdir(root):
        return files, False, "仓库目录不存在"
    count = 0
    total = 0
    complete = True
    reason = ""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                if os.path.islink(full):
                    complete = False
                    reason = reason or "存在符号链接，无法完整确认"
                    continue
                if not os.path.isfile(full):
                    continue
                size = os.path.getsize(full)
            except OSError:
                complete = False
                reason = reason or "存在不可读文件"
                continue
            total += size
            if total > MAX_EXACT_BYTES:
                return files, False, "跟踪输入超过快照上限"
            rel = os.path.relpath(full, root).replace("\\", "/").casefold()
            try:
                files[rel] = _hash_file(full)
            except OSError:
                complete = False
                reason = reason or "存在不可读文件"
                continue
            count += 1
            if count >= MAX_EXACT_FILES:
                return files, False, "跟踪文件数超过快照上限"
    return files, complete, reason


def _git_head(repo_path: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", repo_path, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _digest_json(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _scope_path(scope: dict[str, Any], rel: str) -> bool:
    base = scope["rel_path"]
    if base == ".":
        return True
    if rel == base:
        return True
    return scope["kind"] == "dir" and rel.startswith(base + "/")


def _overlap(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a["repo_key"] != b["repo_key"]:
        return False
    ra, rb = a["rel_path"], b["rel_path"]
    if ra == rb:
        return True
    if a["kind"] == "dir" and (rb.startswith(ra + "/") or ra == "."):
        return True
    if b["kind"] == "dir" and (ra.startswith(rb + "/") or rb == "."):
        return True
    return False


class Collaboration:
    def __init__(self, db, project_manager, tasks):
        self.db = db
        self.pm = project_manager
        self.tasks = tasks

    # ---------- scope normalization ----------
    def _repos(self, project_id: str) -> list[dict[str, Any]]:
        project = self.pm.get(project_id)
        if not project:
            raise CollaborationError("unknown_project", f"没有登记项目 {project_id}。")
        return _repo_list(project)

    def normalize_scopes(self, project_id: str, specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(specs, list) or not specs:
            raise CollaborationError("scope_required", "至少声明一个文件或目录范围。")
        repos = self._repos(project_id)
        by_id = {r["id"]: r for r in repos}
        result: list[dict[str, Any]] = []
        for spec in specs:
            if not isinstance(spec, dict):
                raise CollaborationError("invalid_scope", "范围条目必须是对象。")
            repo_id = str(spec.get("repo_id") or spec.get("repo") or "").strip()
            if not repo_id:
                if len(repos) == 1:
                    repo = repos[0]
                else:
                    raise CollaborationError(
                        "repo_required", "项目有多个仓库，必须指定 repo_id。",
                        {"repos": [{"id": r["id"], "path": r["path"]} for r in repos]},
                    )
            else:
                repo = by_id.get(repo_id)
                if not repo:
                    raise CollaborationError("unknown_repo", f"项目没有仓库 {repo_id}。", {"repo_id": repo_id})
            rel = _clean_rel(str(spec.get("path") or spec.get("rel_path") or "."))
            kind = str(spec.get("kind") or ("dir" if rel == "." else "file")).lower()
            if kind not in SCOPE_KINDS:
                raise CollaborationError("invalid_scope_kind", "kind 只能是 file 或 dir。", {"kind": kind})
            repo_real = os.path.realpath(repo["path"])
            target = os.path.realpath(os.path.join(repo_real, rel.replace("/", os.sep)))
            if rel != "." and os.path.commonpath([repo_real, target]) != repo_real:
                raise CollaborationError("invalid_scope_path", "修改范围越出仓库根目录。", {"path": rel})
            result.append({
                "repo_key": f"{project_id}:{repo['id']}",
                "repo_id": repo["id"],
                "repo_path": repo["path"],
                "worktree_path": repo["path"],
                "rel_path": rel,
                "kind": kind,
            })
        # 同一次声明内去重
        unique: dict[tuple[str, str, str], dict[str, Any]] = {}
        for item in result:
            unique[(item["repo_key"], item["rel_path"], item["kind"])] = item
        return list(unique.values())

    # ---------- conflicts ----------
    def _active_scopes(self, conn, project_id: str, exclude_task: str | None = None):
        sql = (
            "SELECT s.*, t.title AS task_title, t.status AS task_status, "
            "t.assigned_agent AS task_agent FROM task_scopes s "
            "JOIN tasks t ON t.task_id = s.task_id "
            "WHERE s.project_id = ? AND s.state = 'active' "
            "AND t.deleted_at IS NULL AND t.status NOT IN ('已完成','已取消')"
        )
        params: list[Any] = [project_id]
        if exclude_task:
            sql += " AND s.task_id <> ?"
            params.append(exclude_task)
        return [dict(r) for r in conn.execute(sql, params)]

    def check(self, project_id: str, scopes: list[dict[str, Any]], task_id: str | None = None):
        conflicts: list[dict[str, Any]] = []
        with self.db.connect() as conn:
            active = self._active_scopes(conn, project_id, task_id)
        for item in scopes:
            for current in active:
                if _overlap(item, current):
                    conflicts.append({
                        "task_id": current["task_id"],
                        "task_title": current["task_title"],
                        "status": current["task_status"],
                        "agent": current["task_agent"],
                        "repo_key": item["repo_key"],
                        "rel_path": item["rel_path"],
                        "other_rel_path": current["rel_path"],
                        "kind": item["kind"],
                        "other_kind": current["kind"],
                        "reason": "worktree_merge_risk"
                        if item["worktree_path"] != current["worktree_path"] else "scope_overlap",
                    })
        return conflicts

    def register(self, task_id: str, specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        task = self.tasks.get(task_id)
        if not task:
            raise CollaborationError("not_found", f"任务 {task_id} 不存在。")
        if task["status"] in ("已完成", "已取消"):
            raise CollaborationError("invalid_state", "已完成或已取消的任务不能登记新范围。")
        scopes = self.normalize_scopes(task["project_id"], specs)
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                active = self._active_scopes(conn, task["project_id"], task_id)
                conflicts = []
                for item in scopes:
                    for current in active:
                        if _overlap(item, current):
                            conflicts.append({
                                "task_id": current["task_id"],
                                "task_title": current["task_title"],
                                "rel_path": item["rel_path"],
                                "other_rel_path": current["rel_path"],
                            })
                if conflicts:
                    raise CollaborationError("scope_conflict", "修改范围与正在执行的任务重叠。", {"conflicts": conflicts})
                for item in scopes:
                    conn.execute(
                        "INSERT INTO task_scopes"
                        "(scope_id, task_id, project_id, repo_key, repo_path, worktree_path,"
                        " rel_path, kind, state, created_at) VALUES(?,?,?,?,?,?,?,?, 'active', ?) "
                        "ON CONFLICT(task_id, repo_key, rel_path, kind) DO UPDATE SET "
                        "state='active', released_at=NULL, release_reason=NULL, repo_path=excluded.repo_path, "
                        "worktree_path=excluded.worktree_path",
                        (f"sc-{uuid.uuid4().hex[:12]}", task_id, task["project_id"],
                         item["repo_key"], item["repo_path"], item["worktree_path"],
                         item["rel_path"], item["kind"], now_text()),
                    )
                conn.execute("UPDATE tasks SET scope_policy='required', updated_at=? WHERE task_id=?",
                             (now_text(), task_id))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return self.scopes_for_task(task_id)

    def scopes_for_task(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_scopes WHERE task_id=? AND state='active' ORDER BY created_at",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def release(self, task_id: str, reason: str) -> int:
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE task_scopes SET state='released', released_at=?, release_reason=? "
                "WHERE task_id=? AND state='active'",
                (now_text(), (reason or "人工释放")[:500], task_id),
            )
            conn.commit()
            return cur.rowcount

    def mark_needs_review(self, task_id: str, reason: str) -> int:
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE task_scopes SET state='needs_review', release_reason=? "
                "WHERE task_id=? AND state='active'",
                ((reason or "掉线待核对")[:500], task_id),
            )
            conn.commit()
            return cur.rowcount

    # ---------- claim snapshot ----------
    def capture_claim(self, task: dict[str, Any], workspace: str, instance_id: str, operation_id: str):
        scopes = self.scopes_for_task(task["task_id"])
        if not scopes:
            if task.get("scope_policy") == "required":
                raise CollaborationError("scope_required", "该任务要求先声明修改范围。")
            return None
        repos: dict[str, dict[str, Any]] = {}
        for scope in scopes:
            key = scope["repo_key"]
            if key not in repos:
                repos[key] = {
                    "path": scope["repo_path"],
                    "worktree_path": scope["worktree_path"],
                    "files": _manifest_repo(scope["repo_path"]),
                }
        baseline = {"repos": repos}
        base_commit = _git_head(scopes[0]["repo_path"]) if scopes else ""
        claim_id = f"cl-{uuid.uuid4().hex[:12]}"
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO task_claim_snapshots"
                "(claim_id, task_id, revision, operation_id, workspace, instance_id,"
                " base_commit, baseline_json, scopes_json, captured_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (claim_id, task["task_id"], int(task["revision"]), operation_id or "",
                 workspace or "", instance_id or "", base_commit,
                 json.dumps(baseline, ensure_ascii=False, separators=(",", ":")),
                 json.dumps(scopes, ensure_ascii=False, separators=(",", ":")),
                 now_text()),
            )
            conn.commit()
        return claim_id

    def latest_claim(self, task_id: str):
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_claim_snapshots WHERE task_id=? "
                "ORDER BY captured_at DESC, rowid DESC LIMIT 1", (task_id,)
            ).fetchone()
        return dict(row) if row else None

    def out_of_scope(self, task_id: str) -> list[dict[str, Any]]:
        claim = self.latest_claim(task_id)
        if not claim:
            return []
        baseline = json.loads(claim["baseline_json"] or "{}")
        scopes = json.loads(claim["scopes_json"] or "[]")
        violations: list[dict[str, Any]] = []
        for repo_key, saved in (baseline.get("repos") or {}).items():
            repo_path = saved.get("path") or ""
            before = saved.get("files") or {}
            after = _manifest_repo(repo_path)
            changed = []
            for rel, digest in after.items():
                if before.get(rel) != digest:
                    changed.append((rel, "added" if rel not in before else "modified"))
            for rel in before:
                if rel not in after:
                    changed.append((rel, "deleted"))
            for rel, change in changed:
                covered = any(
                    s.get("repo_key") == repo_key and _scope_path(s, rel)
                    for s in scopes
                )
                if not covered:
                    violations.append({"repo_key": repo_key, "path": rel, "change": change})
        return violations

    # ---------- discussions ----------
    def add_comment(self, task_id: str, body: str, kind: str, author: str,
                    related_task_id: str | None = None) -> dict[str, Any]:
        task = self.tasks.get(task_id)
        if not task:
            raise CollaborationError("not_found", f"任务 {task_id} 不存在。")
        kind = (kind or "question").strip()
        if kind not in COMMENT_KINDS:
            raise CollaborationError("invalid_comment_kind", "kind 只能是 question/blocker/handoff。")
        body = (body or "").strip()
        if not body or len(body) > 4000:
            raise CollaborationError("invalid_comment", "留言正文不能为空且不能超过 4000 字。")
        author = (author or "用户").strip()[:80] or "用户"
        if related_task_id:
            related = self.tasks.get(related_task_id)
            if not related or related["project_id"] != task["project_id"]:
                raise CollaborationError("invalid_related_task", "关联任务必须存在且属于同一项目。")
        cid = f"cm-{uuid.uuid4().hex[:12]}"
        with self.db.connect() as conn:
            stamp = now_text()
            conn.execute(
                "INSERT INTO task_comments(comment_id, task_id, project_id, author, kind,"
                " body, related_task_id, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (cid, task_id, task["project_id"], author, kind, body,
                 related_task_id or None, stamp, stamp),
            )
            conn.commit()
        return self.get_comment(cid)

    def update_comment(self, task_id: str, comment_id: str, author: str, body: str,
                       expected_updated_at: str | None = None,
                       expected_version: int | None = None) -> dict[str, Any]:
        task = self.tasks.get(task_id)
        if not task:
            raise CollaborationError("not_found", f"任务 {task_id} 不存在。")
        body = (body or "").strip()
        if not body or len(body) > 4000:
            raise CollaborationError("invalid_comment", "留言正文不能为空且不能超过 4000 字。")
        author = (author or "用户").strip()[:80] or "用户"
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_comments WHERE comment_id=? AND task_id=? AND deleted_at IS NULL",
                (comment_id, task_id),
            ).fetchone()
            if not row:
                raise CollaborationError("not_found", "留言不存在。")
            if row["author"] != author:
                raise CollaborationError("comment_forbidden", "只能编辑自己发表的留言；Agent 原文不会被覆盖。")
            if expected_version is not None and int(row["version"] or 1) != int(expected_version):
                raise CollaborationError(
                    "comment_conflict",
                    "留言已被其他窗口更新，请保留当前输入后刷新再试。",
                    {"current_version": int(row["version"] or 1),
                     "current_updated_at": row["updated_at"] or row["created_at"]},
                )
            if expected_updated_at and str(row["updated_at"] or row["created_at"]) != str(expected_updated_at):
                raise CollaborationError(
                    "comment_conflict",
                    "留言已被其他窗口更新，请保留当前输入后刷新再试。",
                    {"current_version": int(row["version"] or 1),
                     "current_updated_at": row["updated_at"] or row["created_at"]},
                )
            stamp = now_text()
            conn.execute(
                "UPDATE task_comments SET body=?, updated_at=?, version=version+1 WHERE comment_id=?",
                (body, stamp, comment_id),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM task_comments WHERE comment_id=?", (comment_id,)).fetchone()
        return dict(updated)

    def get_comment(self, comment_id: str):
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_comments WHERE comment_id=?", (comment_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_comments(self, task_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_comments WHERE task_id=? AND deleted_at IS NULL "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?", (task_id, min(max(limit, 1), 200))
            ).fetchall()
        return list(reversed([dict(r) for r in rows]))

    # ---------- verification ----------
    def list_commands(self, project_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM project_test_commands WHERE project_id=? ORDER BY created_at",
                (project_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_command(self, project_id: str, name: str, command: str,
                    cwd: str = "", owner: str = "") -> dict[str, Any]:
        if not self.pm.get(project_id):
            raise CollaborationError("unknown_project", "项目不存在。")
        name = (name or "").strip()
        command = (command or "").strip()
        if not name or not command:
            raise CollaborationError("invalid_command", "命令名称和内容不能为空。")
        cid = f"cmd-{uuid.uuid4().hex[:10]}"
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO project_test_commands"
                "(command_id, project_id, name, command, cwd, owner, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (cid, project_id, name[:200], command[:2000], (cwd or "")[:500],
                 (owner or "")[:100], now_text()),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM project_test_commands WHERE command_id=?", (cid,)).fetchone()
        return dict(row)

    def set_integration_owner(self, project_id: str, owner: str) -> dict[str, Any]:
        if not self.pm.get(project_id):
            raise CollaborationError("unknown_project", "项目不存在。")
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO project_verification_config(project_id, integration_owner, updated_at)"
                " VALUES(?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
                "integration_owner=excluded.integration_owner, updated_at=excluded.updated_at",
                (project_id, (owner or "")[:100], now_text()),
            )
            conn.commit()
        return self.verification_config(project_id)

    def verification_config(self, project_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM project_verification_config WHERE project_id=?", (project_id,)
            ).fetchone()
        return dict(row) if row else {"project_id": project_id, "integration_owner": "", "updated_at": ""}

    def snapshot_info(self, project_id: str) -> dict[str, Any]:
        project = self.pm.get(project_id)
        if not project:
            raise CollaborationError("unknown_project", "项目不存在。")
        repos: dict[str, Any] = {}
        complete = True
        reasons: list[str] = []
        for repo in _repo_list(project):
            manifest, repo_complete, reason = _manifest_repo_exact(repo["path"])
            repos[repo["id"]] = manifest
            if not repo_complete:
                complete = False
                if reason:
                    reasons.append(f"{repo['id']}: {reason}")
        digest = _digest_json(repos)
        return {
            "digest": ("" if complete else "partial:") + digest,
            "complete": complete,
            "reason": "；".join(reasons) if reasons else "",
        }

    def snapshot_digest(self, project_id: str) -> str:
        return self.snapshot_info(project_id)["digest"]

    def env_digest(self, project_id: str) -> str:
        project = self.pm.get(project_id)
        data = {
            "os": platform.platform(),
            "python": sys.version.split()[0],
            "locks": {},
        }
        root = (project or {}).get("root") or ""
        for name in ("requirements.txt", "pyproject.toml", "poetry.lock", "package-lock.json",
                     "pnpm-lock.yaml", "go.sum", "Cargo.lock"):
            path = os.path.join(root, name)
            if os.path.isfile(path):
                try:
                    data["locks"][name] = _hash_file(path)
                except OSError:
                    pass
        return _digest_json(data)

    def record_verification(self, task_id: str, data: dict[str, Any]) -> dict[str, Any]:
        task = self.tasks.get(task_id)
        if not task:
            raise CollaborationError("not_found", "任务不存在。")
        project_id = task["project_id"]
        command_id = str(data.get("command_id") or "").strip()
        command_text = str(data.get("command") or "").strip()
        if command_id:
            with self.db.connect() as conn:
                cmd = conn.execute(
                    "SELECT * FROM project_test_commands WHERE command_id=? AND project_id=?",
                    (command_id, project_id),
                ).fetchone()
            if not cmd:
                raise CollaborationError("unknown_command", "测试命令不存在。")
            command_text = command_text or cmd["command"]
        if not command_text:
            raise CollaborationError("invalid_command", "必须提供命令内容。")
        result = str(data.get("result") or "passed").lower()
        if result not in ("passed", "failed", "blocked"):
            raise CollaborationError("invalid_result", "result 只能是 passed/failed/blocked。")
        evidence_path = str(data.get("evidence_path") or "").strip()
        evidence_digest = ""
        if evidence_path:
            evidence_path = os.path.abspath(evidence_path)
            if not os.path.isfile(evidence_path):
                raise CollaborationError("evidence_missing", "证据文件不存在。", {"path": evidence_path})
            evidence_digest = _hash_file(evidence_path)
        snapshot = self.snapshot_digest(project_id)
        env = self.env_digest(project_id)
        run_id = f"vr-{uuid.uuid4().hex[:12]}"
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO verification_runs"
                "(run_id, project_id, task_id, command_id, command_text, snapshot_digest,"
                " env_digest, result, evidence_path, evidence_digest, executed_by, executed_at, notes)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, project_id, task_id, command_id, command_text[:2000], snapshot, env,
                 result, evidence_path, evidence_digest,
                 str(data.get("executed_by") or "DSH")[:100], now_text(),
                 str(data.get("notes") or "")[:2000]),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM verification_runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row)

    def verification_status(self, task_id: str) -> dict[str, Any]:
        task = self.tasks.get(task_id)
        if not task:
            raise CollaborationError("not_found", "任务不存在。")
        project_id = task["project_id"]
        snapshot = self.snapshot_info(project_id)
        current_snapshot = snapshot["digest"]
        current_env = self.env_digest(project_id)
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM verification_runs WHERE task_id=? ORDER BY executed_at DESC, rowid DESC",
                (task_id,),
            ).fetchall()]
        latest: dict[str, dict[str, Any]] = {}
        for run in rows:
            key = run["command_id"] or run["command_text"]
            if key not in latest:
                latest[key] = run
        results = []
        for key, run in latest.items():
            reusable = (
                bool(snapshot["complete"])
                and run["result"] == "passed"
                and run["snapshot_digest"] == current_snapshot
                and run["env_digest"] == current_env
                and (not run["evidence_path"] or _evidence_ok(run))
            )
            reason = ""
            if not snapshot["complete"]:
                reason = snapshot["reason"] or "无法完整确认所跟踪输入"
            elif run["result"] != "passed":
                reason = "上次结果不是通过"
            elif run["snapshot_digest"] != current_snapshot:
                reason = "输入快照已变化"
            elif run["env_digest"] != current_env:
                reason = "环境快照已变化"
            elif run["evidence_path"] and not _evidence_ok(run):
                reason = "证据缺失或摘要不一致"
            results.append({**run, "reusable": reusable,
                            "status": "可复用" if reusable else "需重跑",
                            "reason": reason})
        return {
            "snapshot_digest": current_snapshot,
            "snapshot_complete": bool(snapshot["complete"]),
            "snapshot_reason": snapshot["reason"],
            "env_digest": current_env,
            "commands": results,
        }


def _evidence_ok(run: dict[str, Any]) -> bool:
    path = run.get("evidence_path") or ""
    if not os.path.isfile(path):
        return False
    try:
        return _hash_file(path) == run.get("evidence_digest")
    except OSError:
        return False
