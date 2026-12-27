"""ProjectHub 本地 Web 服务（Python 标准库）。

- 默认只监听 127.0.0.1；非回环地址必须显式 allow_remote=true。
- 所有写接口要求 Content-Type: application/json 与 X-ProjectHub: 1 请求头。
- 文件接口只允许访问配置中登记的项目根/文档/交接目录，并拒绝常见凭证路径。
- Git 仅只读；不启动任何 Agent，不访问外网。
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SRC_DIR)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from adapters.ai_handoff import HandoffAdapter, HandoffError  # noqa: E402
from collaboration import Collaboration, CollaborationError  # noqa: E402
from task_backup import TaskBackup  # noqa: E402
from database import Database  # noqa: E402
from project_manager import ConfigError, ProjectManager  # noqa: E402
from task_manager import TaskError, TaskManager  # noqa: E402

APP_NAME = "ProjectHub"
APP_VERSION = "1.6.0"
ENDPOINT_SCHEMA = 1
MAX_BODY = 1 << 20
MAX_INLINE_FILE = 10 << 20
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

DENY_PARTS = {".git", ".ssh", "__pycache__", "node_modules"}
DENY_NAMES = {
    ".env", ".env.local", ".env.production", "id_rsa", "id_ed25519",
    "credentials", "credentials.json", "secrets.json", "token.json",
}
DENY_SUFFIXES = (".pem", ".key", ".pfx", ".p12")


class App:
    def __init__(self, root_dir: str, config_path: str | None = None):
        self.root_dir = os.path.abspath(root_dir)
        self.config_path = os.path.abspath(config_path or os.path.join(self.root_dir, "config", "projects.json"))
        self.instance_id = uuid.uuid4().hex
        self.pm = ProjectManager(self.root_dir, self.config_path)
        self.db = Database(self.pm.database_path())
        self.tasks = TaskManager(self.db, self.pm)
        self.handoffs = HandoffAdapter(self.pm, self.tasks, self.db)
        self.collab = Collaboration(self.db, self.pm, self.tasks)
        self.scope_lock = threading.Lock()
        self.git_cache: dict[str, Any] = {}
        self.web_dir = os.path.join(self.root_dir, "web")
        self.reports_dir = os.path.join(self.root_dir, "data", "reports")
        self.task_backups = TaskBackup(self.root_dir, self.reports_dir, self.tasks)
        self.presence_at = 0.0
        self.focus_lock = threading.RLock()
        self.focus_path = os.path.join(self.root_dir, "data", "focus-requests.json")
        self.focus_requests: dict[str, dict[str, Any]] = {}
        self._load_focus_requests()

    def init(self) -> None:
        self.db.init()
        os.makedirs(self.reports_dir, exist_ok=True)

    # ---------- 通知定位请求：只投递一次，真正展示才回执 ----------

    def _load_focus_requests(self) -> None:
        try:
            with open(self.focus_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                self.focus_requests = {
                    str(k): v for k, v in data.items() if isinstance(v, dict) and v.get("request_id")
                }
        except (OSError, ValueError):
            self.focus_requests = {}

    def _save_focus_requests(self) -> None:
        os.makedirs(os.path.dirname(self.focus_path), exist_ok=True)
        tmp = self.focus_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.focus_requests, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.focus_path)

    def _prune_focus_requests(self) -> None:
        cutoff = time.time() - 24 * 3600
        for request_id, item in list(self.focus_requests.items()):
            if float(item.get("created_at") or 0) < cutoff and item.get("delivered_at"):
                self.focus_requests.pop(request_id, None)

    def focus_deliver(self, task_id: str, url: str, notification_id: str = "") -> dict[str, Any]:
        """登记一次通知点击；同一 notification_id 永远复用同一条未回执请求。"""
        with self.focus_lock:
            self._prune_focus_requests()
            notification_id = (notification_id or "").strip()[:160]
            if notification_id:
                for item in self.focus_requests.values():
                    if item.get("notification_id") == notification_id and not item.get("delivered_at"):
                        return {**item, "duplicate": True}
            else:
                now = time.time()
                for item in self.focus_requests.values():
                    if (item.get("task_id") == task_id and item.get("url") == url
                            and not item.get("delivered_at")
                            and now - float(item.get("created_at") or 0) <= 5):
                        return {**item, "duplicate": True}
            item = {
                "request_id": uuid.uuid4().hex,
                "task_id": task_id,
                "url": url,
                "notification_id": notification_id,
                "created_at": time.time(),
                "claimed_at": None,
                "claimed_by": "",
                "delivered_at": None,
                "delivery": "pending",
            }
            self.focus_requests[item["request_id"]] = item
            self._save_focus_requests()
            return {**item, "duplicate": False}

    def focus_claim(self, consumer: str) -> dict[str, Any] | None:
        """一次只把一条未回执请求交给一个页面；领取 30 秒未回执可被其他页面重领。"""
        with self.focus_lock:
            now = time.time()
            for item in sorted(self.focus_requests.values(), key=lambda x: float(x.get("created_at") or 0)):
                if item.get("delivered_at"):
                    continue
                claimed_at = item.get("claimed_at")
                if claimed_at and now - float(claimed_at) <= 30:
                    continue
                item["claimed_at"] = now
                item["claimed_by"] = (consumer or "")[:120]
                self._save_focus_requests()
                return item
        return None

    def focus_receipt(self, request_id: str, consumer: str, shown: bool) -> dict[str, Any] | None:
        with self.focus_lock:
            item = self.focus_requests.get(request_id)
            if not item:
                return None
            if item.get("delivered_at"):
                return {**item, "duplicate": True}
            if shown:
                item["delivered_at"] = time.time()
                item["delivery"] = "opened"
                item["claimed_by"] = (consumer or "")[:120]
            else:
                item["claimed_at"] = None
                item["delivery"] = "needs_review"
            self._save_focus_requests()
            return item

    def focus_pending(self) -> list[dict[str, Any]]:
        with self.focus_lock:
            return [
                {k: v for k, v in item.items() if k in (
                    "request_id", "task_id", "url", "created_at", "delivery", "claimed_by"
                )}
                for item in sorted(
                    self.focus_requests.values(), key=lambda x: float(x.get("created_at") or 0)
                )
                if not item.get("delivered_at")
            ]

    def allowed_file_roots(self) -> list[str]:
        roots = self.pm.allowed_file_roots()
        if self.reports_dir not in roots:
            roots.append(self.reports_dir)
        return roots

    # ---------- 组装视图 ----------

    def project_cards(self) -> list[dict[str, Any]]:
        stats = self.tasks.stats()
        latest = self.tasks.latest_map()
        cards = []
        for project in self.pm.public_projects(self.git_cache):
            pstats = stats["by_project"].get(project["id"], {"total": 0, "by_status": {}, "last_activity": None})
            activity = pstats.get("last_activity")
            for repo in project["repos"]:
                activity = _latest(activity, repo["git"].get("last_commit_time"))
            cards.append({
                **project,
                "task_counts": {
                    "total": pstats["total"],
                    "by_status": pstats["by_status"],
                    "in_progress": pstats["by_status"].get("进行中", 0),
                    "in_review": pstats["by_status"].get("待审查", 0),
                    "done": pstats["by_status"].get("已完成", 0),
                },
                "last_activity": activity,
                "latest_task_id": latest.get(project["id"]),
                "handoff_can_create": self.handoffs.can_create(
                    self.pm.get(project["id"])  # type: ignore[arg-type]
                )[0] if self.pm.get(project["id"]) else False,
            })
        return cards

    def overview(self) -> dict[str, Any]:
        stats = self.tasks.stats()
        return {
            "totals": {
                "projects": len(self.pm.projects),
                "tasks": stats["total"],
                "in_progress": stats["in_progress"],
                "in_review": stats["in_review"],
                "done": stats["done"],
            },
            "by_status": stats["by_status"],
            "projects": self.project_cards(),
            "recent": stats["recent"],
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def task_detail(self, task_id: str) -> dict[str, Any] | None:
        task = self.tasks.get(task_id)
        if task is None:
            return None
        project = self.pm.public_project(task["project_id"], self.git_cache)
        source = task.get("source_handoff")
        report = task.get("report_path")
        handoff = None
        with self.db.connect() as conn:
            if task.get("handoff_id"):
                row = conn.execute("SELECT * FROM handoffs WHERE handoff_id = ?", (task["handoff_id"],)).fetchone()
            elif source:
                row = conn.execute("SELECT * FROM handoffs WHERE request_path = ?", (source,)).fetchone()
            else:
                row = None
            handoff = dict(row) if row else None
        source_info = _file_info(source)
        if source_info["is_dir"]:
            source_info["request"] = _file_info(os.path.join(source, "REQUEST.md"))
        claim = self.collab.latest_claim(task_id)
        if claim:
            claim = {k: v for k, v in claim.items() if k not in ("baseline_json", "scopes_json")}
        return {
            "task": task,
            "project": project,
            "collaboration": {
                "scopes": self.collab.scopes_for_task(task_id),
                "comments": self.collab.list_comments(task_id, limit=50),
                "claim": claim,
            },
            "files": {
                "source_handoff": source_info,
                "report": _file_info(report),
            },
            "handoff": handoff,
            "allowed_actions": {
                "create_handoff": bool(
                    project and self.handoffs.can_create(self.pm.get(task["project_id"]))[0]  # type: ignore[arg-type]
                ),
            },
        }

    def handoff_list(self, project_id: str | None = None) -> list[dict[str, Any]]:
        items = self.handoffs.scan()
        if project_id:
            items = [i for i in items if i["project_id"] == project_id]
        for item in items:
            # 按稳定身份找任务；已逻辑删除的任务仍显示为“已导入”，避免再次导入。
            task = self.tasks.get_by_handoff(item["handoff_id"], include_deleted=True)
            if task is None:
                task = self.tasks.get_by_source(item["request_path"], include_deleted=True)
            item["imported"] = task is not None
            item["task_id"] = task["task_id"] if task else None
            item["task_status"] = task["status"] if task else None
            item["task_status_source"] = task["status_source"] if task else None
            item["task_deleted"] = bool(task and task.get("deleted_at"))
            item["report_exists"] = bool(item.get("report_path") and os.path.isfile(item["report_path"]))
            item["request_exists"] = os.path.exists(item["request_path"])
            item["can_import"] = not item.get("conflict") and task is None
        return items


class ProjectHubHandler(BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}/{APP_VERSION}"
    app: App  # 由 make_server 注入到子类

    # ---------- HTTP 入口 ----------

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def log_message(self, fmt: str, *args: Any) -> None:
        logging.info("%s - %s", self.address_string(), fmt % args)

    def _dispatch(self, method: str) -> None:
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query)
            if path.startswith("/api/"):
                self._api(method, path, query)
            elif method == "GET":
                self._static(path)
            else:
                self._json(405, {"ok": False, "error": {"code": "method_not_allowed", "message": "不支持的请求方法"}})
        except TaskError as exc:
            if exc.code in ("delete_disabled", "delete_not_approved"):
                status = 403
            elif exc.code in (
                "version_conflict", "status_conflict", "already_claimed", "not_assignable",
                "invalid_state", "conflict", "report_operation_conflict",
                "instance_mismatch", "project_mismatch", "task_mismatch",
                "already_deleted", "not_deleted", "task_in_progress",
            ):
                status = 409
            else:
                status = 400
            self._json(status, {"ok": False, "error": {"code": exc.code, "message": exc.message, "details": exc.details}})
        except CollaborationError as exc:
            status = 409 if exc.code in (
                "scope_conflict", "scope_required", "scope_violation", "conflict",
                "comment_conflict", "comment_forbidden"
            ) else 400
            self._json(status, {"ok": False, "error": {
                "code": exc.code, "message": exc.message, "details": exc.details}})
        except HandoffError as exc:
            status = 404 if exc.code == "not_found" else (
                409 if exc.code in ("dirty_worktree", "already_linked", "handoff_conflict") else 400
            )
            self._json(status, {"ok": False, "error": {"code": exc.code, "message": exc.message, "details": exc.details}})
        except BrokenPipeError:
            pass
        except Exception as exc:  # 兜底：服务器不能因单个请求崩掉
            logging.error("未处理异常 %s %s: %s\n%s", method, self.path, exc, traceback.format_exc())
            self._json(500, {"ok": False, "error": {"code": "internal_error", "message": str(exc)}})

    # ---------- API ----------

    def _api(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        app = self.app
        if method not in ("GET", "POST", "PATCH", "DELETE"):
            return self._json(405, {"ok": False, "error": {"code": "method_not_allowed", "message": "不支持的请求方法"}})
        parts = [p for p in path.strip("/").split("/") if p]

        if method == "GET" and path == "/api/health":
            return self._json(200, {
                "ok": True,
                "app": APP_NAME,
                "version": APP_VERSION,
                "instance_id": app.instance_id,
                "root_dir": app.root_dir,
                "pid": os.getpid(),
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "database": app.db.health(),
                "config": app.config_path,
                "reports_dir": app.reports_dir,
                "projects": [p["id"] for p in app.pm.projects],
            })

        if method == "POST" and path == "/api/presence":
            app.presence_at = time.time()
            return self._json(200, {"ok": True, "focus_pending": app.focus_pending()})

        if method == "GET" and path == "/api/focus/pending":
            return self._json(200, {"ok": True, "pending": app.focus_pending()})

        if method == "POST" and path == "/api/focus/claim":
            body = self._body()
            request = app.focus_claim(str(body.get("consumer") or ""))
            return self._json(200, {"ok": True, "request": request})

        if method == "POST" and path == "/api/focus/receipt":
            body = self._body()
            request_id = str(body.get("request_id") or "").strip()
            shown = body.get("shown")
            if not request_id or not isinstance(shown, bool):
                raise TaskError("invalid_receipt", "request_id 与 shown 必填")
            item = app.focus_receipt(request_id, str(body.get("consumer") or ""), shown)
            if item is None:
                return self._not_found("定位请求不存在或已过期")
            return self._json(200, {"ok": True, "request": item})

        if method == "POST" and path == "/api/focus":
            body = self._body()
            task_id = str(body.get("task_id") or "").strip()[:120]
            url = str(body.get("url") or "").strip()
            if url and not (url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:")):
                raise TaskError("invalid_notification", "url 只允许本机地址")
            if not url:
                raise TaskError("invalid_notification", "url 不能为空")
            page_available = time.time() - app.presence_at <= 15
            item = app.focus_deliver(task_id, url, str(body.get("notification_id") or ""))
            return self._json(200, {
                "ok": True,
                "focused": page_available,
                "page_available": page_available,
                "accepted": True,
                "request_id": item["request_id"],
                "duplicate": bool(item.get("duplicate")),
            })

        if method == "POST" and path == "/api/notify":
            body = self._body()
            title = str(body.get("title") or "").strip()[:80]
            message = str(body.get("body") or "").strip()[:240]
            url = str(body.get("url") or "").strip()
            if not title or not message:
                raise TaskError("invalid_notification", "title 与 body 不能为空")
            if url and not (url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:")):
                raise TaskError("invalid_notification", "url 只允许本机地址")
            shown = _show_desktop_toast(app.root_dir, title, message, url)
            return self._json(200, {"ok": True, "desktop": shown})

        if method == "GET" and path == "/api/overview":
            return self._json(200, {"ok": True, **app.overview()})

        if method == "GET" and path == "/api/settings":
            return self._json(200, {"ok": True, "settings": {
                "task_policy": app.pm.task_policy(),
                "agents": app.pm.agent_list(),
            }})

        if method == "GET" and path == "/api/agents":
            return self._json(200, {"ok": True, "agents": app.pm.agent_list()})

        if method == "POST" and path == "/api/agents":
            body = self._body()
            try:
                agent = app.pm.add_agent(str(body.get("name") or ""), str(body.get("note") or ""))
            except ConfigError as exc:
                raise TaskError("invalid_agent", str(exc)) from exc
            return self._json(201, {"ok": True, "agent": agent})

        if method == "PATCH" and len(parts) == 3 and parts[:2] == ["api", "agents"]:
            body = self._body()
            name = body.get("name")
            enabled = body.get("enabled")
            if name is None and enabled is None:
                raise TaskError("invalid_agent", "至少提供 name 或 enabled")
            try:
                agent = app.pm.update_agent(
                    parts[2],
                    name=str(name) if name is not None else None,
                    enabled=enabled,
                )
            except ConfigError as exc:
                raise TaskError("invalid_agent", str(exc)) from exc
            return self._json(200, {"ok": True, "agent": agent})

        if method == "GET" and path == "/api/projects":
            return self._json(200, {"ok": True, "projects": app.project_cards()})

        if method == "GET" and len(parts) == 3 and parts[:2] == ["api", "projects"]:
            project = app.pm.public_project(parts[2], app.git_cache)
            if project is None:
                return self._not_found("未登记的项目")
            stats = app.tasks.stats()["by_project"].get(parts[2], {"total": 0, "by_status": {}, "last_activity": None})
            latest = app.tasks.latest(parts[2])
            return self._json(200, {
                "ok": True,
                "project": {**project, "task_counts": stats, "latest_task": latest},
            })

        if method == "GET" and path == "/api/tasks":
            tasks = app.tasks.list(
                project_id=_q(query, "project_id"),
                status=_q(query, "status"),
                priority=_q(query, "priority"),
                agent=_q(query, "agent"),
                query=_q(query, "q"),
                limit=int(_q(query, "limit") or 500),
                offset=int(_q(query, "offset") or 0),
                deleted_only=str(_q(query, "deleted_only") or "").lower() in ("1", "true"),
                archived_only=str(_q(query, "archived") or "").lower() in ("1", "true"),
            )
            latest = app.tasks.latest_map()
            return self._json(200, {
                "ok": True,
                "count": len(tasks),
                "tasks": tasks,
                "latest_by_project": latest,
                "latest_task_id": latest.get(_q(query, "project_id") or ""),
            })

        if method == "PATCH" and path == "/api/settings":
            body = self._body()
            raw = body.get("task_policy")
            if not isinstance(raw, dict):
                raise TaskError("invalid_settings", "settings.task_policy 必须是对象")
            allowed = {"allow_unregistered_projects", "allow_ai_delete", "require_scopes", "allow_desktop_notifications"}
            unknown = set(raw) - allowed
            if unknown:
                raise TaskError("invalid_settings", f"未知的任务策略开关：{', '.join(sorted(unknown))}")
            values = {key: raw[key] for key in allowed if key in raw}
            if not values:
                raise TaskError("invalid_settings", "至少提供一个任务策略开关")
            for key, value in values.items():
                if not isinstance(value, bool):
                    raise TaskError("invalid_settings", f"settings.task_policy.{key} 必须是布尔值")
            try:
                policy = app.pm.save_task_policy(
                    allow_unregistered_projects=values.get("allow_unregistered_projects"),
                    allow_ai_delete=values.get("allow_ai_delete"),
                    require_scopes=values.get("require_scopes"),
                    allow_desktop_notifications=values.get("allow_desktop_notifications"),
                )
            except ConfigError as exc:
                raise TaskError("invalid_settings", str(exc)) from exc
            return self._json(200, {"ok": True, "settings": {
                "task_policy": policy,
                "agents": app.pm.agent_list(),
            }})

        if method == "POST" and path == "/api/tasks":
            body = self._body()
            project_id = str(body.get("project_id") or "").strip()
            meta = body.get("project")
            if meta is not None and not isinstance(meta, dict):
                raise TaskError("invalid_project", "project 必须是对象")
            meta_dict = dict(meta or {})
            meta_id = str(meta_dict.get("id") or project_id).strip()
            if project_id and meta_id != project_id:
                raise TaskError("invalid_project", "project_id 与 project.id 不一致")
            if meta_dict:
                meta_dict["id"] = meta_id

            # 先做任务字段校验，避免校验失败时已经写入了自动登记项目。
            task_policy = app.pm.task_policy()
            scope_policy = str(body.get("scope_policy") or
                               ("required" if task_policy.get("require_scopes") else "legacy"))
            requested_tier = body.get("review_tier") if "review_tier" in body else body.get("delivery_mode")
            validated = app.tasks.validate_new(
                title=str(body.get("title") or ""),
                description=str(body.get("description") or ""),
                priority=str(body.get("priority") or "中"),
                status=str(body.get("status") or "待执行"),
                assigned_agent=str(body.get("assigned_agent") or "未指派"),
                scope_policy=scope_policy,
                review_tier=requested_tier,
            )
            policy = task_policy["allow_unregistered_projects"]
            resolved_id = project_id
            added_project_id = None
            try:
                if not app.pm.get(resolved_id):
                    if meta_dict:
                        if not meta_id:
                            raise TaskError("invalid_project", "自动登记项目需要 project.id")
                        try:
                            project, created = app.pm.add_project(meta_dict, return_created=True)
                        except ConfigError as exc:
                            raise TaskError("invalid_project", str(exc)) from exc
                        resolved_id = project["id"]
                        if created:
                            added_project_id = resolved_id
                    elif not policy:
                        raise TaskError(
                            "project_required",
                            f"未登记的项目：{project_id or '(空)'}。当前策略不允许无项目任务；"
                            "请提供 project 元数据（至少 id/name/code_prefix/root，root 必须真实存在）"
                            "以便自动登记，或在设置中允许无项目任务。",
                        )
                task = app.tasks.create(
                    project_id=resolved_id,
                    title=validated["title"],
                    description=validated["description"],
                    priority=validated["priority"],
                    status=validated["status"],
                    assigned_agent=validated["assigned_agent"],
                    notes=str(body.get("notes") or ""),
                    report_path=(str(body["report_path"]) if body.get("report_path") else None),
                    allow_unknown_project=policy,
                    code_prefix=(str(body["code_prefix"]) if body.get("code_prefix") else None),
                    scope_policy=validated["scope_policy"],
                    review_tier=validated["review_tier"],
                )
            except Exception:
                # 只撤销本次请求新建的项目；其他并发配置修改与既有项目保持不变。
                if added_project_id:
                    try:
                        app.pm.remove_project(added_project_id)
                    except Exception:
                        logging.exception("回滚自动登记项目失败：%s", added_project_id)
                raise
            return self._json(201, {"ok": True, "task": task})

        # ---------- 协作：范围 / 讨论 / 测试复用 ----------
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "scopes" and method == "GET":
            task_id = parts[2].upper()
            task = app.tasks.get(task_id)
            if task is None:
                return self._not_found(f"任务不存在：{task_id}")
            return self._json(200, {
                "ok": True,
                "scopes": app.collab.scopes_for_task(task_id),
                "claim": app.collab.latest_claim(task_id),
                "out_of_scope": app.collab.out_of_scope(task_id),
            })

        if (len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[3] == "scopes"
                and parts[4] in ("check", "register", "release") and method == "POST"):
            task_id = parts[2].upper()
            task = app.tasks.get(task_id)
            if task is None:
                return self._not_found(f"任务不存在：{task_id}")
            body = self._body()
            if parts[4] == "release":
                count = app.collab.release(task_id, str(body.get("reason") or "人工释放"))
                return self._json(200, {"ok": True, "released": count,
                                        "scopes": app.collab.scopes_for_task(task_id)})
            specs = body.get("scopes")
            if not isinstance(specs, list):
                raise CollaborationError("invalid_scope", "scopes 必须是数组")
            normalized = app.collab.normalize_scopes(task["project_id"], specs)
            conflicts = app.collab.check(task["project_id"], normalized, task_id)
            if parts[4] == "check":
                return self._json(200, {"ok": True, "scopes": normalized, "conflicts": conflicts})
            if conflicts:
                raise CollaborationError("scope_conflict", "修改范围与正在执行的任务重叠。",
                                         {"conflicts": conflicts})
            scopes = app.collab.register(task_id, specs)
            return self._json(201, {"ok": True, "scopes": scopes, "conflicts": []})

        if (len(parts) == 5 and parts[:2] == ["api", "tasks"]
                and parts[3] == "comments"):
            if method != "PATCH":
                raise TaskError("method_not_allowed", "该接口只支持 PATCH", {"method": method})
            task_id = parts[2].upper()
            task = app.tasks.get(task_id)
            if task is None:
                return self._not_found(f"任务不存在：{task_id}")
            body = self._body()
            expected_version = body.get("expected_version")
            if expected_version is not None:
                try:
                    expected_version = int(expected_version)
                except (TypeError, ValueError) as exc:
                    raise CollaborationError("invalid_comment", "expected_version 必须是整数。") from exc
            comment = app.collab.update_comment(
                task_id, parts[4], str(body.get("author") or "用户"),
                str(body.get("body") or ""),
                expected_updated_at=str(body.get("expected_updated_at") or "") or None,
                expected_version=expected_version,
            )
            return self._json(200, {"ok": True, "comment": comment})

        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "comments":
            task_id = parts[2].upper()
            task = app.tasks.get(task_id)
            if task is None:
                return self._not_found(f"任务不存在：{task_id}")
            if method == "GET":
                return self._json(200, {"ok": True,
                                        "comments": app.collab.list_comments(
                                            task_id, limit=int((query.get("limit") or ["50"])[0]))})
            if method == "POST":
                body = self._body()
                comment = app.collab.add_comment(
                    task_id,
                    body=str(body.get("body") or ""),
                    kind=str(body.get("kind") or "question"),
                    author=str(body.get("author") or "用户"),
                    related_task_id=str(body.get("related_task_id") or "") or None,
                )
                return self._json(201, {"ok": True, "comment": comment})

        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "verifications":
            task_id = parts[2].upper()
            task = app.tasks.get(task_id)
            if task is None:
                return self._not_found(f"任务不存在：{task_id}")
            if method == "GET":
                return self._json(200, {"ok": True, **app.collab.verification_status(task_id)})
            if method == "POST":
                body = self._body()
                evidence = str(body.get("evidence_path") or "").strip()
                if evidence:
                    self._check_existing_path(evidence, "invalid_evidence", "证据路径不存在或不在允许读取的目录内")
                run = app.collab.record_verification(task_id, {**body, "evidence_path": evidence})
                return self._json(201, {"ok": True, "run": run})

        if method == "GET" and len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "test-commands":
            project_id = parts[2]
            if not app.pm.get(project_id):
                return self._not_found("未登记的项目")
            return self._json(200, {"ok": True, "commands": app.collab.list_commands(project_id),
                                    "config": app.collab.verification_config(project_id)})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "test-commands":
            project_id = parts[2]
            body = self._body()
            command = app.collab.add_command(
                project_id, str(body.get("name") or ""), str(body.get("command") or ""),
                cwd=str(body.get("cwd") or ""), owner=str(body.get("owner") or ""),
            )
            return self._json(201, {"ok": True, "command": command})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "verification-owner":
            project_id = parts[2]
            body = self._body()
            config = app.collab.set_integration_owner(project_id, str(body.get("owner") or ""))
            return self._json(200, {"ok": True, "config": config})

        if len(parts) == 3 and parts[:2] == ["api", "tasks"]:
            task_id = parts[2].upper()
            if method == "GET":
                detail = app.task_detail(task_id)
                if detail is None:
                    return self._not_found(f"任务不存在：{task_id}")
                return self._json(200, {"ok": True, **detail})
            if method == "PATCH":
                body = self._body()
                editable = {
                    k: body[k] for k in (
                        "title", "description", "priority", "status", "assigned_agent",
                        "notes", "report_path", "review_tier", "scope_policy", "rework_note",
                    ) if k in body
                }
                if "delivery_mode" in body and "review_tier" not in body:
                    editable["review_tier"] = body["delivery_mode"]
                if not editable:
                    raise TaskError("empty_update", "没有可更新的字段")
                expected = _optional_int(body, "expected_revision")
                expected_status = str(body.get("expected_status") or "").strip()
                if expected_status:
                    current = app.tasks.get(task_id)
                    if current is None:
                        return self._not_found(f"任务不存在：{task_id}")
                    if current["status"] != expected_status:
                        raise TaskError(
                            "status_conflict",
                            "任务状态已被其他客户端修改，请刷新后再试",
                            {
                                "expected_status": expected_status,
                                "current_status": current["status"],
                                "current_revision": current["revision"],
                            },
                        )
                task = app.tasks.update(task_id, editable, expected_revision=expected)
                if task["status"] in ("已完成", "已取消"):
                    app.collab.release(task_id, f"任务状态变为{task['status']}")
                return self._json(200, {"ok": True, "task": task})
            if method == "DELETE":
                if self.headers.get("X-ProjectHub") != "1":
                    raise TaskError("missing_header", "写接口需要 X-ProjectHub: 1 请求头")
                actor = (self.headers.get("X-ProjectHub-Actor") or "AI").strip().lower()
                deleted_by = "manual" if actor in ("manual", "user", "human") else "AI"
                task = app.tasks.delete(task_id, deleted_by=deleted_by)
                return self._json(200, {"ok": True, "deleted": task})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "approve":
            task_id = parts[2].upper()
            body = self._body()
            current = app.tasks.get(task_id)
            if current is None:
                return self._not_found(f"任务不存在：{task_id}")
            project_id = str(body.get("project_id") or current["project_id"])
            scope = body.get("scope") if isinstance(body.get("scope"), dict) else {}
            approval = app.tasks.approve(
                task_id,
                instance_id=app.instance_id,
                project_id=project_id,
                workspace=str(body.get("workspace") or ""),
                git_root=str(body.get("git_root") or ""),
                revision=_optional_int(body, "expected_revision") or 0,
                scope=scope,
            )
            return self._json(201, {"ok": True, "approval": approval})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "rework":
            task_id = parts[2].upper()
            body = self._body()
            task = app.tasks.rework(
                task_id,
                str(body.get("note") or ""),
                _optional_int(body, "expected_revision"),
            )
            return self._json(200, {"ok": True, "task": task})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "claim":
            task_id = parts[2].upper()
            body = self._body()
            expected = _optional_int(body, "expected_revision")
            with app.scope_lock:
                current = app.tasks.get(task_id)
                if current is None:
                    return self._not_found(f"任务不存在：{task_id}")
                scopes = app.collab.scopes_for_task(task_id)
                if not scopes and current.get("scope_policy") == "required":
                    raise CollaborationError("scope_required", "该任务要求先声明修改范围，不能直接领取。")
                if scopes:
                    conflicts = app.collab.check(current["project_id"], scopes, task_id)
                    if conflicts:
                        raise CollaborationError(
                            "scope_conflict", "修改范围与正在执行的任务重叠。",
                            {"conflicts": conflicts},
                        )
                task, duplicate = app.tasks.claim(
                    task_id,
                    expected,
                    operation_id=str(body.get("operation_id") or ""),
                    agent=str(body.get("agent") or "DSH"),
                    approval_id=str(body.get("approval_id") or "") or None,
                    workspace=str(body.get("workspace") or ""),
                    instance_id=app.instance_id,
                )
                if not duplicate:
                    app.collab.capture_claim(
                        task,
                        workspace=str(body.get("workspace") or ""),
                        instance_id=app.instance_id,
                        operation_id=str(body.get("operation_id") or ""),
                    )
            return self._json(200, {"ok": True, "task": task, "duplicate": duplicate})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "report":
            task_id = parts[2].upper()
            body = self._body()
            report_path = str(body.get("report_path") or "").strip()
            evidence_raw = body.get("evidence") or []
            if not isinstance(evidence_raw, list):
                raise TaskError("invalid_evidence", "evidence 必须是路径数组")
            evidence = [str(item).strip() for item in evidence_raw if str(item).strip()]
            self._check_existing_path(report_path, "invalid_report", "报告文件不存在或不在允许读取的目录内")
            for item in evidence:
                self._check_existing_path(item, "invalid_evidence", f"证据路径不存在或不在允许读取的目录内：{item}")
            violations = app.collab.out_of_scope(task_id)
            allow_out = bool(body.get("allow_out_of_scope"))
            if violations and not allow_out:
                raise CollaborationError(
                    "scope_violation",
                    "回交检测到修改范围之外的路径；确认后可用 allow_out_of_scope=true 放行。",
                    {"violations": violations},
                )
            note = str(body.get("note") or "")
            if violations and allow_out:
                note = (note + "\n" if note else "") + "越界放行：" + "；".join(
                    f"{v['repo_key']}:{v['path']}({v['change']})" for v in violations
                )
            task, duplicate = app.tasks.report(
                task_id,
                operation_id=str(body.get("operation_id") or ""),
                expected_revision=_optional_int(body, "expected_revision"),
                summary=str(body.get("summary") or ""),
                report_path=report_path,
                evidence=evidence,
                status=str(body.get("status") or "待审查"),
                note=note,
                checks=[str(c) for c in (body.get("checks") or body.get("tests") or []) if str(c).strip()],
                approval_id=str(body.get("approval_id") or "") or None,
                workspace=str(body.get("workspace") or ""),
                instance_id=app.instance_id,
                project_review_tier=str((app.pm.get((app.tasks.get(task_id) or {}).get("project_id") or "") or {}).get("review_tier") or "lightweight"),
            )
            if not duplicate:
                app.collab.release(task_id, "回交待审查")
            return self._json(200, {"ok": True, "task": task, "duplicate": duplicate})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "delete":
            task_id = parts[2].upper()
            body = self._body()
            if not app.pm.task_policy().get("allow_ai_delete"):
                raise TaskError(
                    "delete_disabled",
                    "「允许 AI 在明确授权后删除任务」开关未开启；请由用户或管理员在设置中开启",
                )
            deleted, duplicate = app.tasks.delete_authorized(
                task_id,
                body.get("approval"),
                str(body.get("operation_id") or ""),
                app.instance_id,
            )
            return self._json(200, {"ok": True, "deleted": deleted, "duplicate": duplicate})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "restore":
            task_id = parts[2].upper()
            self._body()
            task = app.tasks.restore(task_id)
            return self._json(200, {"ok": True, "task": task})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "backup":
            task_id = parts[2].upper()
            self._body()
            backup = app.task_backups.create(task_id, "manual")
            return self._json(201, {"ok": True, "backup": backup})

        if method == "GET" and path == "/api/task-backups":
            return self._json(200, {"ok": True, "backups": app.task_backups.list()})

        if method == "GET" and len(parts) == 3 and parts[:2] == ["api", "task-backups"]:
            return self._json(200, {"ok": True, "backup": app.task_backups.get(parts[2])})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "task-backups"] and parts[3] == "restore":
            body = self._body()
            result = app.task_backups.restore(parts[2], bool(body.get("confirm")))
            return self._json(200, {"ok": True, **result})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "archive":
            task_id = parts[2].upper()
            body = self._body()
            archived = body.get("archived", True)
            if not isinstance(archived, bool):
                raise TaskError("invalid_archived", "archived 必须是布尔值")
            task = app.tasks.set_archived(
                task_id,
                archived,
                expected_revision=_optional_int(body, "expected_revision"),
            )
            return self._json(200, {"ok": True, "task": task})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "handoff":
            task_id = parts[2].upper()
            task = app.tasks.get(task_id)
            if task is None:
                return self._not_found(f"任务不存在：{task_id}")
            body = self._body()
            result = app.handoffs.create_request(task, overwrite_source=bool(body.get("overwrite_source")))
            return self._json(201, {"ok": True, **result})

        if method == "GET" and path == "/api/handoffs":
            project_id = _q(query, "project_id")
            items = app.handoff_list(project_id)
            conflicts = app.handoffs.conflicts(project_id)
            return self._json(200, {
                "ok": True,
                "count": len(items),
                "handoffs": items,
                "conflicts": conflicts,
                "conflict_count": len(conflicts),
            })

        if method == "POST" and path == "/api/handoffs/sync":
            result = app.handoffs.sync()
            return self._json(200, {"ok": True, **result})

        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "handoffs"] and parts[3] == "import":
            result = app.handoffs.import_one(parts[2])
            return self._json(200 if not result["created"] else 201, {"ok": True, **result})

        if method == "GET" and path == "/api/file":
            return self._file(_q(query, "path"))

        return self._not_found(f"未知接口：{method} {path}")

    def _file(self, raw_path: str | None) -> None:
        if not raw_path:
            return self._json(400, {"ok": False, "error": {"code": "missing_path", "message": "缺少 path 参数"}})
        target = os.path.realpath(raw_path)
        if not os.path.exists(target):
            return self._not_found("文件不存在")
        if not os.path.isfile(target):
            return self._json(400, {"ok": False, "error": {"code": "not_a_file", "message": "不是文件"}})
        if not self._is_allowed_file(target):
            return self._json(403, {"ok": False, "error": {"code": "forbidden_path", "message": "该路径不在允许读取的目录内"}})
        size = os.path.getsize(target)
        if size > MAX_INLINE_FILE:
            return self._json(413, {"ok": False, "error": {"code": "file_too_large", "message": f"文件超过 {MAX_INLINE_FILE // (1 << 20)} MB"}})
        mime, _ = mimetypes.guess_type(target)
        if target.lower().endswith((".md", ".txt", ".json", ".log", ".yml", ".yaml", ".cs", ".py", ".gd", ".ps1")) or not mime:
            mime = "text/plain; charset=utf-8"
        try:
            with open(target, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            return self._json(500, {"ok": False, "error": {"code": "read_failed", "message": str(exc)}})
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if not mime.startswith("text/") and not mime.startswith("image/"):
            self.send_header("Content-Disposition", f'inline; filename="{os.path.basename(target)}"')
        self.end_headers()
        self.wfile.write(data)

    def _is_allowed_file(self, target: str) -> bool:
        parts = {p.lower() for p in target.replace("/", "\\").split("\\")}
        if parts & DENY_PARTS:
            return False
        if _denied_name(target):
            return False
        return self._under_allowed_root(target)

    def _under_allowed_root(self, target: str) -> bool:
        for root in self.app.allowed_file_roots():
            try:
                if os.path.commonpath([os.path.realpath(root), target]) == os.path.realpath(root):
                    return True
            except ValueError:
                continue
        return False

    def _check_existing_path(self, path: str, code: str, message: str) -> None:
        """回交路径必须真实存在，且落在允许读取/写入的目录内。"""
        if not path:
            raise TaskError(code, message)
        target = os.path.realpath(path)
        if not os.path.exists(target) or not self._is_allowed_file(target):
            raise TaskError(code, message)

    # ---------- 静态页面 ----------

    def _static(self, path: str) -> None:
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        if rel.startswith("api/"):
            return self._not_found("未知接口")
        target = os.path.realpath(os.path.join(self.app.web_dir, rel))
        web_root = os.path.realpath(self.app.web_dir)
        if os.path.commonpath([web_root, target]) != web_root or not os.path.isfile(target):
            return self._not_found("页面不存在")
        mime, _ = mimetypes.guess_type(target)
        mime = mime or "application/octet-stream"
        if mime.startswith("text/") or mime in ("application/javascript", "application/json"):
            mime += "; charset=utf-8"
        with open(target, "rb") as fh:
            data = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    # ---------- 辅助 ----------

    def _body(self) -> dict[str, Any]:
        if self.headers.get("X-ProjectHub") != "1":
            raise TaskError("missing_header", "写接口需要 X-ProjectHub: 1 请求头")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise TaskError("invalid_content_type", "请求体必须是 application/json")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise TaskError("invalid_length", "Content-Length 非法")
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise TaskError("body_too_large", "请求体过大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TaskError("invalid_json", f"JSON 解析失败：{exc}") from exc
        if not isinstance(data, dict):
            raise TaskError("invalid_json", "请求体必须是 JSON 对象")
        return data

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False, indent=None).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _not_found(self, message: str) -> None:
        self._json(404, {"ok": False, "error": {"code": "not_found", "message": message}})


def _q(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


def ensure_toast_registration(root_dir: str) -> None:
    """注册 AUMID 快捷方式与 projecthub:// 协议，供原生 Toast 使用。"""
    if os.name != "nt":
        return
    script = os.path.join(root_dir, "scripts", "register_toast.ps1")
    if not os.path.isfile(script):
        return
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script,
             "-HubRoot", root_dir],
            timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _show_desktop_toast(root_dir: str, title: str, body: str, url: str) -> bool:
    """用 Windows 原生 Toast 在桌面右下角提醒；非 Windows 或无脚本时静默失败。"""
    if os.name != "nt":
        return False
    script = os.path.join(root_dir, "scripts", "desktop_toast.ps1")
    if not os.path.isfile(script):
        return False
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script,
             "-Title", title, "-Body", body, "-Url", url,
             "-LogPath", os.path.join(root_dir, "logs", "desktop-toast.log")],
            creationflags=flags,
            close_fds=True,
        )
        return True
    except OSError:
        return False


def _denied_name(target: str) -> bool:
    name = os.path.basename(target).lower()
    return name in DENY_NAMES or name.endswith(DENY_SUFFIXES)


def _optional_int(body: dict[str, Any], key: str) -> int | None:
    value = body.get(key)
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise TaskError("invalid_revision", f"{key} 必须是整数") from None


def endpoint_record_path() -> str:
    """当前用户的 Hub 运行端点记录文件；PROJECTHUB_ENDPOINT 可整体覆盖。"""
    override = os.environ.get("PROJECTHUB_ENDPOINT")
    if override:
        return os.path.abspath(override)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, "ProjectHub", "run-endpoint.json")
    return os.path.join(os.path.expanduser("~"), ".projecthub", "run-endpoint.json")


def endpoint_registry_dir() -> str:
    """按实例分文件保存的运行端点目录，用于识别多实例；与旧版单文件记录并存。"""
    return os.path.join(os.path.dirname(endpoint_record_path()), "endpoints")


def _write_json_atomic(path: str, record: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(record, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def write_endpoint_record(
    url: str,
    host: str,
    port: int,
    instance_id: str,
    reports_dir: str | None = None,
    root_dir: str | None = None,
) -> dict[str, Any]:
    """原子写入运行端点：单文件记录（向后兼容）+ 每实例一条，供读取方发现多实例。"""
    record = {
        "schema": ENDPOINT_SCHEMA,
        "app": APP_NAME,
        "version": APP_VERSION,
        "instance_id": instance_id,
        "root_dir": os.path.abspath(root_dir or ROOT_DIR),
        "host": host,
        "port": int(port),
        "url": url,
        "pid": os.getpid(),
        "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "reports_dir": reports_dir,
    }
    _write_json_atomic(endpoint_record_path(), record)
    _write_json_atomic(os.path.join(endpoint_registry_dir(), f"{instance_id}.json"), record)
    return record


def remove_endpoint_record(instance_id: str) -> bool:
    """只删除本实例写入的记录，避免多实例互相清掉。"""
    removed = False
    for path in (endpoint_record_path(), os.path.join(endpoint_registry_dir(), f"{instance_id}.json")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                record = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict) or record.get("instance_id") != instance_id:
            continue
        try:
            os.remove(path)
            removed = True
        except OSError:
            pass
    return removed


def _file_info(path: str | None) -> dict[str, Any]:
    if not path:
        return {"path": None, "exists": False, "is_dir": False}
    is_dir = os.path.isdir(path)
    return {
        "path": path,
        "exists": os.path.exists(path),
        "is_dir": is_dir,
        "name": os.path.basename(path.rstrip("\\/")),
    }


def _latest(a: str | None, b: str | None) -> str | None:
    def parse(value: str | None) -> float:
        if not value:
            return 0.0
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            try:
                return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").timestamp()
            except ValueError:
                return 0.0
    if not a:
        return b
    if not b:
        return a
    return a if parse(a) >= parse(b) else b


def setup_logging(log_dir: str) -> None:
    os.makedirs(log_dir, exist_ok=True)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        handlers.append(RotatingFileHandler(
            os.path.join(log_dir, "server.log"), maxBytes=2 << 20, backupCount=3, encoding="utf-8"
        ))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
        force=True,
    )


def make_server(host: str, port: int, root_dir: str | None = None, config_path: str | None = None) -> ThreadingHTTPServer:
    app = App(root_dir or ROOT_DIR, config_path)
    app.init()
    handler_class = type("BoundProjectHubHandler", (ProjectHubHandler,), {"app": app})
    httpd = ThreadingHTTPServer((host, port), handler_class)
    httpd.daemon_threads = True
    httpd.app = app  # type: ignore[attr-defined]
    return httpd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ProjectHub 本地管理面板")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--config", default=None)
    parser.add_argument("--no-init", action="store_true", help="跳过数据库初始化（仅调试）")
    parser.add_argument("--init-only", action="store_true", help="只初始化数据库后退出")
    args = parser.parse_args(argv)

    try:
        app_config = ProjectManager(ROOT_DIR, args.config or os.path.join(ROOT_DIR, "config", "projects.json"))
    except ConfigError as exc:
        print(f"[ProjectHub] 配置错误：{exc}", file=sys.stderr)
        return 2

    setup_logging(app_config.log_dir())
    server_cfg = app_config.server_config()
    host = args.host or str(server_cfg["host"])
    port = args.port if args.port is not None else int(server_cfg["port"])
    allow_remote = bool(server_cfg.get("allow_remote"))

    if args.init_only:
        db = Database(app_config.database_path())
        db.init()
        print(f"[ProjectHub] 数据库已初始化：{app_config.database_path()}")
        return 0

    if host not in LOOPBACK_HOSTS and not allow_remote:
        print(
            f"[ProjectHub] 拒绝启动：host={host} 不是回环地址，且配置 allow_remote=false。\n"
            "  如确需局域网访问，请在 config/projects.json 里显式设置 server.allow_remote=true。",
            file=sys.stderr,
        )
        return 2

    try:
        httpd = make_server(host, port, ROOT_DIR, args.config)
    except OSError as exc:
        print(f"[ProjectHub] 启动失败：{exc}\n  端口 {port} 可能已被占用。", file=sys.stderr)
        return 3

    actual_host, actual_port = httpd.server_address[:2]
    url = f"http://{'127.0.0.1' if actual_host in ('0.0.0.0', '::') else actual_host}:{actual_port}"
    app = httpd.app  # type: ignore[attr-defined]
    try:
        record = write_endpoint_record(
            url, str(actual_host), int(actual_port), app.instance_id, app.reports_dir, app.root_dir
        )
        logging.info("已写入运行端点记录：%s（instance %s）", endpoint_record_path(), record["instance_id"])
    except OSError as exc:
        logging.warning("运行端点记录写入失败（不影响服务）：%s", exc)
    ensure_toast_registration(app.root_dir)
    logging.info("ProjectHub 已启动：%s（数据库 %s）", url, app_config.database_path())
    print(f"[ProjectHub] 服务已启动：{url}")
    print(f"[ProjectHub] 数据库：{app_config.database_path()}")
    print(f"[ProjectHub] 报告目录：{app.reports_dir}")
    print("[ProjectHub] 按 Ctrl+C 停止。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[ProjectHub] 正在停止…")
    finally:
        httpd.server_close()
        try:
            remove_endpoint_record(app.instance_id)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
