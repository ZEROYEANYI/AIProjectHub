"""AI-HANDOFF 适配层。

只读接入现有交接机制：
- 扫描 requests/ 与 archive/ 下的任务包，以及配置里登记的单文件交接记录；
- 解析 STATUS.md / RETURN_TO_DSH.md / REQUEST.md / SNAPSHOT.md 的真实字段；
- 目录型任务包用“项目 + 包名”去重，requests/ 与 archive/ 之间移动不新增任务；
  单文件简报用“项目 + 规范化路径”去重。绝不修改、移动、重命名原文件。

新建请求时复刻现有命名规则与模板，并额外写入 ProjectHub 任务 ID；
生成前要求主仓工作区干净，失败不留半成品。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from database import handoff_identity, now_text
from git_reader import read_git, read_recent_commits

STATE_TO_STATUS = {
    "DRAFT": "待规划",
    "READY_FOR_CODEX": "待执行",
    "IN_CODEX": "进行中",
    "READY_FOR_DSH": "待审查",
    "CLOSED": "已完成",
}

STATE_TO_AGENT = {
    "DRAFT": "DSH",
    "READY_FOR_CODEX": "Codex",
    "IN_CODEX": "Codex",
    "READY_FOR_DSH": "DSH",
    "CLOSED": "DSH",
}

_STATE_RE = re.compile(r"^\s*State:\s*([A-Z_]+)\s*$", re.MULTILINE)
_REPORT_RE = re.compile(r"^\s*Report-State:\s*([A-Z_]+)\s*$", re.MULTILINE)
_HEAD_RE = re.compile(r"^\s*-\s*HEAD:\s*([0-9a-f]{7,40})\s*$", re.MULTILINE)
_BRANCH_RE = re.compile(r"^\s*-\s*Branch:\s*(\S+)\s*$", re.MULTILINE)
_WORKTREE_RE = re.compile(r"^\s*-\s*Worktree at capture:\s*(.+?)\s*$", re.MULTILINE)


class HandoffError(RuntimeError):
    def __init__(self, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _first_heading(path: str) -> str | None:
    for line in _read_text(path).splitlines():
        line = line.strip()
        if line.startswith("# "):
            value = line[2:].strip()
            if value and not re.fullmatch(r"\d{8}-\d+-\w+", value):
                return value
    return None


def _mtime(path: str) -> str | None:
    try:
        return datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M:%S")
    except OSError:
        return None


class HandoffAdapter:
    def __init__(self, project_manager, task_manager, db):
        self.pm = project_manager
        self.tasks = task_manager
        self.db = db

    # ---------- 扫描 ----------

    def scan(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for project in self.pm.projects:
            handoff_dir = project["handoff_dir"]
            if handoff_dir and os.path.isdir(handoff_dir):
                for folder in ("requests", "archive"):
                    base = os.path.join(handoff_dir, folder)
                    if not os.path.isdir(base):
                        continue
                    for name in sorted(os.listdir(base)):
                        path = os.path.join(base, name)
                        if name.startswith(".") or not os.path.isdir(path):
                            continue
                        item = self._parse_dir(project, path, folder)
                        if item:
                            items.append(item)
            for path in project["handoff_files"]:
                if path and os.path.isfile(path):
                    items.append(self._parse_file(project, path))
        # 同一身份只保留一条：requests/ 优先于 archive/，避免同一包暂时留在两处时重复导入。
        by_identity: dict[tuple[str, str], dict[str, Any]] = {}
        unique: list[dict[str, Any]] = []
        for item in items:
            key = (item["project_id"], item["identity_key"])
            kept = by_identity.get(key)
            if kept is None:
                by_identity[key] = item
                unique.append(item)
                continue
            if os.path.normcase(os.path.normpath(item["request_path"])) != os.path.normcase(
                os.path.normpath(kept["request_path"])
            ):
                kept.setdefault("duplicate_paths", []).append(item["request_path"])
        self._mark_conflicts(unique)
        return self._attach_known_ids(unique)

    def _conflict_rows(self) -> list[dict[str, Any]]:
        return self.db.list_conflicts()

    def _mark_conflicts(self, items: list[dict[str, Any]]) -> None:
        """把磁盘上的包与数据库中未解决的历史身份冲突对上号。

        冲突包不参与自动同步，也不附着到某一条旧记录上；handoff_id 使用
        身份派生的合成值，仅用于页面定位。真正的归并留给用户。
        """
        known = {
            (row["project_id"], row["identity_key"])
            for row in self._conflict_rows()
        }
        for item in items:
            if (item["project_id"], item["identity_key"]) in known:
                item["conflict"] = True
                item["handoff_id"] = self._hash_id(item["project_id"], item["identity_key"])

    def conflicts(self, project_id: str | None = None) -> list[dict[str, Any]]:
        """未解决冲突的可定位视图：项目、身份、涉及的历史记录与任务。"""
        result: list[dict[str, Any]] = []
        with self.db.connect() as conn:
            for row in self.db.list_conflicts(project_id):
                project = self.pm.get(row["project_id"])
                records = self.db.handoff_records_for_conflict(
                    row["project_id"], row["identity_key"], row["request_path"]
                )
                items = []
                seen: set[str] = set()
                for record in records:
                    if record["handoff_id"] in seen:
                        continue
                    seen.add(record["handoff_id"])
                    tasks = conn.execute(
                        "SELECT task_id, title, status, status_source, deleted_at "
                        "FROM tasks WHERE handoff_id = ? OR source_handoff = ? "
                        "ORDER BY task_id",
                        (record["handoff_id"], record["request_path"]),
                    ).fetchall()
                    items.append({
                        **record,
                        "path_exists": os.path.exists(record["request_path"]),
                        "tasks": [
                            {
                                "task_id": task["task_id"],
                                "title": task["title"],
                                "status": task["status"],
                                "status_source": task["status_source"],
                                "deleted": bool(task["deleted_at"]),
                            }
                            for task in tasks
                        ],
                    })
                result.append({
                    **row,
                    "project_name": project["name"] if project else row["project_id"],
                    "package": os.path.basename(os.path.normpath(row["request_path"])),
                    "path_exists": os.path.exists(row["request_path"]),
                    "records": items,
                })
        return result

    def _attach_known_ids(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """已有记录沿用数据库里的 handoff_id，避免升级后任务关联断裂。"""
        known: dict[tuple[str, str], str] = {}
        with self.db.connect() as conn:
            for row in conn.execute(
                "SELECT project_id, identity_key, handoff_id FROM handoffs "
                "WHERE identity_key IS NOT NULL"
            ):
                known[(row["project_id"], row["identity_key"])] = row["handoff_id"]
        for item in items:
            if item.get("conflict"):
                continue
            key = (item["project_id"], item["identity_key"])
            if key in known:
                item["handoff_id"] = known[key]
        return items

    def _parse_dir(self, project: dict[str, Any], path: str, folder: str) -> dict[str, Any] | None:
        status_file = os.path.join(path, "STATUS.md")
        request_file = os.path.join(path, "REQUEST.md")
        report_file = os.path.join(path, "RETURN_TO_DSH.md")
        snapshot_file = os.path.join(path, "SNAPSHOT.md")
        if not any(os.path.isfile(p) for p in (status_file, request_file)):
            return None

        status_text = _read_text(status_file) if os.path.isfile(status_file) else ""
        report_text = _read_text(report_file) if os.path.isfile(report_file) else ""
        snapshot_text = _read_text(snapshot_file) if os.path.isfile(snapshot_file) else ""
        state_match = _STATE_RE.search(status_text)
        report_match = _REPORT_RE.search(report_text)
        state = state_match.group(1) if state_match else None
        report_state = report_match.group(1) if report_match else None

        title = (
            _first_heading(request_file)
            or _first_heading(status_file)
            or os.path.basename(path)
        )
        derived = self._derive_status(state, report_state)
        files = [p for p in (status_file, request_file, report_file, snapshot_file) if os.path.isfile(p)]
        evidence_dir = os.path.join(path, "evidence")
        evidence = 0
        if os.path.isdir(evidence_dir):
            evidence = sum(
                1 for n in os.listdir(evidence_dir)
                if not n.startswith(".") and os.path.isfile(os.path.join(evidence_dir, n))
            )
        head = _HEAD_RE.search(snapshot_text)
        branch = _BRANCH_RE.search(snapshot_text)
        worktree = _WORKTREE_RE.search(snapshot_text)

        identity_key = handoff_identity("request", path)
        return {
            "handoff_id": self._hash_id(project["id"], identity_key),
            "identity_key": identity_key,
            "project_id": project["id"],
            "project_name": project["name"],
            "title": title,
            "kind": "request",
            "folder": folder,
            "request_path": path,
            "request_file": request_file if os.path.isfile(request_file) else None,
            "status_file": status_file if os.path.isfile(status_file) else None,
            "report_path": report_file if os.path.isfile(report_file) else None,
            "snapshot_path": snapshot_file if os.path.isfile(snapshot_file) else None,
            "status_text": state,
            "report_state": report_state,
            "derived_status": derived,
            "owner": self._owner_for(state),
            "evidence_count": evidence,
            "snapshot": {
                "head": head.group(1) if head else None,
                "branch": branch.group(1) if branch else None,
                "worktree": worktree.group(1) if worktree else None,
            },
            "updated_at": max((_mtime(p) or "" for p in files), default=_mtime(path)),
            "exists": True,
        }

    def _parse_file(self, project: dict[str, Any], path: str) -> dict[str, Any]:
        text = _read_text(path)
        state_match = _STATE_RE.search(text)
        report_match = _REPORT_RE.search(text)
        state = state_match.group(1) if state_match else None
        report_state = report_match.group(1) if report_match else None
        title = _first_heading(path) or os.path.basename(path)
        identity_key = handoff_identity("brief", path)
        return {
            "handoff_id": self._hash_id(project["id"], identity_key),
            "identity_key": identity_key,
            "project_id": project["id"],
            "project_name": project["name"],
            "title": title,
            "kind": "brief",
            "folder": "single-file",
            "request_path": path,
            "request_file": path,
            "status_file": None,
            "report_path": None,
            "snapshot_path": None,
            "status_text": state,
            "report_state": report_state,
            "derived_status": self._derive_status(state, report_state),
            "owner": self._owner_for(state),
            "evidence_count": 0,
            "snapshot": {"head": None, "branch": None, "worktree": None},
            "updated_at": _mtime(path),
            "exists": True,
        }

    def _derive_status(self, state: str | None, report_state: str | None) -> str:
        if state in STATE_TO_STATUS:
            return STATE_TO_STATUS[state]
        if report_state == "COMPLETE":
            # 有完成报告但没有状态文件：只能判为"待审查"，不能判为已完成
            return "待审查"
        return "待核实"

    def _owner_for(self, state: str | None) -> str:
        return STATE_TO_AGENT.get(state or "", "未指派")

    def _hash_id(self, project_id: str, identity_key: str) -> str:
        material = f"{project_id}|{identity_key}"
        return "hof-" + hashlib.sha1(material.encode("utf-8")).hexdigest()[:12]

    # ---------- 同步 ----------

    def sync(self) -> dict[str, Any]:
        items = self.scan()
        # 先取出所有未解决冲突：即使冲突包已不在磁盘上，也要在结果中持续提示，
        # 不能因为“扫描不到”就悄悄把它当成已消失。
        conflict_payload = self.conflicts()
        conflict_keys = {(c["project_id"], c["identity_key"]) for c in conflict_payload}
        imported = 0
        updated = 0
        existing = 0
        skipped = 0
        for item in items:
            key = (item["project_id"], item["identity_key"])
            if item.get("conflict") or key in conflict_keys:
                skipped += 1
                continue
            try:
                handoff, _is_new, old_report = self._upsert_handoff(item)
            except sqlite3.IntegrityError as exc:
                # 兜底：旧库可能存在未登记到 handoff_conflicts 的路径冲突。
                # 该条跳过并上报，不能让整批同步中断。
                skipped += 1
                conflict_payload.append({
                    "conflict_id": None,
                    "project_id": item["project_id"],
                    "project_name": item.get("project_name", item["project_id"]),
                    "identity_key": item["identity_key"],
                    "handoff_id": item["handoff_id"],
                    "request_path": item["request_path"],
                    "package": os.path.basename(os.path.normpath(item["request_path"])),
                    "path_exists": os.path.exists(item["request_path"]),
                    "detected_at": now_text(),
                    "resolved": 0,
                    "records": [],
                    "unregistered": True,
                    "reason": str(exc),
                })
                continue
            task = self._find_task(handoff, item)
            if task is None:
                task = self.tasks.create(
                    project_id=item["project_id"],
                    title=item["title"],
                    description=self._import_description(item),
                    priority="中",
                    status=item["derived_status"],
                    assigned_agent=item["owner"],
                    notes="从 AI-HANDOFF 自动导入（只读映射；原始文件未修改）。",
                    source_handoff=item["request_path"],
                    report_path=item["report_path"],
                    handoff_id=handoff["handoff_id"],
                    status_source="auto",
                )
                imported += 1
            else:
                existing += 1
                _, changed = self._sync_task(task, handoff, item, old_report)
                if changed:
                    updated += 1
        return {
            "scanned": len(items),
            "imported": imported,
            "updated": updated,
            "existing": existing,
            "skipped_conflicts": skipped,
            "conflict_count": len(conflict_payload),
            "conflicts": conflict_payload,
            "items": items,
        }

    def _find_task(self, handoff: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
        """按稳定身份找任务；兼容只关联了路径的旧任务，且包含已逻辑删除的任务。"""
        task = self.tasks.get_by_handoff(handoff["handoff_id"], include_deleted=True)
        if task is None:
            task = self.tasks.get_by_source(item["request_path"], include_deleted=True)
        return task

    def _same_path(self, left: str | None, right: str | None) -> bool:
        if not left or not right:
            return False
        return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))

    def _sync_task(
        self,
        task: dict[str, Any],
        handoff: dict[str, Any],
        item: dict[str, Any],
        old_report: str | None,
    ) -> tuple[dict[str, Any], bool]:
        """刷新任务与交接的关联；不覆盖人工状态，也不复活已删除任务。

        报告关联与自动状态更新分开：报告迟到时补链接，状态只跟随 status_source=auto。
        若任务已人工登记了另一份报告，保留人工路径。
        """
        if task.get("deleted_at"):
            return task, False

        updates: dict[str, Any] = {}
        if task.get("handoff_id") != handoff["handoff_id"]:
            updates["handoff_id"] = handoff["handoff_id"]
        if task.get("source_handoff") != item["request_path"]:
            updates["source_handoff"] = item["request_path"]

        new_report = item.get("report_path")
        if new_report:
            current = task.get("report_path")
            may_refresh = not current or self._same_path(current, old_report)
            if may_refresh and not self._same_path(current, new_report):
                updates["report_path"] = new_report

        if task.get("status_source") == "auto" and task.get("status") != item["derived_status"]:
            updates["status"] = item["derived_status"]

        if not updates:
            return task, False
        return self.tasks.update(task["task_id"], updates), True

    def _upsert_handoff(self, item: dict[str, Any]) -> tuple[dict[str, Any], bool, str | None]:
        """按稳定身份写入/刷新 handoffs 表。

        返回 (数据库中的记录, 是否新记录, 更新前的报告路径)。旧库中已存在的记录
        保留原 handoff_id，只更新当前路径和解析结果，任务关联不会断。
        """
        timestamp = now_text()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM handoffs WHERE project_id = ? AND identity_key = ?",
                (item["project_id"], item["identity_key"]),
            ).fetchone()
            if row is None:
                # 兼容尚未回填 identity_key 的记录：按路径认领，保留原 handoff_id。
                row = conn.execute(
                    "SELECT * FROM handoffs WHERE request_path = ?", (item["request_path"],)
                ).fetchone()
            if row is not None:
                old_report = row["report_path"]
                conn.execute(
                    "UPDATE handoffs SET project_id=?, identity_key=?, title=?, kind=?, request_path=?, "
                    "report_path=?, status_text=?, report_state=?, derived_status=?, updated_at=?, "
                    "last_seen_at=? WHERE handoff_id=?",
                    (
                        item["project_id"], item["identity_key"], item["title"], item["kind"],
                        item["request_path"], item["report_path"], item["status_text"],
                        item["report_state"], item["derived_status"], item["updated_at"],
                        timestamp, row["handoff_id"],
                    ),
                )
                conn.commit()
                fresh = conn.execute(
                    "SELECT * FROM handoffs WHERE handoff_id = ?", (row["handoff_id"],)
                ).fetchone()
                return dict(fresh), False, old_report

            conn.execute(
                "INSERT INTO handoffs(handoff_id, project_id, title, kind, request_path, report_path, "
                "status_text, report_state, derived_status, updated_at, last_seen_at, identity_key) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    item["handoff_id"], item["project_id"], item["title"], item["kind"],
                    item["request_path"], item["report_path"], item["status_text"],
                    item["report_state"], item["derived_status"], item["updated_at"],
                    timestamp, item["identity_key"],
                ),
            )
            conn.commit()
            fresh = conn.execute(
                "SELECT * FROM handoffs WHERE handoff_id = ?", (item["handoff_id"],)
            ).fetchone()
            return dict(fresh), True, None

    def import_one(self, handoff_id: str) -> dict[str, Any]:
        items = {item["handoff_id"]: item for item in self.scan()}
        item = items.get(handoff_id)
        if item is None:
            raise HandoffError("not_found", f"找不到交接记录：{handoff_id}")
        if item.get("conflict"):
            details = next(
                (
                    conflict for conflict in self.conflicts(item["project_id"])
                    if conflict["identity_key"] == item["identity_key"]
                ),
                {"identity_key": item["identity_key"], "records": []},
            )
            raise HandoffError(
                "handoff_conflict",
                "该交接包存在历史重复记录，已跳过导入；请人工核对后决定归并方式。",
                details,
            )
        # 同步和单条导入共用同一套身份规则与刷新逻辑。
        try:
            handoff, _is_new, old_report = self._upsert_handoff(item)
        except sqlite3.IntegrityError as exc:
            raise HandoffError(
                "handoff_conflict",
                "该交接包与已有记录路径冲突，已跳过导入；请人工核对。",
                {"identity_key": item["identity_key"], "request_path": item["request_path"], "reason": str(exc)},
            ) from exc
        task = self._find_task(handoff, item)
        created = False
        if task is None:
            task = self.tasks.create(
                project_id=item["project_id"],
                title=item["title"],
                description=self._import_description(item),
                priority="中",
                status=item["derived_status"],
                assigned_agent=item["owner"],
                notes="从 AI-HANDOFF 自动导入（只读映射；原始文件未修改）。",
                source_handoff=item["request_path"],
                report_path=item["report_path"],
                handoff_id=handoff["handoff_id"],
                status_source="auto",
            )
            created = True
        else:
            task, _ = self._sync_task(task, handoff, item, old_report)
        return {
            "created": created,
            "deleted": bool(task.get("deleted_at")),
            "task": task,
            "handoff": handoff,
        }

    def _import_description(self, item: dict[str, Any]) -> str:
        lines = [
            f"来源：{item['request_path']}",
            f"交接状态：{item['status_text'] or '无状态文件'}",
            f"报告状态：{item['report_state'] or '无报告文件'}",
        ]
        snapshot = item.get("snapshot") or {}
        if snapshot.get("head"):
            lines.append(f"快照 HEAD：{snapshot['head'][:12]}")
        if snapshot.get("branch"):
            lines.append(f"快照分支：{snapshot['branch']}")
        if snapshot.get("worktree"):
            lines.append(f"快照工作区：{snapshot['worktree']}")
        lines.append("")
        lines.append("由 ProjectHub 映射现有交接记录生成，仅描述来源，不代表实现进度。")
        return "\n".join(lines)

    # ---------- 新建请求 ----------

    def can_create(self, project: dict[str, Any]) -> tuple[bool, str | None]:
        if not project["handoff_dir"] or not os.path.isdir(project["handoff_dir"]):
            return False, "该项目未配置可用的 AI-HANDOFF 目录"
        if not project["handoff_template_dir"] or not os.path.isdir(project["handoff_template_dir"]):
            return False, "该项目未配置可用的 AI-HANDOFF 模板目录"
        if not project["repos"]:
            return False, "该项目没有可读取的 Git 仓库，无法生成快照"
        request_tpl = os.path.join(project["handoff_template_dir"], "REQUEST_TEMPLATE.md")
        return_tpl = os.path.join(project["handoff_template_dir"], "RETURN_TEMPLATE.md")
        if not os.path.isfile(request_tpl) or not os.path.isfile(return_tpl):
            return False, "模板目录缺少 REQUEST_TEMPLATE.md 或 RETURN_TEMPLATE.md"
        return True, None

    def create_request(self, task: dict[str, Any], overwrite_source: bool = False) -> dict[str, Any]:
        project = self.pm.get(task["project_id"])
        if project is None:
            raise HandoffError("unknown_project", f"未登记的项目：{task['project_id']}")
        ok, reason = self.can_create(project)
        if not ok:
            raise HandoffError("handoff_unavailable", reason or "无法创建交接请求")
        if task.get("source_handoff") and not overwrite_source:
            raise HandoffError(
                "already_linked",
                "该任务已经关联交接请求，不会重复生成",
                {"source_handoff": task["source_handoff"]},
            )

        primary_repo = project["repos"][0]["path"]
        git = read_git(primary_repo)
        if not git["available"] or not git["is_repo"]:
            raise HandoffError("git_unavailable", f"主仓不可用：{git['error']}", git)
        if git["dirty"]:
            raise HandoffError(
                "dirty_worktree",
                f"主仓工作区不干净（{git['change_count']} 项变更），沿用现有规则不生成交接请求。",
                {"change_count": git["change_count"], "preview": git["changes_preview"][:10]},
            )

        handoff_root = project["handoff_dir"]
        request_root = os.path.join(handoff_root, "requests")
        os.makedirs(request_root, exist_ok=True)
        new_id = self._new_handoff_id()
        final_dir = os.path.join(request_root, new_id)
        temp_dir = os.path.join(request_root, f".{new_id}.pending")
        if os.path.exists(final_dir):
            raise HandoffError("conflict", f"交接目录已存在：{final_dir}")

        created_at = datetime.now(timezone.utc)
        local_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        title = " ".join(str(task["title"]).splitlines()).strip()
        desc = (task.get("description") or "").strip()

        request_template = _read_text(os.path.join(project["handoff_template_dir"], "REQUEST_TEMPLATE.md"))
        return_template = _read_text(os.path.join(project["handoff_template_dir"], "RETURN_TEMPLATE.md"))
        request_body = (
            request_template.replace("{{ID}}", new_id).replace("{{TITLE}}", title)
            + "\n\n---\n\n## ProjectHub 任务\n\n"
            + f"- ProjectHub 任务 ID：`{task['task_id']}`\n"
            + f"- 项目：{project['name']}\n"
            + f"- 优先级：{task.get('priority') or '中'}\n"
            + f"- 创建时间（本地）：{local_time}\n"
            + f"- 执行 Agent：{task.get('assigned_agent') or '未指派'}\n\n"
            + "### 任务描述\n\n"
            + (desc or "（任务描述为空）")
            + "\n\n> 本文件由 ProjectHub 生成，沿用 AI-HANDOFF 现有模板；证据与复现细节由 DSH 在交接前补齐。\n"
        )
        return_body = return_template.replace("{{ID}}", new_id)
        status_body = (
            f"# {new_id}\n\n"
            "State: DRAFT\n"
            "Owner: DSH\n"
            f"ProjectHub-Task: {task['task_id']}\n\n"
            "由 ProjectHub 创建的任务包骨架。复核内容后把 State 改为 READY_FOR_CODEX 再交给 Codex；"
            "本节说明不参与机器解析。\n"
        )
        recent = read_recent_commits(primary_repo, 8)
        snapshot_body = "\n".join([
            f"# {new_id}",
            "",
            f"- UTC: {created_at.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3]}Z",
            f"- Branch: {git['branch']}",
            f"- HEAD: {git['head']}",
            "- Worktree at capture: clean",
            f"- ProjectHub task: {task['task_id']}",
            "",
            "## Recent commits",
            "",
            *[f"- {line}" for line in recent],
            "",
        ])

        try:
            os.makedirs(temp_dir)
            for name, body in (
                ("REQUEST.md", request_body),
                ("RETURN_TO_DSH.md", return_body),
                ("STATUS.md", status_body),
                ("SNAPSHOT.md", snapshot_body),
            ):
                with open(os.path.join(temp_dir, name), "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(body)
            os.makedirs(os.path.join(temp_dir, "evidence"))
            with open(os.path.join(temp_dir, "evidence", ".gitkeep"), "w", encoding="utf-8") as fh:
                fh.write("")
            os.rename(temp_dir, final_dir)
        except Exception as exc:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise HandoffError("write_failed", f"生成交接请求失败：{exc}") from exc

        # 登记到 handoffs 表并关联任务
        item = next((i for i in self.scan() if i["request_path"] == final_dir), None)
        handoff = self._upsert_handoff(item)[0] if item else None
        new_notes = (task.get("notes") or "").strip()
        note_line = f"AI-HANDOFF 请求：{final_dir}（由 ProjectHub 生成）"
        new_notes = f"{new_notes}\n{note_line}".strip() if note_line not in new_notes else new_notes
        updated_task = self.tasks.update(
            task["task_id"],
            {
                "source_handoff": final_dir,
                "handoff_id": handoff["handoff_id"] if handoff else None,
                "notes": new_notes,
            },
        )
        return {
            "handoff_id": handoff["handoff_id"] if handoff else None,
            "request_path": final_dir,
            "files": ["REQUEST.md", "RETURN_TO_DSH.md", "STATUS.md", "SNAPSHOT.md", "evidence/"],
            "task": updated_task,
        }

    def _new_handoff_id(self) -> str:
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%d-%H%M%S%f")[:-3]
        return f"{stamp}-{uuid.uuid4().hex[:12]}"
