"""任务级本机备份：只保存单张任务与它已有的报告，不扫描项目文件。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from datetime import datetime
from typing import Any

from task_manager import TaskError


class TaskBackup:
    def __init__(self, root_dir: str, reports_dir: str, tasks):
        self.root_dir = root_dir
        self.reports_dir = reports_dir
        self.tasks = tasks
        self.base = os.path.join(root_dir, "data", "backups", "tasks")

    def _path(self, backup_id: str) -> str:
        return os.path.join(self.base, backup_id)

    def _meta_path(self, backup_id: str) -> str:
        return os.path.join(self._path(backup_id), "backup.json")

    @staticmethod
    def _digest(path: str) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    def create(self, task_id: str, created_by: str = "manual") -> dict[str, Any]:
        task = self.tasks.get(task_id, include_deleted=True)
        if task is None:
            raise TaskError("not_found", f"任务不存在：{task_id}")
        if task.get("deleted_at"):
            raise TaskError("task_deleted", "已删除任务不能备份；请先恢复")
        backup_id = "bk-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        folder = self._path(backup_id)
        os.makedirs(folder, exist_ok=False)
        missing: list[str] = []
        report_file = None
        report_digest = None
        report_path = task.get("report_path")
        if report_path:
            source = report_path if os.path.isabs(report_path) else os.path.join(self.root_dir, report_path)
            if os.path.isfile(source) and os.path.getsize(source) <= 10 << 20:
                report_file = os.path.join(folder, "report.md")
                shutil.copy2(source, report_file)
                report_digest = self._digest(report_file)
            else:
                missing.append(report_path)
        task_copy = {k: v for k, v in task.items() if k not in ("baseline_json",)}
        meta = {
            "schema": 1,
            "backup_id": backup_id,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "created_by": created_by,
            "task": task_copy,
            "report_file": "report.md" if report_file else None,
            "report_sha256": report_digest,
            "report_original_path": report_path,
            "missing": missing,
        }
        with open(self._meta_path(backup_id), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=2)
        return meta

    def list(self) -> list[dict[str, Any]]:
        if not os.path.isdir(self.base):
            return []
        items = []
        for name in sorted(os.listdir(self.base), reverse=True):
            meta_path = self._meta_path(name)
            if not os.path.isfile(meta_path):
                continue
            try:
                with open(meta_path, "r", encoding="utf-8") as fh:
                    meta = json.load(fh)
                items.append({
                    "backup_id": meta.get("backup_id", name),
                    "created_at": meta.get("created_at"),
                    "task_id": (meta.get("task") or {}).get("task_id"),
                    "title": (meta.get("task") or {}).get("title"),
                    "project_id": (meta.get("task") or {}).get("project_id"),
                    "report_file": meta.get("report_file"),
                    "missing": meta.get("missing") or [],
                })
            except (OSError, ValueError):
                continue
        return items

    def get(self, backup_id: str) -> dict[str, Any]:
        path = self._meta_path(backup_id)
        if not os.path.isfile(path):
            raise TaskError("not_found", f"备份不存在：{backup_id}")
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def restore_preview(self, backup_id: str) -> dict[str, Any]:
        meta = self.get(backup_id)
        original = meta["task"]["task_id"]
        existing = self.tasks.get(original, include_deleted=True)
        return {
            "backup": meta,
            "original_task_id": original,
            "conflict": existing is not None,
            "existing": {
                "task_id": existing["task_id"],
                "status": existing["status"],
                "deleted_at": existing.get("deleted_at"),
                "archived_at": existing.get("archived_at"),
            } if existing else None,
            "mode": "new_task_id" if existing else "restore_task",
        }

    def restore(self, backup_id: str, confirm: bool = False) -> dict[str, Any]:
        preview = self.restore_preview(backup_id)
        if not confirm:
            return {"preview": preview, "restored": None}
        meta = preview["backup"]
        snapshot = meta["task"]
        project_id = snapshot.get("project_id")
        project = self.tasks.pm.get(project_id) if project_id else None
        if project is None:
            raise TaskError("unknown_project", f"备份所属项目未登记：{project_id}")
        notes = (snapshot.get("notes") or "").rstrip()
        notes += f"\n\n[备份恢复] 来源 {backup_id}（原编号 {snapshot.get('task_id')}，备份于 {meta.get('created_at')}）。"
        if preview["conflict"]:
            notes += " 原编号已被占用，已创建新任务编号，未覆盖现有记录。"
        task = self.tasks.create(
            project_id=project_id,
            title=(snapshot.get("title") or "未命名任务") + ("" if not preview["conflict"] else "（从备份恢复）"),
            description=snapshot.get("description") or "",
            priority=snapshot.get("priority") or "中",
            status=snapshot.get("status") or "待执行",
            assigned_agent=snapshot.get("assigned_agent") or "未指派",
            notes=notes,
            status_source="manual",
        )
        report_path = None
        if meta.get("report_file"):
            target_dir = os.path.join(self.reports_dir, task["task_id"])
            os.makedirs(target_dir, exist_ok=True)
            target = os.path.join(target_dir, f"restored-{backup_id}.md")
            if not os.path.exists(target):
                shutil.copy2(os.path.join(self._path(backup_id), meta["report_file"]), target)
            report_path = target
            self.tasks.update(task["task_id"], {"report_path": report_path})
            task = self.tasks.get(task["task_id"])
        return {"preview": preview, "restored": task, "report_path": report_path}
