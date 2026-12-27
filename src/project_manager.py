"""项目配置加载与只读状态汇总。

配置与代码分离：所有项目路径只出现在 config/projects.json，程序里不硬编码。
路径失效时不抛异常，而是标记 configured=False 并给出 issue，让面板其它部分继续工作。
"""

from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any

from git_reader import read_git_cached

REQUIRED_PROJECT_FIELDS = ("id", "name", "code_prefix", "root")
PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
DEFAULT_TASK_POLICY = {"allow_unregistered_projects": False, "allow_ai_delete": False, "require_scopes": False, "allow_desktop_notifications": True}
AGENT_NAME_MAX = 40
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]{1,60}$")
DEFAULT_AGENTS = [
    {"id": "DSH", "name": "DSH", "builtin": True, "enabled": True, "mode": "native", "note": "当前本机执行端"},
    {"id": "Codex", "name": "Codex", "builtin": True, "enabled": True, "mode": "native", "note": "代码执行端"},
    {"id": "人工", "name": "人工", "builtin": True, "enabled": True, "mode": "manual", "note": "人工执行"},
    {"id": "未指派", "name": "未指派", "builtin": True, "enabled": True, "mode": "unassigned", "note": "尚未指定执行者"},
    {"id": "MiniMax", "name": "MiniMax", "builtin": True, "enabled": True, "mode": "manual", "note": "可用于 MiniMax M4；Hub 不自动调用，需人工交接"},
    {"id": "Claude", "name": "Claude", "builtin": True, "enabled": True, "mode": "manual", "note": "Claude / Claude Code；外部执行端，Hub 不自动调用，需人工交接"},
    {"id": "Gemini", "name": "Gemini", "builtin": True, "enabled": True, "mode": "manual", "note": "Gemini / Gemini CLI；外部执行端，Hub 不自动调用，需人工交接"},
    {"id": "Grok", "name": "Grok", "builtin": True, "enabled": True, "mode": "manual", "note": "Grok；外部执行端，Hub 不自动调用，需人工交接"},
    {"id": "Copilot", "name": "Copilot", "builtin": True, "enabled": True, "mode": "manual", "note": "GitHub Copilot；外部执行端，Hub 不自动调用，需人工交接"},
]


class ConfigError(RuntimeError):
    pass


def _norm(path: str | None) -> str | None:
    if not path:
        return None
    # 统一成不带尾部分隔符的绝对路径，便于去重和展示
    return os.path.normpath(os.path.abspath(path))


class ProjectManager:
    def __init__(self, root_dir: str, config_path: str):
        self.root_dir = _norm(root_dir) or os.getcwd()
        self.config_path = _norm(config_path) or os.path.join(self.root_dir, "config", "projects.json")
        self.config: dict[str, Any] = {}
        self.projects: list[dict[str, Any]] = []
        self.load()

    # ---------- 配置 ----------

    def load(self) -> None:
        if not os.path.exists(self.config_path):
            raise ConfigError(f"配置文件不存在：{self.config_path}")
        try:
            with open(self.config_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"配置文件不是合法 JSON：{exc}") from exc

        if not isinstance(raw, dict) or not isinstance(raw.get("projects"), list):
            raise ConfigError("配置文件缺少 projects 数组")

        seen: set[str] = set()
        seen_prefix: dict[str, str] = {}
        projects: list[dict[str, Any]] = []
        for index, item in enumerate(raw["projects"]):
            if not isinstance(item, dict):
                raise ConfigError(f"projects[{index}] 不是对象")
            missing = [k for k in REQUIRED_PROJECT_FIELDS if not item.get(k)]
            if missing:
                raise ConfigError(f"projects[{index}] 缺少字段：{', '.join(missing)}")
            pid = str(item["id"]).strip()
            if not PROJECT_ID_RE.match(pid):
                raise ConfigError(f"项目 id 只能包含字母、数字、下划线和短横线：{pid}")
            if pid in seen:
                raise ConfigError(f"项目 id 重复：{pid}")
            seen.add(pid)
            prefix = str(item.get("code_prefix") or "").strip().upper()
            if not prefix or not prefix.isalpha():
                raise ConfigError(f"项目 {pid} 的 code_prefix 必须为字母")
            if prefix in seen_prefix:
                raise ConfigError(
                    f"项目 {pid} 的 code_prefix 与 {seen_prefix[prefix]} 重复：{prefix}"
                )
            seen_prefix[prefix] = pid
            project = dict(item)
            project["id"] = pid
            project["code_prefix"] = prefix
            project["root"] = _norm(item["root"])
            project["repos"] = [
                {
                    "id": str(repo.get("id") or f"repo{idx + 1}"),
                    "name": str(repo.get("name") or repo.get("id") or "仓库"),
                    "path": _norm(repo.get("path")),
                }
                for idx, repo in enumerate(item.get("repos") or [])
                if isinstance(repo, dict) and repo.get("path")
            ]
            project["handoff_dir"] = _norm(item.get("handoff_dir"))
            project["handoff_template_dir"] = _norm(item.get("handoff_template_dir"))
            project["handoff_files"] = [
                _norm(p) for p in (item.get("handoff_files") or []) if p
            ]
            project["docs"] = [_norm(p) for p in (item.get("docs") or []) if p]
            tier = str(item.get("review_tier") or "lightweight").strip().lower()
            if tier not in ("lightweight", "standard"):
                raise ConfigError(f"项目 {pid} 的 review_tier 只能是 lightweight 或 standard")
            project["review_tier"] = tier
            projects.append(project)

        self.config = raw
        self.projects = projects
        self.agents = self._normalize_agents(raw.get("agents"))

    def get(self, project_id: str) -> dict[str, Any] | None:
        for project in self.projects:
            if project["id"] == project_id:
                return project
        return None

    def prefix_to_project(self) -> dict[str, str]:
        return {p["code_prefix"]: p["id"] for p in self.projects}

    def database_path(self) -> str:
        return _resolve(self.root_dir, self.config.get("database") or "data/projecthub.db")

    def log_dir(self) -> str:
        return _resolve(self.root_dir, self.config.get("log_dir") or "logs")

    def server_config(self) -> dict[str, Any]:
        server = dict(self.config.get("server") or {})
        server.setdefault("host", "127.0.0.1")
        server.setdefault("port", 8765)
        server.setdefault("allow_remote", False)
        return server

    def task_policy(self) -> dict[str, Any]:
        raw = self.config.get("task_policy")
        policy = dict(DEFAULT_TASK_POLICY)
        if isinstance(raw, dict):
            for key in policy:
                if isinstance(raw.get(key), bool):
                    policy[key] = raw[key]
        return policy

    def _normalize_agents(self, raw: Any) -> list[dict[str, Any]]:
        """内置执行者始终存在；自定义项保留稳定 id，显示名可改但不可重名。"""
        builtin = {item["id"]: dict(item) for item in DEFAULT_AGENTS}
        agents = [dict(item) for item in DEFAULT_AGENTS]
        seen_ids = set(builtin)
        seen_names = {item["name"].casefold() for item in DEFAULT_AGENTS}
        if raw is None:
            return agents
        if not isinstance(raw, list):
            raise ConfigError("agents 必须是数组")
        if len(raw) > 100:
            raise ConfigError("自定义执行者不能超过 100 个")
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ConfigError(f"agents[{index}] 不是对象")
            agent_id = str(item.get("id") or "").strip()
            if not agent_id:
                raise ConfigError(f"agents[{index}] 缺少 id")
            if agent_id in builtin:
                # 内置项的名称、启停和模式由程序固定，不允许通过配置漂移。
                continue
            if not AGENT_ID_RE.match(agent_id):
                raise ConfigError(f"执行者 id 非法：{agent_id}")
            if agent_id in seen_ids:
                raise ConfigError(f"执行者 id 重复：{agent_id}")
            name = str(item.get("name") or "").strip()
            self._validate_agent_name(name, seen_names)
            seen_ids.add(agent_id)
            seen_names.add(name.casefold())
            agents.append({
                "id": agent_id,
                "name": name,
                "builtin": False,
                "enabled": bool(item.get("enabled", True)),
                "mode": "manual",
                "note": str(item.get("note") or "").strip()[:200],
            })
        return agents

    @staticmethod
    def _validate_agent_name(name: str, seen: set[str] | None = None) -> str:
        name = (name or "").strip()
        if not name:
            raise ConfigError("执行者显示名不能为空")
        if len(name) > AGENT_NAME_MAX:
            raise ConfigError(f"执行者显示名不能超过 {AGENT_NAME_MAX} 字符")
        if any(ord(ch) < 32 for ch in name):
            raise ConfigError("执行者显示名不能包含控制字符")
        if seen is not None and name.casefold() in seen:
            raise ConfigError(f"执行者显示名重复：{name}")
        return name

    def agent_list(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.agents]

    def enabled_agent_ids(self) -> set[str]:
        return {item["id"] for item in self.agents if item.get("enabled")}

    def get_agent(self, agent_id: str) -> dict[str, Any] | None:
        for item in self.agents:
            if item["id"] == agent_id:
                return dict(item)
        return None

    def add_agent(self, name: str, note: str = "") -> dict[str, Any]:
        name = self._validate_agent_name(name, {item["name"].casefold() for item in self.agents})
        with open(self.config_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        agents = self._normalize_agents(raw.get("agents"))
        while True:
            agent_id = f"agent-{uuid.uuid4().hex[:8]}"
            if not any(item["id"] == agent_id for item in agents):
                break
        agents.append({
            "id": agent_id,
            "name": name,
            "builtin": False,
            "enabled": True,
            "mode": "manual",
            "note": (note or "").strip()[:200],
        })
        raw["agents"] = agents
        self._write_config(raw)
        self.load()
        return self.get_agent(agent_id) or {}

    def update_agent(self, agent_id: str, name: str | None = None,
                     enabled: bool | None = None) -> dict[str, Any]:
        agent = self.get_agent(agent_id)
        if agent is None:
            raise ConfigError(f"执行者不存在：{agent_id}")
        if agent.get("builtin"):
            raise ConfigError("内置执行者不可改名或停用")
        with open(self.config_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        agents = self._normalize_agents(raw.get("agents"))
        for item in agents:
            if item["id"] != agent_id:
                continue
            if name is not None:
                others = {a["name"].casefold() for a in agents if a["id"] != agent_id}
                item["name"] = self._validate_agent_name(name, others)
            if enabled is not None:
                if not isinstance(enabled, bool):
                    raise ConfigError("enabled 必须是布尔值")
                item["enabled"] = enabled
            break
        raw["agents"] = agents
        self._write_config(raw)
        self.load()
        return self.get_agent(agent_id) or {}

    def _write_config(self, raw: dict[str, Any]) -> None:
        tmp = f"{self.config_path}.tmp-{os.getpid()}"
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(raw, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            os.replace(tmp, self.config_path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def save_task_policy(
        self,
        allow_unregistered_projects: bool | None = None,
        allow_ai_delete: bool | None = None,
        require_scopes: bool | None = None,
        allow_desktop_notifications: bool | None = None,
    ) -> dict[str, Any]:
        """只改传入的开关，未传入的保持原值；避免一个开关覆盖另一个。"""
        for name, value in (
            ("allow_unregistered_projects", allow_unregistered_projects),
            ("allow_ai_delete", allow_ai_delete),
            ("require_scopes", require_scopes),
            ("allow_desktop_notifications", allow_desktop_notifications),
        ):
            if value is not None and not isinstance(value, bool):
                raise ConfigError(f"{name} 必须是布尔值")
        if (allow_unregistered_projects is None and allow_ai_delete is None
                and require_scopes is None and allow_desktop_notifications is None):
            raise ConfigError("至少提供一个任务策略开关")
        # 重新读一遍，避免用启动时的旧内容覆盖用户刚改过的配置。
        with open(self.config_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        policy = self.task_policy()
        if allow_unregistered_projects is not None:
            policy["allow_unregistered_projects"] = allow_unregistered_projects
        if allow_ai_delete is not None:
            policy["allow_ai_delete"] = allow_ai_delete
        if require_scopes is not None:
            policy["require_scopes"] = require_scopes
        if allow_desktop_notifications is not None:
            policy["allow_desktop_notifications"] = allow_desktop_notifications
        raw["task_policy"] = policy
        self._write_config(raw)
        self.load()
        return self.task_policy()

    def add_project(self, data: dict[str, Any], return_created: bool = False):
        """在任务创建时按显式元数据自动登记项目。只接受真实存在的根目录，不伪造路径。"""
        if not isinstance(data, dict):
            raise ConfigError("project 必须是对象")
        project_id = str(data.get("id") or "").strip()
        if not project_id or not PROJECT_ID_RE.match(project_id):
            raise ConfigError("自动登记项目需要合法的 project.id（字母、数字、下划线、短横线）")
        existing = self.get(project_id)
        if existing is not None:
            return (existing, False) if return_created else existing
        root = _norm(str(data.get("root") or ""))
        if not root or not os.path.isdir(root):
            raise ConfigError(f"自动登记项目需要存在且可访问的 project.root：{data.get('root') or '(空)'}")
        name = str(data.get("name") or project_id).strip()
        prefix = str(data.get("code_prefix") or "").strip().upper()
        if not prefix:
            letters = re.sub(r"[^A-Za-z]", "", project_id) or "TASK"
            prefix = letters[:3].upper()
        if not prefix.isalpha():
            raise ConfigError(f"自动登记项目的 code_prefix 必须为字母：{prefix}")
        for item in self.projects:
            if item["code_prefix"] == prefix:
                raise ConfigError(f"自动登记项目的 code_prefix 与 {item['id']} 重复：{prefix}")
        with open(self.config_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        projects = raw.setdefault("projects", [])
        if any(str(item.get("id")) == project_id for item in projects if isinstance(item, dict)):
            self.load()
            project = self.get(project_id)
            return (project, False) if return_created else project  # type: ignore[return-value]
        projects.append({
            "id": project_id,
            "name": name,
            "code_prefix": prefix,
            "root": root,
            "description": str(data.get("description") or "由任务创建时自动登记"),
            "repos": data.get("repos") if isinstance(data.get("repos"), list) else [],
            "docs": data.get("docs") if isinstance(data.get("docs"), list) else [],
        })
        self._write_config(raw)
        self.load()
        project = self.get(project_id)
        if project is None:
            raise ConfigError("项目写入后无法读回")
        return (project, True) if return_created else project

    def remove_project(self, project_id: str) -> bool:
        """撤销一次自动登记；只按 id 删除，保留配置中的其他并发修改。"""
        with open(self.config_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        projects = raw.get("projects")
        if not isinstance(projects, list):
            return False
        kept = [item for item in projects if not (isinstance(item, dict) and str(item.get("id")) == project_id)]
        if len(kept) == len(projects):
            return False
        raw["projects"] = kept
        self._write_config(raw)
        self.load()
        return True

    # ---------- 状态 ----------

    def state(self, project: dict[str, Any], git_cache: dict[str, Any] | None = None) -> dict[str, Any]:
        cache = git_cache if git_cache is not None else {}
        root = project["root"]
        root_exists = bool(root and os.path.isdir(root))
        issues: list[str] = []
        if not root_exists:
            issues.append(f"项目根目录不存在：{root}")

        repos = []
        for repo in project["repos"]:
            path = repo["path"]
            exists = bool(path and os.path.isdir(path))
            if not exists:
                issues.append(f"{repo['name']} 路径不存在：{path}")
            git = read_git_cached(path, cache) if exists else {
                "path": path, "available": False, "is_repo": False,
                "branch": None, "head": None, "head_short": None,
                "dirty": None, "change_count": None,
                "last_commit_time": None, "last_commit_subject": None,
                "error": "目录不存在",
            }
            repos.append({
                "id": repo["id"],
                "name": repo["name"],
                "path": path,
                "exists": exists,
                "git": git,
            })

        handoff_dir = project["handoff_dir"]
        handoff_ok = bool(handoff_dir and os.path.isdir(handoff_dir))
        templates_ok = bool(project["handoff_template_dir"] and os.path.isdir(project["handoff_template_dir"]))
        if handoff_dir and not handoff_ok:
            issues.append(f"AI-HANDOFF 目录不存在：{handoff_dir}")

        handoff_files = []
        for path in project["handoff_files"]:
            exists = bool(path and os.path.isfile(path))
            if path and not exists:
                issues.append(f"交接文件不存在：{path}")
            handoff_files.append({"path": path, "exists": exists})

        brief_exists = any(f["exists"] for f in handoff_files)
        if handoff_ok:
            handoff_mode = "structured"
        elif brief_exists:
            handoff_mode = "brief"
        else:
            handoff_mode = "none"

        docs = []
        for path in project["docs"]:
            exists = bool(path and os.path.isdir(path))
            docs.append({"path": path, "exists": exists})
        missing_docs = [d["path"] for d in docs if not d["exists"]]
        if missing_docs:
            issues.append(f"{len(missing_docs)} 个文档目录不存在")

        configured = root_exists and (bool(project["repos"]) or handoff_ok or bool(docs))
        return {
            "configured": configured,
            "root_exists": root_exists,
            "repos": repos,
            "handoff": {
                "mode": handoff_mode,
                "dir": handoff_dir,
                "exists": handoff_ok,
                "template_dir": project["handoff_template_dir"],
                "templates_exist": templates_ok,
                "can_create": bool(handoff_ok and templates_ok),
                "brief_count": sum(1 for f in handoff_files if f["exists"]),
                "files": handoff_files,
            },
            "docs": docs,
            "issues": issues,
        }

    def public_projects(self, git_cache: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        out = []
        for project in self.projects:
            state = self.state(project, git_cache)
            out.append({
                "id": project["id"],
                "name": project["name"],
                "code_prefix": project["code_prefix"],
                "description": project.get("description", ""),
                "root": project["root"],
                "review_tier": project["review_tier"],
                **state,
            })
        return out

    def public_project(self, project_id: str, git_cache: dict[str, Any] | None = None) -> dict[str, Any] | None:
        project = self.get(project_id)
        if project is None:
            return None
        return {
            "id": project["id"],
            "name": project["name"],
            "code_prefix": project["code_prefix"],
            "description": project.get("description", ""),
            "root": project["root"],
            "review_tier": project["review_tier"],
            **self.state(project, git_cache),
        }

    def allowed_file_roots(self) -> list[str]:
        roots: list[str] = [self.root_dir]
        for project in self.projects:
            for candidate in (
                project["root"],
                project["handoff_dir"],
                project["handoff_template_dir"],
                *project["docs"],
                *[r["path"] for r in project["repos"]],
                *project["handoff_files"],
            ):
                if candidate:
                    roots.append(candidate if os.path.isdir(candidate) else os.path.dirname(candidate))
        seen: set[str] = set()
        uniq: list[str] = []
        for path in roots:
            if not path:
                continue
            norm = _norm(path)
            if norm and norm not in seen:
                seen.add(norm)
                uniq.append(norm)
        return uniq


def _resolve(root: str, path: str) -> str:
    if os.path.isabs(path):
        return _norm(path) or path
    return _norm(os.path.join(root, path)) or path
