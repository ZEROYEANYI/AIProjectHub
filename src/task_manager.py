"""任务管理与任务 ID 分配。

任务 ID = 项目前缀 + 4 位自增（例如 AL-0001）。
自增号存放在 task_seq 表，在同一个写事务里分配，避免并发下重号；
tasks.task_id 的主键约束是最后一道保险。
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import uuid
from typing import Any

from database import Database, now_text

STATUSES = ["待规划", "待执行", "进行中", "待审查", "需返工", "待体验", "阻塞", "已完成", "已取消", "待核实"]
PRIORITIES = ["高", "中", "低"]
AGENTS = ["DSH", "Codex", "人工", "未指派", "MiniMax"]
ACTIVE_STATUSES = {"进行中", "待审查", "待体验"}
DONE_STATUS = "已完成"
CLAIMABLE_STATUSES = {"待规划", "待执行", "需返工", "阻塞"}
REPORT_STATUSES = {"待审查", "阻塞"}
REPORT_CLOSED_STATUSES = {"已完成", "已取消"}
REVIEW_TIERS = {"lightweight", "standard"}
DELIVERY_LABELS = {"lightweight": "轻量", "standard": "正式"}
REVIEW_TIER_ALIASES = {
    "lightweight": "lightweight", "轻量": "lightweight",
    "standard": "standard", "formal": "standard", "正式": "standard",
}


def normalize_review_tier(value: Any) -> str | None:
    """把可选的交付模式归一为既有 review_tier；空值表示继承项目默认。"""
    if value is None or str(value).strip() == "":
        return None
    raw = str(value).strip()
    tier = REVIEW_TIER_ALIASES.get(raw) or REVIEW_TIER_ALIASES.get(raw.lower())
    if tier is None:
        raise TaskError("invalid_review_tier", "交付模式只能是 lightweight（轻量）或 standard（正式）")
    return tier


def effective_delivery_mode(task: dict[str, Any], project_tier: str = "lightweight") -> str:
    """新任务可用自身设置覆盖；旧任务 review_tier 为空时继续继承项目默认。"""
    tier = str(task.get("review_tier") or project_tier or "lightweight")
    return tier if tier in REVIEW_TIERS else "lightweight"

EDITABLE_FIELDS = {
    "title", "description", "priority", "status", "assigned_agent",
    "notes", "report_path", "source_handoff", "status_source", "handoff_id",
    "review_tier", "scope_policy", "rework_note",
}


class TaskError(RuntimeError):
    def __init__(self, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


class TaskManager:
    def __init__(self, db: Database, project_manager):
        self.db = db
        self.pm = project_manager

    def _agent_ids(self) -> set[str]:
        getter = getattr(self.pm, "enabled_agent_ids", None)
        return (set(getter()) if getter else set(AGENTS)) | {"未指派"}

    # ---------- 查询 ----------

    def get(self, task_id: str, include_deleted: bool = False) -> dict[str, Any] | None:
        sql = "SELECT * FROM tasks WHERE task_id = ?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        with self.db.connect() as conn:
            row = conn.execute(sql, (task_id.upper(),)).fetchone()
        return self._view(row) if row else None

    def _view(self, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        """读取时附带解析后的交付模式，不新增数据库字段或配置。"""
        task = dict(row)
        project = self.pm.get(str(task.get("project_id") or ""))
        tier = effective_delivery_mode(task, str((project or {}).get("review_tier") or "lightweight"))
        task["delivery_mode"] = tier
        task["delivery_label"] = DELIVERY_LABELS[tier]
        return task

    def get_by_source(self, source_handoff: str, include_deleted: bool = False) -> dict[str, Any] | None:
        sql = "SELECT * FROM tasks WHERE source_handoff = ?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        with self.db.connect() as conn:
            row = conn.execute(sql, (source_handoff,)).fetchone()
        return dict(row) if row else None

    def get_by_handoff(self, handoff_id: str, include_deleted: bool = False) -> dict[str, Any] | None:
        if not handoff_id:
            return None
        sql = "SELECT * FROM tasks WHERE handoff_id = ?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        with self.db.connect() as conn:
            row = conn.execute(sql, (handoff_id,)).fetchone()
        return dict(row) if row else None

    def list(
        self,
        project_id: str | None = None,
        status: str | None = None,
        priority: str | None = None,
        agent: str | None = None,
        query: str | None = None,
        limit: int = 500,
        offset: int = 0,
        deleted_only: bool = False,
        archived_only: bool = False,
    ) -> list[dict[str, Any]]:
        if deleted_only:
            where: list[str] = ["deleted_at IS NOT NULL"]
        elif archived_only:
            where = ["deleted_at IS NULL", "archived_at IS NOT NULL"]
        else:
            where = ["deleted_at IS NULL", "archived_at IS NULL"]
        params: list[Any] = []
        if project_id:
            where.append("project_id = ?")
            params.append(project_id)
        if status:
            where.append("status = ?")
            params.append(status)
        if priority:
            where.append("priority = ?")
            params.append(priority)
        if agent:
            where.append("assigned_agent = ?")
            params.append(agent)
        if query:
            where.append("(title LIKE ? OR task_id LIKE ? OR description LIKE ?)")
            like = f"%{query}%"
            params.extend([like, like, like])
        sql = "SELECT * FROM tasks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY updated_at DESC, task_id DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(limit, 2000)), max(0, offset)])
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._view(row) for row in rows]

    def stats(self) -> dict[str, Any]:
        with self.db.connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE deleted_at IS NULL AND archived_at IS NULL"
            ).fetchone()["n"]
            by_status = {
                row["status"]: row["n"]
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM tasks "
                    "WHERE deleted_at IS NULL AND archived_at IS NULL GROUP BY status"
                )
            }
            by_project = {}
            for row in conn.execute(
                "SELECT project_id, status, COUNT(*) AS n FROM tasks "
                "WHERE deleted_at IS NULL AND archived_at IS NULL GROUP BY project_id, status"
            ):
                slot = by_project.setdefault(
                    row["project_id"], {"total": 0, "by_status": {}, "last_activity": None}
                )
                slot["total"] += row["n"]
                slot["by_status"][row["status"]] = row["n"]
            for row in conn.execute(
                "SELECT project_id, MAX(updated_at) AS last_activity FROM tasks "
                "WHERE deleted_at IS NULL AND archived_at IS NULL GROUP BY project_id"
            ):
                by_project.setdefault(
                    row["project_id"], {"total": 0, "by_status": {}, "last_activity": None}
                )["last_activity"] = row["last_activity"]
            recent = conn.execute(
                "SELECT task_id, project_id, title, status, updated_at FROM tasks "
                "WHERE deleted_at IS NULL AND archived_at IS NULL ORDER BY updated_at DESC LIMIT 5"
            ).fetchall()
        return {
            "total": total,
            "by_status": by_status,
            "by_project": by_project,
            "recent": [dict(row) for row in recent],
            "active": sum(by_status.get(s, 0) for s in ACTIVE_STATUSES),
            "in_progress": by_status.get("进行中", 0),
            "in_review": by_status.get("待审查", 0),
            "done": by_status.get(DONE_STATUS, 0),
        }

    # ---------- 写入 ----------

    def validate_new(
        self,
        title: str,
        description: str = "",
        priority: str = "中",
        status: str = "待执行",
        assigned_agent: str = "未指派",
        status_source: str = "manual",
        scope_policy: str = "legacy",
        review_tier: str | None = None,
    ) -> dict[str, str]:
        """只校验建单输入，不写项目或任务；供自动登记前预检。"""
        title = (title or "").strip()
        if not title:
            raise TaskError("invalid_title", "任务名称不能为空")
        if len(title) > 200:
            raise TaskError("invalid_title", "任务名称不能超过 200 字符")
        self._check_choice("priority", priority, PRIORITIES)
        self._check_choice("status", status, STATUSES)
        self._check_choice("assigned_agent", assigned_agent, sorted(self._agent_ids()))
        if status_source not in ("auto", "manual"):
            raise TaskError("invalid_status_source", "status_source 只能是 auto 或 manual")
        if scope_policy not in ("legacy", "required"):
            raise TaskError("invalid_scope_policy", "scope_policy 只能是 legacy 或 required")
        return {
            "title": title,
            "description": description or "",
            "priority": priority,
            "status": status,
            "assigned_agent": assigned_agent,
            "status_source": status_source,
            "scope_policy": scope_policy,
            "review_tier": normalize_review_tier(review_tier),
        }

    def create(
        self,
        project_id: str,
        title: str,
        description: str = "",
        priority: str = "中",
        status: str = "待执行",
        assigned_agent: str = "未指派",
        notes: str = "",
        source_handoff: str | None = None,
        report_path: str | None = None,
        handoff_id: str | None = None,
        status_source: str = "manual",
        allow_unknown_project: bool = False,
        code_prefix: str | None = None,
        scope_policy: str = "legacy",
        review_tier: str | None = None,
    ) -> dict[str, Any]:
        project = self.pm.get(project_id)
        if project is None and allow_unknown_project:
            prefix = (code_prefix or "").strip().upper()
            if not prefix:
                letters = re.sub(r"[^A-Za-z]", "", project_id or "")
                prefix = letters[:3].upper() if letters else "TASK"
            if not prefix.isalpha():
                raise TaskError("invalid_project", f"无项目任务的 code_prefix 必须为字母：{prefix}")
            project = {"id": project_id, "code_prefix": prefix}
        if project is None:
            raise TaskError("unknown_project", f"未登记的项目：{project_id}")
        validated = self.validate_new(
            title=title,
            description=description,
            priority=priority,
            status=status,
            assigned_agent=assigned_agent,
            status_source=status_source,
            scope_policy=scope_policy,
            review_tier=review_tier,
        )
        title = validated["title"]
        description = validated["description"]

        timestamp = now_text()
        with self.db.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                seq_row = conn.execute(
                    "INSERT INTO task_seq(project_id, last_seq) VALUES(?, 1) "
                    "ON CONFLICT(project_id) DO UPDATE SET last_seq = last_seq + 1 "
                    "RETURNING last_seq",
                    (project_id,),
                ).fetchone()
                seq = int(seq_row["last_seq"])
                task_id = f"{project['code_prefix']}-{seq:04d}"
                while conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone():
                    seq += 1
                    task_id = f"{project['code_prefix']}-{seq:04d}"
                conn.execute(
                    "INSERT INTO tasks(task_id, project_id, title, description, priority, status, "
                    "status_source, assigned_agent, created_at, updated_at, source_handoff, "
                    "report_path, notes, handoff_id, scope_policy, review_tier) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        task_id, project_id, title, description or "", priority, status,
                        status_source, assigned_agent, timestamp, timestamp,
                        source_handoff, report_path, notes or "", handoff_id,
                        validated["scope_policy"],
                        validated["review_tier"],
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                if source_handoff and "tasks.source_handoff" in str(exc):
                    raise TaskError("duplicate_handoff", "该交接请求已经导入为任务") from exc
                raise TaskError("conflict", f"写入任务失败：{exc}") from exc
            except Exception:
                conn.rollback()
                raise
        return self.get(task_id)  # type: ignore[return-value]

    def update(
        self,
        task_id: str,
        fields: dict[str, Any],
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        task = self.get(task_id)
        if task is None:
            raise TaskError("not_found", f"任务不存在：{task_id}")
        fields = dict(fields)
        if "review_tier" in fields:
            fields["review_tier"] = normalize_review_tier(fields["review_tier"])
        unknown = set(fields) - EDITABLE_FIELDS
        if unknown:
            raise TaskError("invalid_fields", f"不允许修改字段：{', '.join(sorted(unknown))}")

        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key == "scope_policy":
                if value not in ("legacy", "required"):
                    raise TaskError("invalid_scope_policy", "scope_policy 只能是 legacy 或 required")
            elif key == "title":
                value = (value or "").strip()
                if not value:
                    raise TaskError("invalid_title", "任务名称不能为空")
                if len(value) > 200:
                    raise TaskError("invalid_title", "任务名称不能超过 200 字符")
            elif key == "description" or key == "notes":
                value = value or ""
            elif key == "priority":
                self._check_choice("priority", value, PRIORITIES)
            elif key == "status":
                if value == "需返工":
                    raise TaskError("invalid_state", "「需返工」只能通过退回返工操作进入，必须同时填写返工内容")
                self._check_choice("status", value, STATUSES)
            elif key == "assigned_agent":
                if value != task["assigned_agent"]:
                    self._check_choice("assigned_agent", value, sorted(self._agent_ids()))
            elif key == "status_source":
                self._check_choice("status_source", value, ["auto", "manual"])
            elif key == "rework_note":
                if task["status"] != "需返工":
                    raise TaskError("invalid_state", "只有「需返工」任务可以编辑返工要求")
                value = (value or "").strip()
                if not value:
                    raise TaskError("missing_rework_note", "返工要求不能为空")
                if len(value) > 4000:
                    raise TaskError("invalid_rework_note", "返工要求不能超过 4000 字符")
            elif key in ("report_path", "source_handoff"):
                value = (value or "").strip() or None
            updates[key] = value

        if "status" in updates:
            if updates["status"] != task["status"] and "status_source" not in updates:
                updates["status_source"] = "manual"
        if not updates:
            return task

        expected = None if expected_revision is None else int(expected_revision)
        updates["updated_at"] = now_text()
        set_clause = ", ".join(f"{key} = ?" for key in updates)
        with self.db.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = self._row(conn, task_id)
                if row is None:
                    raise TaskError("not_found", f"任务不存在：{task_id}")
                if "rework_note" in updates and row["status"] != "需返工":
                    raise TaskError("invalid_state", "只有「需返工」任务可以编辑返工要求")
                current = int(row["revision"])
                if expected is not None and current != expected:
                    raise TaskError(
                        "version_conflict",
                        "任务已被其他客户端更新，请重新读取后再试",
                        {"expected_revision": expected, "current_revision": current, "task": dict(row)},
                    )
                cursor = conn.execute(
                    f"UPDATE tasks SET {set_clause}, revision = revision + 1 "
                    "WHERE task_id = ? AND revision = ?",
                    [*updates.values(), task_id, current],
                )
                if cursor.rowcount != 1:
                    raise TaskError(
                        "version_conflict",
                        "任务已被其他客户端更新，请重新读取后再试",
                        {"expected_revision": expected, "current_revision": current},
                    )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise TaskError("conflict", f"更新任务失败：{exc}") from exc
            except Exception:
                conn.rollback()
                raise
        return self.get(task_id)  # type: ignore[return-value]

    @staticmethod
    def _workspace_key(value: str | None) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        return os.path.normcase(os.path.realpath(os.path.abspath(text)))

    def _approval_row(self, conn: sqlite3.Connection, approval_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = self._approval_row(conn, approval_id)
        return dict(row) if row else None

    def approve(
        self,
        task_id: str,
        instance_id: str,
        project_id: str,
        workspace: str,
        git_root: str,
        revision: int,
        scope: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """把一次用户确认过的预览固化成 approval，供 claim/report 校验。"""
        workspace_key = self._workspace_key(workspace)
        if not instance_id:
            raise TaskError("invalid_instance", "缺少 Hub 实例标识")
        if not workspace_key:
            raise TaskError("missing_workspace", "授权必须绑定工作目录")
        scope = scope if isinstance(scope, dict) else {}
        summary = str(scope.get("summary") or "").strip()
        if not summary:
            raise TaskError("invalid_scope", "授权范围缺少摘要")
        approval_id = "apr-" + uuid.uuid4().hex[:16]
        with self.db.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = self._row(conn, task_id)
                if row is None:
                    raise TaskError("not_found", f"任务不存在：{task_id}")
                if row["project_id"] != project_id:
                    raise TaskError("project_mismatch", "任务不属于当前项目", {"task": dict(row)})
                current = int(row["revision"])
                if current != int(revision):
                    raise TaskError(
                        "version_conflict",
                        "任务已被更新，请重新预览后再授权",
                        {"expected_revision": int(revision), "current_revision": current, "task": dict(row)},
                    )
                conn.execute(
                    "INSERT INTO approvals(approval_id, kind, instance_id, task_id, project_id, "
                    "workspace, git_root, revision, scope_json, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (approval_id, "work", instance_id, row["task_id"], project_id, workspace_key,
                     str(git_root or "").strip(), current,
                     __import__("json").dumps(scope, ensure_ascii=False), now_text()),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return self.get_approval(approval_id) or {}

    def claim(
        self,
        task_id: str,
        expected_revision: int | None,
        operation_id: str,
        agent: str = "DSH",
        approval_id: str | None = None,
        workspace: str | None = None,
        instance_id: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """条件领取：在同一个写事务里核对版本、状态、执行者与领取操作标识。

        只有同一个 operation_id 的重试才算幂等命中；另一个客户端换了
        operation_id 来抢同一个已领取任务时返回 already_claimed，不会伪装成成功。
        """
        if expected_revision is None:
            raise TaskError("missing_revision", "领取必须提供 expected_revision")
        operation_id = (operation_id or "").strip()
        if not operation_id or len(operation_id) > 200:
            raise TaskError("invalid_operation", "operation_id 必须为 1–200 字符")
        expected = int(expected_revision)
        self._check_choice("assigned_agent", agent, sorted(self._agent_ids()))
        with self.db.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = self._row(conn, task_id)
                if row is None:
                    raise TaskError("not_found", f"任务不存在：{task_id}")
                current = int(row["revision"])
                if row["status"] == "需返工" and row["claim_operation_id"] == operation_id:
                    raise TaskError(
                        "operation_reused",
                        "本轮返工必须使用新的 operation_id，不能复用上一轮的领取标识",
                        {"task": dict(row), "previous_operation_id": operation_id},
                    )
                if (
                    row["status"] == "进行中"
                    and row["assigned_agent"] == agent
                    and row["claim_operation_id"] == operation_id
                ):
                    conn.rollback()
                    return self.get(task_id), True
                if row["status"] == "进行中" and row["assigned_agent"] == agent:
                    raise TaskError(
                        "already_claimed",
                        f"任务已由 {row['assigned_agent']} 领取；重试领取请复用原来的 operation_id，不要换新 id",
                        {"task": dict(row), "claim_operation_id": row["claim_operation_id"]},
                    )
                if row["status"] == "进行中" and row["assigned_agent"] not in ("未指派", agent):
                    raise TaskError(
                        "already_claimed",
                        f"任务已被 {row['assigned_agent']} 领取",
                        {"task": dict(row)},
                    )
                if current != expected:
                    raise TaskError(
                        "version_conflict",
                        "任务已被其他客户端更新，请重新读取后再试",
                        {"expected_revision": expected, "current_revision": current, "task": dict(row)},
                    )
                approval = None
                if approval_id:
                    approval = self._approval_row(conn, str(approval_id))
                    if approval is None:
                        raise TaskError("approval_invalid", "授权记录不存在或已失效", {"approval_id": approval_id})
                    if instance_id and approval["instance_id"] != instance_id:
                        raise TaskError("instance_mismatch", "授权来自另一个 Hub 实例", {"approval_id": approval_id})
                    if approval["task_id"] != row["task_id"] or approval["project_id"] != row["project_id"]:
                        raise TaskError("approval_mismatch", "授权与任务不匹配", {"approval_id": approval_id})
                    if self._workspace_key(workspace) != approval["workspace"]:
                        raise TaskError("workspace_mismatch", "工作目录与授权时不一致", {"approval_id": approval_id})
                    if int(approval["revision"]) != current:
                        raise TaskError(
                            "approval_stale",
                            "授权后任务已被更新，请重新预览",
                            {"approval_id": approval_id, "approved_revision": int(approval["revision"]),
                             "current_revision": current},
                        )
                if row["status"] not in CLAIMABLE_STATUSES:
                    raise TaskError(
                        "invalid_state",
                        f"任务状态为「{row['status']}」，当前不能领取",
                        {"task": dict(row), "claimable": sorted(CLAIMABLE_STATUSES)},
                    )
                # 已登记项目与无项目任务规则一致：卡片指派给某个已启用执行者时，只有该执行者能认领；
                # 未指派的卡片允许任一已启用执行者认领（agent 已在上面按启用名单校验过）。
                compatible = agent not in {"未指派", "人工"} and row["assigned_agent"] in (agent, "未指派")
                if not compatible:
                    raise TaskError(
                        "not_assignable",
                        f"任务执行者是「{row['assigned_agent']}」，{agent} 不能认领",
                        {"task": dict(row)},
                    )
                cursor = conn.execute(
                    "UPDATE tasks SET status = '进行中', assigned_agent = ?, status_source = 'manual', "
                    "claim_operation_id = ?, updated_at = ?, revision = revision + 1 "
                    "WHERE task_id = ? AND revision = ?",
                    (agent, operation_id, now_text(), task_id, current),
                )
                if approval is not None:
                    conn.execute(
                        "UPDATE approvals SET claimed_revision = ? WHERE approval_id = ?",
                        (current + 1, approval["approval_id"]),
                    )
                if cursor.rowcount != 1:
                    raise TaskError(
                        "version_conflict",
                        "任务已被其他客户端更新，请重新读取后再试",
                        {"expected_revision": expected, "current_revision": current},
                    )
                if approval is not None:
                    conn.execute(
                        "UPDATE approvals SET used_at = ? WHERE approval_id = ?",
                        (now_text(), approval["approval_id"]),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return self.get(task_id), False

    def rework(
        self,
        task_id: str,
        note: str,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        """把「待审查」退回「需返工」，原子保存返工内容；执行者不变。"""
        note = (note or "").strip()
        if not note:
            raise TaskError("missing_rework_note", "退回返工必须填写返工内容")
        if len(note) > 4000:
            raise TaskError("invalid_rework_note", "返工内容不能超过 4000 字符")
        if expected_revision is None:
            raise TaskError("missing_revision", "退回返工必须提供 expected_revision")
        expected = int(expected_revision)
        with self.db.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = self._row(conn, task_id)
                if row is None:
                    raise TaskError("not_found", f"任务不存在：{task_id}")
                current = int(row["revision"])
                if current != expected:
                    raise TaskError(
                        "version_conflict",
                        "任务已被其他客户端更新，请重新读取后再试",
                        {"expected_revision": expected, "current_revision": current, "task": dict(row)},
                    )
                if row["status"] != "待审查":
                    raise TaskError(
                        "invalid_state",
                        f"只有「待审查」的任务可以退回返工，当前是「{row['status']}」",
                        {"task": dict(row)},
                    )
                cursor = conn.execute(
                    "UPDATE tasks SET status = '需返工', status_source = 'manual', rework_note = ?, "
                    "updated_at = ?, revision = revision + 1 WHERE task_id = ? AND revision = ?",
                    (note, now_text(), task_id, current),
                )
                if cursor.rowcount != 1:
                    raise TaskError(
                        "version_conflict",
                        "任务已被其他客户端更新，请重新读取后再试",
                        {"expected_revision": expected, "current_revision": current},
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return self.get(task_id)  # type: ignore[return-value]

    def report(
        self,
        task_id: str,
        operation_id: str,
        expected_revision: int | None,
        summary: str,
        report_path: str,
        evidence: list[str] | None = None,
        status: str = "待审查",
        note: str = "",
        checks: list[str] | None = None,
        approval_id: str | None = None,
        workspace: str | None = None,
        instance_id: str = "",
        project_review_tier: str = "lightweight",
    ) -> tuple[dict[str, Any], bool]:
        """条件回交：同一 operation_id 幂等，版本不符则冲突，不覆盖他人内容。"""
        operation_id = (operation_id or "").strip()
        if not operation_id or len(operation_id) > 200:
            raise TaskError("invalid_operation", "operation_id 必须为 1–200 字符")
        summary = (summary or "").strip()
        if not summary:
            raise TaskError("invalid_summary", "回交摘要不能为空")
        if len(summary) > 4000:
            raise TaskError("invalid_summary", "回交摘要不能超过 4000 字符")
        self._check_choice("status", status, REPORT_STATUSES)
        report_path = (report_path or "").strip()
        if not report_path:
            raise TaskError("invalid_report", "缺少报告文件路径")
        if expected_revision is None:
            raise TaskError("missing_revision", "回交必须提供 expected_revision")
        expected = int(expected_revision)
        evidence = [str(p).strip() for p in (evidence or []) if str(p).strip()]
        checks = [str(c).strip() for c in (checks or []) if str(c).strip()]

        with self.db.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = self._row(conn, task_id)
                if row is None:
                    raise TaskError("not_found", f"任务不存在：{task_id}")
                if row["report_operation_id"] == operation_id:
                    stored_path = row["report_path"] or ""
                    if (os.path.normcase(os.path.normpath(stored_path))
                            != os.path.normcase(os.path.normpath(report_path))):
                        raise TaskError(
                            "report_operation_conflict",
                            "同一 operation_id 已关联另一份报告，拒绝改写",
                            {"operation_id": operation_id, "report_path": stored_path},
                        )
                    stored_summary = row["report_summary"]
                    if stored_summary is not None and stored_summary != summary:
                        raise TaskError(
                            "report_operation_conflict",
                            "同一 operation_id 的回交摘要不同，拒绝覆盖已受理报告",
                            {"operation_id": operation_id},
                        )
                    stored_digest = row["report_digest"]
                    if stored_digest:
                        try:
                            current_digest = self._file_digest(report_path)
                        except OSError as exc:
                            raise TaskError(
                                "report_operation_conflict",
                                f"已受理报告文件不可读：{exc}",
                                {"operation_id": operation_id, "report_path": report_path},
                            ) from exc
                        if current_digest != stored_digest:
                            raise TaskError(
                                "report_operation_conflict",
                                "已受理报告文件内容已被修改，拒绝按幂等重试覆盖",
                                {"operation_id": operation_id, "report_path": report_path},
                            )
                    conn.rollback()
                    return self.get(task_id), True
                current = int(row["revision"])
                if current != expected:
                    raise TaskError(
                        "version_conflict",
                        "任务已被其他客户端更新，请重新读取后再试",
                        {"expected_revision": expected, "current_revision": current, "task": dict(row)},
                    )
                tier = effective_delivery_mode(dict(row), project_review_tier)
                approval = None
                if approval_id:
                    approval = self._approval_row(conn, str(approval_id))
                    if approval is None:
                        raise TaskError("approval_invalid", "授权记录不存在或已失效", {"approval_id": approval_id})
                    if instance_id and approval["instance_id"] != instance_id:
                        raise TaskError("instance_mismatch", "授权来自另一个 Hub 实例", {"approval_id": approval_id})
                    if approval["task_id"] != row["task_id"] or approval["project_id"] != row["project_id"]:
                        raise TaskError("approval_mismatch", "授权与任务不匹配", {"approval_id": approval_id})
                    if self._workspace_key(workspace) != approval["workspace"]:
                        raise TaskError("workspace_mismatch", "工作目录与授权时不一致", {"approval_id": approval_id})
                    if approval["claimed_revision"] is None:
                        raise TaskError("approval_unclaimed", "该授权还没有用于领取任务", {"approval_id": approval_id})
                    if int(approval["claimed_revision"]) != current:
                        raise TaskError(
                            "approval_stale",
                            "领取后任务已被外部更新，请重新预览后再回交",
                            {"approval_id": approval_id, "claimed_revision": int(approval["claimed_revision"]),
                             "current_revision": current},
                        )
                    if tier == "standard":
                        try:
                            scope = __import__("json").loads(approval["scope_json"] or "{}")
                        except ValueError:
                            scope = {}
                        if not (scope.get("tests") or scope.get("checks")):
                            raise TaskError(
                                "review_requires_checks",
                                "标准审查要求授权时至少列出一条检查命令",
                                {"approval_id": approval_id, "review_tier": tier},
                            )
                if tier == "standard":
                    results = [c for c in checks if self._check_has_result(c)]
                    if not results:
                        raise TaskError(
                            "review_requires_results",
                            "标准审查要求回交时提交实际执行结果，不能只列检查计划",
                            {"review_tier": tier, "checks": checks},
                        )
                if row["status"] in REPORT_CLOSED_STATUSES:
                    raise TaskError(
                        "invalid_state",
                        f"任务状态为「{row['status']}」，不能回交",
                        {"task": dict(row)},
                    )
                rework_history = ""
                if row["rework_note"]:
                    rework_history = f"[{now_text()}] 返工内容（本轮已处理）：{row['rework_note']}"
                agent_label = row["assigned_agent"] or "DSH"
                block = [f"[{now_text()}] {agent_label} 回交 operation_id={operation_id} 状态={status}", f"摘要：{summary}"]
                if evidence:
                    block.append("证据：" + "；".join(evidence))
                if note.strip():
                    block.append(f"说明：{note.strip()}")
                if checks:
                    block.append("自验结果：" + "；".join(checks))
                existing = (row["notes"] or "").rstrip()
                if rework_history:
                    existing = existing + "\n\n" + rework_history if existing else rework_history
                notes = existing + "\n\n" + "\n".join(block) if existing else "\n".join(block)
                digest = self._file_digest(report_path)
                cursor = conn.execute(
                    "UPDATE tasks SET report_path = ?, notes = ?, status = ?, status_source = 'manual', "
                    "report_operation_id = ?, report_summary = ?, report_digest = ?, rework_note = NULL, "
                    "updated_at = ?, revision = revision + 1 "
                    "WHERE task_id = ? AND revision = ?",
                    (report_path, notes, status, operation_id, summary, digest,
                     now_text(), task_id, current),
                )
                if cursor.rowcount != 1:
                    raise TaskError(
                        "version_conflict",
                        "任务已被其他客户端更新，请重新读取后再试",
                        {"expected_revision": expected, "current_revision": current},
                    )
                if approval is not None:
                    conn.execute(
                        "UPDATE approvals SET used_at = ? WHERE approval_id = ?",
                        (now_text(), approval["approval_id"]),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return self.get(task_id), False

    @staticmethod
    def _file_digest(path: str) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    # ---------- 最新任务 ----------

    @staticmethod
    def _task_seq(task_id: str) -> int:
        """任务编号里的自增号，作为创建时间相同时的稳定内部创建键。"""
        suffix = (task_id or "").rsplit("-", 1)[-1]
        return int(suffix) if suffix.isdigit() else 0

    @classmethod
    def _latest_key(cls, row: dict[str, Any]) -> tuple[str, int, str]:
        return (str(row.get("created_at") or ""), cls._task_seq(row["task_id"]), row["task_id"])

    @staticmethod
    def _latest_where(alias: str = "") -> str:
        prefix = f"{alias}." if alias else ""
        return f"{prefix}deleted_at IS NULL AND {prefix}archived_at IS NULL"

    def latest(self, project_id: str) -> dict[str, Any] | None:
        """当前项目内未删除、未归档任务中按创建顺序最新的一张。"""
        if not project_id:
            return None
        with self.db.connect() as conn:
            rows = [
                dict(row) for row in conn.execute(
                    "SELECT * FROM tasks WHERE project_id = ? AND " + self._latest_where(),
                    (project_id,),
                )
            ]
        if not rows:
            return None
        return max(rows, key=self._latest_key)

    def latest_map(self) -> dict[str, str]:
        """每个项目的最新任务编号；空项目不出现。浏览器与 Skill 共用这一条规则。"""
        with self.db.connect() as conn:
            rows = [
                dict(row) for row in conn.execute(
                    "SELECT task_id, project_id, created_at FROM tasks WHERE " + self._latest_where()
                )
            ]
        best: dict[str, dict[str, Any]] = {}
        for row in rows:
            current = best.get(row["project_id"])
            if current is None or self._latest_key(row) > self._latest_key(current):
                best[row["project_id"]] = row
        return {project_id: row["task_id"] for project_id, row in best.items()}

    # ---------- 授权删除 / 恢复 / 归档 ----------

    def delete_authorized(
        self,
        task_id: str,
        approval: dict[str, Any],
        operation_id: str,
        instance_id: str,
    ) -> tuple[dict[str, Any], bool]:
        """按用户确认过的预览执行单张逻辑删除。

        预览绑定实例、项目、任务号与 revision；任一不符即拒绝，且不写库。
        同一 operation_id 的重复提交返回已删除结果，不重复写。
        """
        task_id = (task_id or "").upper()
        operation_id = (operation_id or "").strip()
        if not operation_id:
            raise TaskError("invalid_operation", "删除需要稳定的 operation_id")
        if not isinstance(approval, dict):
            raise TaskError("invalid_approval", "删除需要 approval 对象")
        if str(approval.get("kind") or "") != "delete":
            raise TaskError("delete_not_approved", "这份授权不是删除授权；普通回交授权不能删除任务")
        timestamp = now_text()
        with self.db.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if row is None:
                    raise TaskError("not_found", f"任务不存在：{task_id}")
                current = dict(row)
                if current.get("deleted_at"):
                    if current.get("delete_operation_id") == operation_id:
                        conn.commit()
                        return current, True
                    raise TaskError("already_deleted", "任务已被删除；如需恢复请走恢复接口")
                if str(approval.get("instance_id") or "") != instance_id:
                    raise TaskError(
                        "instance_mismatch",
                        "预览来自另一个 ProjectHub 实例；请重新预览并确认",
                        {"current_instance_id": instance_id},
                    )
                if str(approval.get("project_id") or "") != current["project_id"]:
                    raise TaskError("project_mismatch", "预览的项目与任务实际项目不一致，已拒绝删除")
                if str(approval.get("task_id") or "").upper() != current["task_id"]:
                    raise TaskError("task_mismatch", "预览的任务号与目标任务不一致，已拒绝删除")
                expected = approval.get("revision")
                if not isinstance(expected, int) or int(expected) != int(current["revision"]):
                    raise TaskError(
                        "version_conflict",
                        "任务在预览之后已被修改，请重新预览并确认",
                        {"expected_revision": expected, "current_revision": current["revision"], "task": current},
                    )
                cursor = conn.execute(
                    "UPDATE tasks SET deleted_at = ?, delete_operation_id = ?, deleted_by = 'AI', "
                    "updated_at = ?, revision = revision + 1 "
                    "WHERE task_id = ? AND revision = ? AND deleted_at IS NULL",
                    (timestamp, operation_id, timestamp, task_id, current["revision"]),
                )
                if cursor.rowcount != 1:
                    raise TaskError("version_conflict", "任务在确认期间被修改，请重新预览")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        deleted = self.get(task_id, include_deleted=True)
        assert deleted is not None
        return deleted, False

    def restore(self, task_id: str) -> dict[str, Any]:
        task_id = (task_id or "").upper()
        timestamp = now_text()
        with self.db.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if row is None:
                    raise TaskError("not_found", f"任务不存在：{task_id}")
                if not row["deleted_at"]:
                    raise TaskError("not_deleted", "任务没有被删除，无需恢复")
                conn.execute(
                    "UPDATE tasks SET deleted_at = NULL, delete_operation_id = NULL, deleted_by = NULL, "
                    "updated_at = ?, revision = revision + 1 WHERE task_id = ?",
                    (timestamp, task_id),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        restored = self.get(task_id)
        assert restored is not None
        return restored

    def set_archived(
        self,
        task_id: str,
        archived: bool,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        task_id = (task_id or "").upper()
        timestamp = now_text()
        with self.db.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = self._row(conn, task_id)
                if row is None:
                    raise TaskError("not_found", f"任务不存在：{task_id}")
                if archived and row["status"] == "进行中":
                    raise TaskError("task_in_progress", "进行中的任务不能归档；请先完成或阻塞")
                current = int(row["revision"])
                if expected_revision is not None and int(expected_revision) != current:
                    raise TaskError(
                        "version_conflict",
                        "任务已被其他客户端更新，请重新读取后再试",
                        {"expected_revision": expected_revision, "current_revision": current, "task": dict(row)},
                    )
                conn.execute(
                    "UPDATE tasks SET archived_at = ?, updated_at = ?, revision = revision + 1 "
                    "WHERE task_id = ? AND revision = ?",
                    (timestamp if archived else None, timestamp, task_id, current),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        task = self.get(task_id)
        assert task is not None
        return task

    def delete(self, task_id: str, deleted_by: str = "AI") -> dict[str, Any]:
        """逻辑删除：保留编号、交接身份和历史文件关联，只从默认视图移除。"""
        task = self.get(task_id)
        if task is None:
            raise TaskError("not_found", f"任务不存在：{task_id}")
        timestamp = now_text()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE tasks SET deleted_at = ?, deleted_by = ?, updated_at = ?, revision = revision + 1 "
                "WHERE task_id = ? AND deleted_at IS NULL",
                (timestamp, deleted_by, timestamp, task["task_id"]),
            )
            conn.commit()
        deleted = self.get(task["task_id"], include_deleted=True)
        assert deleted is not None
        return deleted

    def _row(self, conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM tasks WHERE task_id = ? AND deleted_at IS NULL",
            ((task_id or "").upper(),),
        ).fetchone()

    def apply_auto_status(self, task: dict[str, Any], status: str, handoff_id: str | None = None) -> dict[str, Any]:
        """同步源文件派生的状态；只对 status_source=auto 的任务生效。"""
        if task.get("status_source") != "auto" or task.get("status") == status:
            if handoff_id and task.get("handoff_id") != handoff_id:
                return self.update(task["task_id"], {"handoff_id": handoff_id})
            return task
        return self.update(task["task_id"], {"status": status, "handoff_id": handoff_id, "status_source": "auto"})

    @staticmethod
    def _check_has_result(value: str) -> bool:
        """Only an actually executed check counts.

        A bare command, a trailing ``->`` with no result, or an explicit
        skip/unrun/unverified marker must never be treated as evidence.
        """
        text = (value or "").strip()
        if not text:
            return False
        lowered = text.casefold()
        skipped = (r"(^|[\s:：])(skip|skipped|not run|not-run|not executed|not verified|pending|"
                   r"未执行|未验证|未跑|跳过|待执行|待验证)([\s:：,，;；]|$)")
        if re.search(skipped, lowered):
            return False
        result_pattern = (r"(\b(ok|pass|passes|passed|fail|fails|failed|success|successful|error)\b|"
                          r"exit\s*(?:code\s*)?[:=]?\s*\d+|通过|失败|成功|错误|"
                          r"\d+\s*(?:tests?\s*)?(?:passed|failed|通过|失败))")
        parts = re.split(r"->|=>", text, maxsplit=1)
        if len(parts) == 2:
            outcome = parts[1].strip(" \t.;,，。；:：")
            return bool(outcome) and bool(re.search(result_pattern, outcome.casefold()))
        return bool(re.search(result_pattern, lowered))

    def _check_choice(self, field: str, value: str, allowed: list[str]) -> None:
        if value not in allowed:
            raise TaskError(
                "invalid_value",
                f"{field} 必须是：{' / '.join(allowed)}",
                {"field": field, "value": value, "allowed": allowed},
            )
