#!/usr/bin/env python3
"""ProjectHub 的 DSH 会话内客户端（仅标准库）。

只做四件事：
1. 发现本机 ProjectHub 端点（回环、短超时、禁代理、禁重定向、不扫端口）；
2. 把会话工作目录 + Git 顶层匹配到已登记项目；
3. 预览任务，并在用户明确授权后做条件领取（expected_revision）；
4. 写报告与证据，然后做幂等回交（operation_id）。

用法见同目录 README.md，或 `python projecthub_client.py -h`。
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

DEFAULT_PORT = 8765
MIN_VERSION = (1, 4, 0)
TIMEOUT = 3.0
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
CLOSED_STATUSES = {"已完成", "已取消"}
CLAIMABLE_STATUSES = {"待规划", "待执行", "需返工", "阻塞"}
DELIVERY_LABELS = {"lightweight": "轻量", "standard": "正式"}
UNCERTAIN_NETWORK_CODES = {"unreachable", "timeout", "bad_response"}

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DENIED = 2
EXIT_CONFLICT = 3
EXIT_NETWORK = 4
EXIT_VERSION = 5


class ClientError(RuntimeError):
    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


# ---------------------------------------------------------------- 端点发现


@dataclass
class Endpoint:
    url: str
    version: str
    instance_id: str
    reports_dir: str
    source: str
    warnings: list[str] = field(default_factory=list)


def endpoint_record_path() -> str:
    """与 Hub 服务端约定一致：PROJECTHUB_ENDPOINT 是 URL 时当端点，否则当记录路径。"""
    override = os.environ.get("PROJECTHUB_ENDPOINT") or ""
    if override and not override.lower().startswith(("http://", "https://")):
        return os.path.abspath(override)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, "ProjectHub", "run-endpoint.json")
    return os.path.join(os.path.expanduser("~"), ".projecthub", "run-endpoint.json")


def _env_endpoint_url() -> str | None:
    value = os.environ.get("PROJECTHUB_ENDPOINT") or ""
    return value if value.lower().startswith("http://") else None


def _env_port() -> int | None:
    raw = (os.environ.get("PROJECTHUB_PORT") or "").strip()
    if not raw:
        return None
    try:
        port = int(raw)
    except ValueError:
        raise ClientError("bad_port", f"PROJECTHUB_PORT 不是整数：{raw}") from None
    if not 1 <= port <= 65535:
        raise ClientError("bad_port", f"PROJECTHUB_PORT 超出范围：{port}")
    return port


def normalize_endpoint(url: str) -> str:
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme != "http":
        raise ClientError("bad_endpoint", f"只允许 http:// 回环端点：{url}", "ProjectHub 只在本机回环地址提供服务")
    if parsed.username or parsed.password:
        raise ClientError("bad_endpoint", "端点不允许包含用户名或密码")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise ClientError(
            "remote_endpoint",
            f"拒绝连接非回环主机：{host or '(空)'}",
            "只允许 127.0.0.1 / localhost / ::1；不扫描端口，也不走代理",
        )
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ClientError("bad_endpoint", f"端点只接受根路径：{url}")
    try:
        port = parsed.port or 80
    except ValueError:
        raise ClientError("bad_endpoint", f"端口非法：{url}") from None
    host_part = f"[{host}]" if ":" in host else host
    return f"http://{host_part}:{port}"


def parse_version(text: str) -> tuple[int, ...]:
    match = re.match(r"\s*(\d+)(?:\.(\d+))?(?:\.(\d+))?", text or "")
    if not match:
        return (0,)
    return tuple(int(part) for part in match.groups() if part is not None)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise ClientError(
            "redirect_blocked",
            f"服务端返回重定向（HTTP {code}），已拒绝跟随",
            "ProjectHub 不应重定向 API；确认端点没有指向别的服务",
        )


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _decode(raw: bytes) -> Any:
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


def http_json(
    url: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: float = TIMEOUT,
) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
        headers["X-ProjectHub"] = "1"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _opener().open(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        try:
            payload = _decode(exc.read())
        finally:
            exc.close()
        error = payload.get("error") if isinstance(payload, dict) else None
        code = (error or {}).get("code") or f"http_{exc.code}"
        message = (error or {}).get("message") or f"HTTP {exc.code}"
        details = (error or {}).get("details")
        hint = json.dumps(details, ensure_ascii=False) if details else ""
        raise ClientError(str(code), str(message), hint) from None
    except ClientError:
        raise
    except http.client.HTTPException as exc:
        raise ClientError(
            "bad_response",
            f"{url} 返回的响应不是 HTTP：{exc}",
            "确认该端口上跑的是 ProjectHub，而不是其他服务；不要盲目重试",
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ClientError(
            "unreachable",
            f"无法连接 {url}：{reason}",
            "确认 ProjectHub 已启动、端口是否正确；服务未启动时不要反复重试",
        ) from None
    payload = _decode(raw)
    if not isinstance(payload, dict):
        raise ClientError("bad_response", f"{url} 返回的不是 JSON 对象")
    return payload


def check_health(url: str) -> dict[str, Any]:
    payload = http_json(url.rstrip("/") + "/api/health")
    if payload.get("app") != "ProjectHub":
        raise ClientError(
            "not_projecthub",
            f"{url} 上运行的不是 ProjectHub（app={payload.get('app')!r}）",
            "端口可能被其他服务占用；确认端点或换回默认端口",
        )
    version = str(payload.get("version") or "")
    if parse_version(version) < MIN_VERSION:
        raise ClientError(
            "version_too_old",
            f"ProjectHub {version or '(未知)'} 低于所需 {'.'.join(map(str, MIN_VERSION))}",
            "升级 Hub 后再试；旧版没有条件领取/回交接口",
        )
    for key in ("instance_id", "reports_dir", "database"):
        if not payload.get(key):
            raise ClientError("incompatible", f"/api/health 缺少字段：{key}", "升级到 1.4.0 或更高")
    return payload


def _read_record(path: str) -> dict[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            record = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    return record if isinstance(record, dict) else None


def endpoint_registry_dir() -> str:
    """与 Hub 服务端约定：端点记录同目录下的 endpoints/，每个实例一个文件。"""
    return os.path.join(os.path.dirname(endpoint_record_path()), "endpoints")


def _record_files() -> list[str]:
    files: list[str] = []
    legacy = endpoint_record_path()
    if os.path.isfile(legacy):
        files.append(legacy)
    directory = endpoint_registry_dir()
    if os.path.isdir(directory):
        for name in sorted(os.listdir(directory)):
            if name.endswith(".json"):
                files.append(os.path.join(directory, name))
    return files


def discover(explicit_url: str | None = None, port: int | None = None) -> Endpoint:
    """发现顺序：显式/环境 URL → 端点记录（含多实例目录）→ 默认 127.0.0.1:8765。

    只验证记录里给出的候选，不做端口扫描；出现过期记录或同时有多个实例时
    明确报错并让用户决定，不自动挑选。
    """
    if explicit_url is None:
        explicit_url = _env_endpoint_url()
    if port is None:
        port = _env_port()

    records: list[tuple[str, dict[str, Any]]] = []
    for path in _record_files():
        record = _read_record(path)
        if record and record.get("url"):
            records.append((path, record))

    candidates: list[tuple[str, str]] = []
    if explicit_url:
        candidates.append((normalize_endpoint(explicit_url), "explicit"))
    else:
        seen: set[str] = set()
        for path, record in records:
            try:
                url = normalize_endpoint(str(record["url"]))
            except ClientError:
                continue
            if url in seen:
                continue
            seen.add(url)
            candidates.append((url, "record"))
        if port is not None:
            candidates.append((f"http://127.0.0.1:{port}", "env"))
        if not candidates:
            candidates.append((f"http://127.0.0.1:{DEFAULT_PORT}", "default"))

    errors: list[tuple[str, str, ClientError]] = []
    healthy: list[tuple[str, str, dict[str, Any]]] = []
    for url, source in candidates:
        try:
            healthy.append((url, source, check_health(url)))
        except ClientError as exc:
            if source == "explicit" or exc.code == "version_too_old":
                raise
            errors.append((url, source, exc))

    if not healthy:
        detail = "；".join(f"{url}（{exc.code}）" for url, _, exc in errors) or "没有可用候选"
        hint = "确认 Hub 已启动"
        if records:
            hint += f"；端点记录 {endpoint_record_path()} 或 {endpoint_registry_dir()} 可能已过期，可重启 Hub 重写"
        raise ClientError("unreachable", f"未找到可用的 ProjectHub 端点：{detail}", hint)

    if len(healthy) > 1:
        ids = {payload.get("instance_id") for _, _, payload in healthy}
        if len(ids) > 1:
            listing = "；".join(
                f"{url}（instance {payload.get('instance_id')}，root {payload.get('root_dir')}）"
                for url, _, payload in healthy
            )
            raise ClientError(
                "multi_instance",
                f"检测到多个 ProjectHub 实例：{listing}",
                "请用户指定 --endpoint，或停掉多余实例；不自动挑选，也不扫描其他端口",
            )

    url, source, payload = healthy[0]
    warnings: list[str] = []
    for other_url, _, other in healthy:
        if other_url != url:
            warnings.append(f"另一个可用实例：{other_url}（instance {other.get('instance_id')}）")
    for bad_url, bad_source, exc in errors:
        if bad_source == "record":
            warnings.append(f"端点记录 {bad_url} 已失效（{exc.code}），已忽略")
    chosen_record = next(
        (record for path, record in records if str(record.get("url", "")).rstrip("/") == url),
        None,
    )
    if chosen_record is not None:
        if chosen_record.get("schema") != 1:
            warnings.append(f"端点记录 schema={chosen_record.get('schema')!r}，与客户端约定 1 不同")
        if str(chosen_record.get("pid")) != str(payload.get("pid")):
            warnings.append(
                f"端点记录 pid={chosen_record.get('pid')} 与服务实际 pid={payload.get('pid')} 不一致（记录可能已过期）"
            )
        if chosen_record.get("instance_id") and chosen_record.get("instance_id") != payload.get("instance_id"):
            warnings.append("端点记录 instance_id 与服务不一致（记录可能已过期）")
    return Endpoint(
        url=url,
        version=str(payload.get("version")),
        instance_id=str(payload.get("instance_id")),
        reports_dir=str(payload.get("reports_dir")),
        source=source,
        warnings=warnings,
    )


# ---------------------------------------------------------------- 项目匹配


def normalize_path(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def is_within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([normalize_path(path), normalize_path(root)]) == normalize_path(root)
    except ValueError:
        return False


def git_toplevel(cwd: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    value = (proc.stdout or "").strip()
    return value or None


def project_roots(project: dict[str, Any]) -> list[str]:
    roots = [str(project.get("root") or "")]
    for repo in project.get("repos") or []:
        if isinstance(repo, dict) and repo.get("path"):
            roots.append(str(repo["path"]))
    return [root for root in roots if root]


def _best_root(cwd: str, roots: list[str]) -> str | None:
    matches = [root for root in roots if is_within(cwd, root)]
    if not matches:
        return None
    return max(matches, key=lambda root: len(normalize_path(root)))


def resolve_project(
    cwd: str,
    projects: list[dict[str, Any]],
    explicit_id: str | None = None,
    top: str | None = None,
    check_git: bool = True,
) -> tuple[dict[str, Any], str, list[str]]:
    """返回 (project, 匹配到的登记根, warnings)。冲突时抛 ClientError，不猜。"""
    if explicit_id:
        wanted = explicit_id.strip().lower()
        project = next((p for p in projects if str(p.get("id", "")).lower() == wanted), None)
        if project is None:
            raise ClientError(
                "unknown_project",
                f"没有已登记项目：{explicit_id}",
                "先运行 projects 查看可用项目 ID",
            )
        matched = _best_root(cwd, project_roots(project)) or ""
        warnings = [] if matched else [f"当前目录不在项目 {project.get('id')} 的登记范围内（按用户显式指定继续）"]
        return project, matched, warnings

    hits: list[tuple[dict[str, Any], str]] = []
    for project in projects:
        matched = _best_root(cwd, project_roots(project))
        if matched:
            hits.append((project, matched))
    if not hits:
        raise ClientError(
            "no_match",
            f"当前目录不属于任何已登记项目：{cwd}",
            "请用户确认项目，或用 --project <id> 显式指定；不要自行猜测或跨项目执行",
        )
    if len(hits) > 1:
        listing = "、".join(f"{p.get('id')}（{root}）" for p, root in hits)
        raise ClientError(
            "ambiguous_project",
            f"当前目录同时命中多个项目：{listing}",
            "这通常是父子目录嵌套；请用户用 --project <id> 明确指定",
        )

    project, matched = hits[0]
    warnings: list[str] = []
    if check_git and top is None:
        top = git_toplevel(cwd)
    if top:
        roots = project_roots(project)
        if not any(is_within(top, root) for root in roots):
            raise ClientError(
                "repo_outside",
                f"Git 仓库顶层 {top} 不在项目 {project.get('id')} 的登记范围内",
                "请用户确认仓库归属或补充登记；不要在这个仓库里写状态或改代码",
            )
    return project, matched, warnings


# ---------------------------------------------------------------- 任务操作


def api_url(endpoint: Endpoint, path: str) -> str:
    return endpoint.url.rstrip("/") + path


def list_projects(endpoint: Endpoint) -> list[dict[str, Any]]:
    payload = http_json(api_url(endpoint, "/api/projects"))
    return list(payload.get("projects") or [])


def get_task(endpoint: Endpoint, task_id: str) -> dict[str, Any]:
    payload = http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}"))
    task = payload.get("task")
    if not isinstance(task, dict):
        raise ClientError("bad_response", "任务详情缺少 task 字段")
    return payload


def list_tasks(endpoint: Endpoint, project_id: str | None = None, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    query: dict[str, str] = {"limit": str(limit)}
    if project_id:
        query["project_id"] = project_id
    if status:
        query["status"] = status
    payload = http_json(api_url(endpoint, "/api/tasks?" + urllib.parse.urlencode(query)))
    return list(payload.get("tasks") or [])


def acceptance_lines(task: dict[str, Any]) -> list[str]:
    text = "\n".join(part for part in (task.get("description"), task.get("notes")) if part)
    lines: list[str] = []
    capture = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if re.match(r"^\s*(##\s*)?验收", line):
            capture = True
            continue
        if capture:
            if re.match(r"^\s*##\s", line) or re.match(r"^\s*(##\s*)?(目标|范围|说明|备注)", line):
                break
            if line.strip():
                lines.append(line.strip().lstrip("-*").strip())
    return lines


def resolve_task_project(
    endpoint: Endpoint, task: dict[str, Any], cwd: str, project_id: str | None
) -> tuple[dict[str, Any], str, list[str]]:
    # Only a card explicitly stored without a project qualifies. An unknown
    # nonempty project ID, a missing field or no_match must not unlock writes.
    if task.get("project_id") == "":
        if project_id:
            raise ClientError("cross_project", "这是无项目任务，不应传入 --project。")
        return {"id": ""}, "", []
    project, root, warnings = resolve_project(cwd, list_projects(endpoint), project_id)
    if str(task.get("project_id")) != str(project.get("id")):
        raise ClientError(
            "cross_project",
            f"任务 {task.get('task_id')} 属于项目 {task.get('project_id')}，当前匹配 {project.get('id')}。",
            "跨项目操作已停止；请核对任务归属和工作目录。",
        )
    return project, root, warnings


def format_preview(task: dict[str, Any], cwd: str, matched_root: str, reports_dir: str) -> str:
    acceptance = acceptance_lines(task)
    output = [
        f"任务：{task.get('task_id')} · {task.get('status')} · 优先级 {task.get('priority')}",
        f"项目：{task.get('project_id') or '无项目'}",
        f"工作目录：{cwd}",
        f"执行者：{task.get('assigned_agent') or '未指派'}",
        "匹配登记根：不适用（无项目）" if task.get("project_id") == "" else
        f"匹配登记根：{matched_root or '（显式指定，未匹配到登记根）'}",
        f"目标：{task.get('title')}",
        *([f"返工内容（本轮要求）：{task.get('rework_note')}"] if task.get("rework_note") else []),
        f"范围/说明：{task.get('description') or '（任务未填写说明）'}",
        "验收：" + ("；".join(acceptance) if acceptance else "（任务未单独列出验收标准，按目标与说明执行）"),
        f"当前 revision：{task.get('revision')}",
        f"回交报告将写入：{os.path.join(reports_dir, str(task.get('task_id')), '<operation-id>.md')}",
    ]
    if task.get("report_path"):
        output.append(f"已有报告：{task.get('report_path')}")
    return "\n".join(output)


def show_task(task: dict[str, Any]) -> str:
    lines = [
        f"{task.get('task_id')}  [{task.get('status')}]  {task.get('title')}",
        f"项目 {task.get('project_id')} · 优先级 {task.get('priority')} · 执行者 {task.get('assigned_agent')}",
        f"revision {task.get('revision')} · 更新 {task.get('updated_at')}",
    ]
    if task.get("rework_note"):
        lines.append("返工内容（本轮要求）：\n" + str(task["rework_note"]).strip())
    if task.get("report_path"):
        lines.append(f"报告：{task.get('report_path')}")
    if task.get("description"):
        lines.append("说明：\n" + str(task["description"]).strip())
    if task.get("notes"):
        lines.append("备注：\n" + str(task["notes"]).strip())
    return "\n".join(lines)


def claim_task(
    endpoint: Endpoint,
    task_id: str,
    cwd: str,
    project: dict[str, Any],
    matched_root: str,
    yes: bool,
    operation_id: str = "",
    approval_id: str = "",
    workspace: str = "",
    *, agent: str = "DSH", task: dict[str, Any] | None = None,
) -> str:
    task = task if task is not None else get_task(endpoint, task_id)["task"]
    operation_id = (operation_id or "").strip()
    if not operation_id:
        raise ClientError(
            "operation_id_required",
            "领取必须显式提供 --operation-id；不能再用「任务号+revision」自动生成，"
            "否则两个客户端会撞成同一个幂等键，后手会被误判为重复领取。",
            "生成一个只属于本次领取的值，例如 claim-<任务号>-<YYYYMMDDHHMMSS>-<随机后缀>；"
            "重试时原样复用同一个值。",
        )
    preview = format_preview(task, cwd, matched_root, endpoint.reports_dir)
    action = (
        f"将执行：POST /api/tasks/{task.get('task_id')}/claim"
        f"（expected_revision={task.get('revision')}，operation_id={operation_id}）"
    )
    if not yes:
        raise ClientError(
            "needs_authorization",
            preview + "\n" + action + "\n尚未领取。",
            "已明确交办且核对范围无冲突时，加 --yes 提交认领，无须再次确认；只查看时保持只读；重试请复用同一个 --operation-id",
        )
    payload = http_json(
        api_url(endpoint, f"/api/tasks/{urllib.parse.quote(str(task.get('task_id')))}/claim"),
        "POST",
        {
            "expected_revision": task.get("revision"),
            "agent": agent,
            "operation_id": operation_id,
            "approval_id": approval_id,
            "workspace": workspace or cwd,
        },
    )
    claimed = payload.get("task") or {}
    duplicate = bool(payload.get("duplicate"))
    after = get_task(endpoint, task_id)["task"]
    head = "领取成功" + ("（幂等重试，未重复写入）" if duplicate else "")
    return "\n".join([
        preview,
        "",
        head,
        f"operation_id：{operation_id}（同一次领取重试请原样复用）",
        f"状态：{after.get('status')} · 执行者：{after.get('assigned_agent')} · revision：{after.get('revision')}",
    ])


def _safe_filename(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    return cleaned.strip("._") or "report"


def default_report_path(reports_dir: str, task_id: str, operation_id: str) -> str:
    # 只清洗后的名字会撞车（a/b 与 a_b），固定附上 operation_id 的短哈希，
    # 保证不同 operation_id 永远落到不同文件。
    digest = hashlib.sha1(operation_id.encode("utf-8")).hexdigest()[:10]
    return os.path.join(reports_dir, task_id, f"{_safe_filename(operation_id)}-{digest}.md")


def _write_report_once(path: str, content: str) -> bool:
    """原子地创建报告；已存在时只接受完全相同的内容。

    返回 True 表示本次写入，False 表示已有同内容文件可复用。
    内容不同时抛 report_operation_conflict，绝不覆盖已受理文件。
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".report-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        try:
            os.link(tmp_path, path)
            return True
        except FileExistsError:
            with open(path, "r", encoding="utf-8") as handle:
                existing = handle.read()
            if existing != content:
                raise ClientError(
                    "report_operation_conflict",
                    f"operation_id 已存在且内容不同的报告：{path}",
                    "同一 operation_id 只能对应同一份报告；请换一个新的 operation_id，或复用原内容。",
                )
            return False
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def build_report_markdown(task: dict[str, Any], operation_id: str, summary: str, changed: list[str], checks: list[str], evidence: list[str], risk: str) -> str:
    lines = [
        f"# {task.get('task_id')} · 执行报告",
        "",
        f"- 任务：{task.get('title')}",
        f"- 项目：{task.get('project_id')}",
        f"- operation_id：`{operation_id}`",
        "",
        "## 摘要",
        "",
        summary,
        "",
    ]
    if changed:
        lines += ["## 改动文件", ""] + [f"- `{item}`" for item in changed] + [""]
    if checks:
        lines += ["## 自验", ""] + [f"- {item}" for item in checks] + [""]
    if evidence:
        lines += ["## 证据", ""] + [f"- `{item}`" for item in evidence] + [""]
    if risk:
        lines += ["## 剩余风险", "", risk, ""]
    return "\n".join(lines)


def scopes_command(endpoint: Endpoint, args: argparse.Namespace) -> dict[str, Any]:
    task_id = args.task_id.upper()
    if args.release:
        if not args.yes:
            raise ClientError("needs_authorization", "释放范围是写操作。", "确认后加 --yes")
        return http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}/scopes/release"), "POST", {"reason": args.reason or "客户端释放"})
    if args.check or args.register:
        scopes = [{"path": path, "kind": args.kind, **({"repo_id": args.repo} if args.repo else {})} for path in args.path]
        if not scopes:
            raise ClientError("invalid_args", "至少提供一个 --path")
        if args.register:
            if not args.yes:
                raise ClientError("needs_authorization", "登记修改范围是写操作。", "确认后加 --yes")
            return http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}/scopes/register"), "POST", {"scopes": scopes})
        return http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}/scopes/check"), "POST", {"scopes": scopes})
    return http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}/scopes"))


def discuss_command(endpoint: Endpoint, args: argparse.Namespace) -> dict[str, Any]:
    task_id = args.task_id.upper()
    if args.post:
        if not args.yes:
            raise ClientError("needs_authorization", "发表留言是写操作。", "确认后加 --yes")
        return http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}/comments"), "POST", {
            "body": args.post, "kind": args.kind, "author": args.author,
            "related_task_id": args.related_task or None,
        })
    return http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}/comments"))


def verify_command(endpoint: Endpoint, args: argparse.Namespace) -> dict[str, Any]:
    task_id = args.task_id.upper()
    if args.record:
        if not args.yes:
            raise ClientError("needs_authorization", "记录验证是写操作。", "确认后加 --yes")
        if not args.command_id:
            raise ClientError("invalid_args", "记录验证需要 --command-id")
        return http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}/verifications"), "POST", {
            "command_id": args.command_id, "result": args.result,
            "evidence_path": args.evidence, "notes": args.notes, "executed_by": "DSH",
        })
    return http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}/verifications"))


def approve_task(
    endpoint: Endpoint,
    task_id: str,
    cwd: str,
    project: dict[str, Any],
    matched_root: str,
    yes: bool,
    workspace: str,
    git_root: str,
    summary: str,
    changed: list[str],
    checks: list[str],
    evidence: list[str],
    risk: str,
    *, task: dict[str, Any] | None = None,
) -> str:
    task = task if task is not None else get_task(endpoint, task_id)["task"]
    preview = format_preview(task, cwd, matched_root, endpoint.reports_dir)
    scope = {
        "summary": summary or f"执行 {task.get('task_id')}",
        "changed_files": changed,
        "tests": checks,
        "evidence": evidence,
        "risks": risk,
        "reports_dir": endpoint.reports_dir,
    }
    body = {
        "project_id": project.get("id"),
        "workspace": workspace or cwd,
        "git_root": git_root or matched_root,
        "expected_revision": task.get("revision"),
        "scope": scope,
    }
    lines = [
        preview,
        "",
        "授权范围：",
        f"- 工作目录：{body['workspace']}",
        f"- Git 根：{body['git_root']}",
        f"- 摘要：{scope['summary']}",
        f"- 改动文件：{len(changed)} 项",
        f"- 检查命令：{len(checks)} 项",
        f"- 风险：{risk or '无'}",
        "",
        "一次授权覆盖本次领取与回交；领取后若任务被外部更新，回交会停止并要求重新预览。",
    ]
    if not yes:
        raise ClientError(
            "needs_authorization",
            "\n".join(lines) + "\n尚未授权。",
            "确认上述范围后加 --yes 重跑；approval 会绑定 Hub 实例、任务、项目、工作目录与 revision。",
        )
    payload = http_json(
        api_url(endpoint, f"/api/tasks/{urllib.parse.quote(str(task.get('task_id')))}/approve"),
        "POST",
        body,
    )
    approval = payload.get("approval") or {}
    return "\n".join(lines + [
        "",
        f"授权已建立：approval_id={approval.get('approval_id')}",
        f"领取时带上 --approval {approval.get('approval_id')} --workspace \"{body['workspace']}\"",
    ])


def report_task(
    endpoint: Endpoint,
    task_id: str,
    operation_id: str,
    summary: str,
    changed: list[str],
    checks: list[str],
    evidence: list[str],
    risk: str,
    note: str,
    status: str,
    report_file: str | None,
    yes: bool,
    approval_id: str = "",
    workspace: str = "",
    *, task: dict[str, Any] | None = None,
) -> str:
    task = task if task is not None else get_task(endpoint, task_id)["task"]
    if task.get("status") in CLOSED_STATUSES:
        raise ClientError("invalid_state", f"任务状态为「{task.get('status')}」，不能回交")
    operation_id = (operation_id or "").strip()
    if not operation_id:
        raise ClientError("operation_id_required", "回交必须提供非空 --operation-id")
    for item in evidence:
        if not os.path.exists(item):
            raise ClientError("invalid_evidence", f"证据路径不存在：{item}")
    content: str | None = None
    if report_file:
        path = os.path.abspath(report_file)
        if not os.path.exists(path):
            raise ClientError("invalid_report", f"报告文件不存在：{path}")
    else:
        content = build_report_markdown(task, operation_id, summary, changed, checks, evidence, risk)
        path = default_report_path(endpoint.reports_dir, str(task.get("task_id")), operation_id)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as handle:
                existing = handle.read()
            if existing != content:
                raise ClientError(
                    "report_operation_conflict",
                    f"operation_id 已存在且内容不同的报告：{path}",
                    "同一 operation_id 只能对应同一份报告；请换一个新的 operation_id，或复用原内容。",
                )

    action = f"将执行：POST /api/tasks/{task.get('task_id')}/report（expected_revision={task.get('revision')}，报告 {path}）"
    if not yes:
        raise ClientError(
            "needs_authorization",
            "\n".join([
                f"任务：{task.get('task_id')} · {task.get('status')} · revision {task.get('revision')}",
                f"摘要：{summary}",
                f"报告：{path}（预览阶段不创建、不写入）",
                action + "\n尚未回交。",
            ]),
            "回交会把任务置为待审查；确认后加 --yes 重跑（同一 operation_id 重跑是幂等的）",
        )

    if content is not None:
        _write_report_once(path, content)

    payload = http_json(
        api_url(endpoint, f"/api/tasks/{urllib.parse.quote(str(task.get('task_id')))}/report"),
        "POST",
        {
            "operation_id": operation_id,
            "expected_revision": task.get("revision"),
            "summary": summary,
            "report_path": path,
            "evidence": evidence,
            "checks": checks,
            "status": status,
            "note": note,
            "approval_id": approval_id,
            "workspace": workspace or "",
        },
    )
    reported = payload.get("task") or {}
    duplicate = bool(payload.get("duplicate"))
    return "\n".join([
        f"任务：{reported.get('task_id')} · 状态 {reported.get('status')} · revision {reported.get('revision')}",
        "回交结果：" + ("已存在（幂等重试，未重复写入）" if duplicate else "已受理"),
        f"报告：{reported.get('report_path')}",
    ])


# ---------------------------------------------------------------- 轻量交付：start / finish


def task_delivery_mode(task: dict[str, Any], project: dict[str, Any] | None = None) -> str:
    raw = str(
        task.get("delivery_mode")
        or task.get("review_tier")
        or (project or {}).get("review_tier")
        or "lightweight"
    ).strip()
    raw = {"formal": "standard", "正式": "standard", "轻量": "lightweight"}.get(raw, raw.lower())
    return raw if raw in DELIVERY_LABELS else "lightweight"


def _new_operation_id(prefix: str, task_id: str) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime())
    return f"{prefix}-{_safe_filename(task_id)}-{stamp}-{uuid.uuid4().hex[:12]}"


def client_state_dir() -> str:
    """本机客户端幂等记录；放在端点记录旁，不进项目工作目录。"""
    return os.path.join(os.path.dirname(endpoint_record_path()), "client-state")


def _state_key(endpoint: Endpoint, task_id: str, cwd: str, agent: str) -> str:
    raw = "\0".join((endpoint.instance_id, task_id.upper(), normalize_path(cwd), agent))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _state_path(key: str) -> str:
    return os.path.join(client_state_dir(), key + ".json")


def _load_work_state(key: str) -> dict[str, Any]:
    path = _state_path(key)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) and state.get("version") == 1 else {}


def _save_work_state(key: str, state: dict[str, Any]) -> None:
    directory = client_state_dir()
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_path, _state_path(key))
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


@contextmanager
def _operation_lock(key: str, task_id: str):
    """跨进程串行化同一任务/执行者/目录下的 start/finish；不改 Hub 状态。"""
    directory = client_state_dir()
    os.makedirs(directory, exist_ok=True)
    handle = open(os.path.join(directory, key + ".lock"), "a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ClientError(
                    "operation_in_progress",
                    f"另一个 start/finish 正在处理任务 {task_id}。",
                    "等待它结束并读回状态；不要并发重复操作或换标识接管。",
                ) from None
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ClientError(
                    "operation_in_progress",
                    f"另一个 start/finish 正在处理任务 {task_id}。",
                    "等待它结束并读回状态；不要并发重复操作或换标识接管。",
                ) from None
        locked = True
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def check_has_result(value: str) -> bool:
    """与 Hub 正式审查一致：只认实际执行结果，计划/跳过/未验证都不算。"""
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


def _finish_fingerprint(
    mode: str, summary: str, changed: list[str], checks: list[str],
    unverified: list[str], evidence: list[str], risk: str,
) -> str:
    raw = json.dumps(
        [mode, summary, changed, checks, unverified, evidence, risk],
        ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_finish_report_markdown(
    task: dict[str, Any], mode: str, operation_id: str, summary: str,
    changed: list[str], checks: list[str], evidence: list[str],
    unverified: list[str], risk: str,
) -> str:
    formal = mode == "standard"
    lines = [
        f"# {task.get('task_id')} · {'交付报告' if formal else '交付摘要'}",
        "",
        f"- 任务：{task.get('title')}",
        f"- 项目：{task.get('project_id') or '无项目'}",
        f"- 交付模式：{DELIVERY_LABELS[mode]}（{mode}）",
        f"- operation_id：{operation_id}",
    ]
    if formal:
        lines.append(f"- 任务 revision：{task.get('revision')}")
    lines += ["", "## 摘要", "", summary.strip(), ""]
    if formal or changed:
        lines += ["## 改动文件", ""] + ([f"- {item}" for item in changed] or ["- （未列出改动文件）"]) + [""]
    if formal or checks:
        lines += ["## 检查结果" if formal else "## 验证", ""]
        lines += ([f"- {item}" for item in checks] or ["- （未列出实际执行的检查）"]) + [""]
    if formal or unverified:
        lines += ["## 未验证项", ""] + ([f"- {item}" for item in unverified] or ["- 无"]) + [""]
    if formal or evidence:
        lines += ["## 证据", ""] + ([f"- {item}" for item in evidence] or ["- （未附证据）"]) + [""]
    if formal or risk:
        lines += ["## 剩余风险", "", risk or "无额外风险；未验证项见上。", ""]
    return "\n".join(lines).rstrip() + "\n"


def format_start_brief(
    task: dict[str, Any], cwd: str, matched_root: str, reports_dir: str, mode: str,
) -> str:
    task_id = str(task.get("task_id"))
    acceptance = acceptance_lines(task)
    lines = [
        f"任务：{task_id} · {task.get('status')} · {DELIVERY_LABELS[mode]}交付",
        f"标题：{task.get('title')}",
        f"执行者：{task.get('assigned_agent')} · revision {task.get('revision')}",
    ]
    if task.get("rework_note"):
        lines += ["", "本轮返工要求：", str(task["rework_note"]).strip()]
    lines += ["", "正文：", str(task.get("description") or "（任务未填写说明）").strip(), "", "验收："]
    lines += [f"- {item}" for item in acceptance] if acceptance else ["- 未单独列出；按标题、正文与需要时查看的备注执行。"]
    lines += ["", "必要路径：", f"- 工作目录：{cwd}"]
    if task.get("project_id") == "":
        lines.append("- 项目：无项目（不传 --project）")
    else:
        lines.append(f"- 项目：{task.get('project_id')}")
        lines.append(f"- 匹配登记根：{matched_root or '（显式指定，未匹配到登记根）'}")
    lines.append(f"- 报告目录：{os.path.join(reports_dir, task_id)}")
    return "\n".join(lines)


def _claim_error(exc: ClientError, task_id: str) -> ClientError:
    code = exc.code
    if code == "not_assignable":
        return ClientError(code, f"{exc.message}；未写入。", "由被指派者执行并传 --agent <执行者>；不要代领或改派。")
    if code == "already_claimed":
        return ClientError(code, f"{exc.message}；未重复认领。", "由持有本次领取的会话继续；不要换 operation-id 重试或接管他人任务。")
    if code == "invalid_state":
        return ClientError(code, f"{exc.message}；未写入。", "待审查由用户验收；返工先看返工要求；其他状态由用户处理，不要绕过。")
    if code == "version_conflict":
        return ClientError(code, f"任务 {task_id} 的 revision 已变化，未认领。", f"先 show {task_id} 核对最新内容；仍由你执行时再 start {task_id}。")
    if code == "scope_required":
        return ClientError(code, f"任务 {task_id} 要求先声明修改范围，未认领。", f"先 scopes {task_id} --path <范围> --kind dir --register --yes，再 start {task_id}。")
    if code == "scope_conflict":
        detail = f" {exc.hint}" if exc.hint else ""
        return ClientError(code, f"任务 {task_id} 的修改范围与其他进行中任务冲突，未认领。{detail}".rstrip(), "停止认领并由用户协调范围；不要释放或抢占他人范围。")
    if code in ("approval_invalid", "instance_mismatch", "approval_mismatch", "workspace_mismatch", "approval_stale", "approval_unclaimed"):
        return ClientError(code, f"任务 {task_id} 授权校验未通过，未认领：{exc.message}", "核对 --approval、--workspace 与任务 revision；失效授权需用户重新 approve。")
    if code == "operation_reused":
        return ClientError(code, "返工轮次不能复用上一轮的领取标识，未认领。", f"重新运行 start {task_id}，客户端会为新返工轮生成新的 operation-id。")
    return exc


def _finish_error(exc: ClientError, task_id: str) -> ClientError:
    code = exc.code
    if code == "version_conflict":
        return ClientError(code, f"任务 {task_id} 的 revision 已变化，未回交。", f"先 show {task_id} 看最新状态与说明；仍进行中再由原执行者确认后重跑 finish，已待审查则不要重复回交。")
    if code == "scope_violation":
        detail = f" {exc.hint}" if exc.hint else ""
        return ClientError(code, f"回交检测到修改范围之外的改动，未受理。{detail}".rstrip(), "停止并请用户确认范围；不要自行放行、改报告或覆盖他人内容。")
    if code == "review_requires_results":
        return ClientError(code, f"正式交付被 Hub 拒绝：检查项没有可验证的实际执行结果。", "用 --check \"命令 -> 实际结果\" 记录已运行项，未运行项写 --unverified。")
    if code == "review_requires_checks":
        return ClientError(code, "正式交付的授权范围缺少检查命令，回交未受理。", "由用户重新 approve 并在授权范围列出检查命令，再 start → finish。")
    if code in ("approval_invalid", "instance_mismatch", "approval_mismatch", "workspace_mismatch", "approval_stale", "approval_unclaimed"):
        return ClientError(code, f"任务 {task_id} 授权校验未通过，未回交：{exc.message}", "核对 --approval 与 --workspace；领取后任务若被外部更新或授权失效，需用户重新 approve。")
    if code == "report_operation_conflict":
        return ClientError(code, f"任务 {task_id} 的回交内容与已记录内容不同，拒绝覆盖：{exc.message}", "已有回交或待确认操作不可改摘要/报告；先 show 读回状态，返工由用户退回后重新 start → finish。")
    if code == "invalid_evidence":
        return ClientError(code, f"证据不可用：{exc.message}", "只提交 Hub 白名单内、真实存在的必要证据；不要复制凭据或密钥。")
    return exc


def start_task(
    endpoint: Endpoint, task_id: str, cwd: str, project_id: str | None, agent: str,
    approval_id: str = "", workspace: str = "",
) -> tuple[str, dict[str, Any]]:
    """一次调用完成发现后的全部接单动作；只在用户明确交办后使用。"""
    task_id = task_id.strip().upper()
    cwd = os.path.abspath(cwd)
    agent = (agent or "DSH").strip()
    key = _state_key(endpoint, task_id, cwd, agent)
    with _operation_lock(key, task_id):
        detail = get_task(endpoint, task_id)
        task = detail["task"]
        project, matched_root, warnings = resolve_task_project(endpoint, task, cwd, project_id)
        mode = task_delivery_mode(task, project)
        state = _load_work_state(key)
        claim = state.get("claim") if isinstance(state.get("claim"), dict) else {}
        status = str(task.get("status") or "")
        assigned = str(task.get("assigned_agent") or "未指派")
        if claim.get("operation_id") and status == "进行中" and assigned == agent and task.get("claim_operation_id") == claim["operation_id"]:
            if claim.get("status") != "claimed":
                claim["status"] = "claimed"
                claim["claimed_revision"] = task.get("revision")
                _save_work_state(key, state)
            text = format_start_brief(task, cwd, matched_root, endpoint.reports_dir, mode)
            if warnings:
                text += "\n注意：" + "；".join(warnings)
            meta = {
                "ok": True, "endpoint": endpoint.url, "task_id": task_id, "status": status,
                "revision": task.get("revision"), "agent": agent, "delivery_mode": mode,
                "delivery_label": DELIVERY_LABELS[mode], "workspace": cwd,
                "project": project.get("id"), "matched_root": matched_root,
                "operation_id": claim["operation_id"], "idempotent": True, "warnings": warnings,
            }
            return text, meta
        if status == "需返工":
            state = {"version": 1, "instance_id": endpoint.instance_id, "task_id": task_id, "agent": agent, "cwd": normalize_path(cwd)}
            claim = {}
        elif status not in CLAIMABLE_STATUSES:
            if status == "进行中":
                raise ClientError("already_claimed", f"任务 {task_id} 已由 {assigned} 领取，未重复认领。", "由持有本次领取的会话继续；不要新开 operation-id、接管或重复 start。")
            if status == "待审查":
                raise ClientError("invalid_state", f"任务 {task_id} 已回交为待审查，无需重复 start。", "等待用户验收；只有用户退回返工后才重新 start。")
            raise ClientError("invalid_state", f"任务 {task_id} 当前为「{status}」，不能 start，未写入。", "已完成/已取消/待体验/待核实由用户处理；不要绕过状态。")
        if agent in ("未指派", "人工"):
            raise ClientError("not_assignable", f"执行者「{agent}」不能认领任务 {task_id}，未写入。", "由真实执行 Agent 运行 start；不要用占位执行者认领。")
        if assigned not in (agent, "未指派"):
            raise ClientError("not_assignable", f"任务 {task_id} 已指派给「{assigned}」，当前执行者「{agent}」不能认领，未写入。", "由被指派者执行并传 --agent <执行者>；未指派任务可由任一启用执行者认领。")
        reuse_claim = bool(claim.get("operation_id")) and claim.get("status") == "pending"
        if reuse_claim:
            if approval_id and approval_id.strip() != str(claim.get("approval_id") or ""):
                raise ClientError("operation_in_progress", f"任务 {task_id} 上次 start 的授权参数尚待确认，不能更换。", f"用原参数重跑 start {task_id} 读回结果；或先 show {task_id} 确认未领取，再联系用户处理授权。")
            op = str(claim["operation_id"])
            expected = int(claim.get("expected_revision") if claim.get("expected_revision") is not None else task.get("revision"))
            eff_approval = str(claim.get("approval_id") or "")
            eff_workspace = str(claim.get("workspace") or (cwd if eff_approval else ""))
        else:
            op = _new_operation_id("claim", task_id)
            expected = int(task.get("revision") or 0)
            eff_approval = (approval_id or "").strip()
            eff_workspace = (workspace or cwd) if eff_approval else (workspace or cwd)
            state = {"version": 1, "instance_id": endpoint.instance_id, "task_id": task_id, "agent": agent, "cwd": normalize_path(cwd)}
            claim = {
                "operation_id": op, "expected_revision": expected, "approval_id": eff_approval,
                "workspace": eff_workspace, "status": "pending", "task_revision": expected,
            }
            state["claim"] = claim
            _save_work_state(key, state)
        body = {
            "expected_revision": expected, "agent": agent, "operation_id": op,
            "approval_id": eff_approval, "workspace": eff_workspace,
        }
        try:
            http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}/claim"), "POST", body)
        except ClientError as exc:
            if exc.code in UNCERTAIN_NETWORK_CODES:
                try:
                    after = get_task(endpoint, task_id)["task"]
                except ClientError as read_exc:
                    raise ClientError("timeout_unconfirmed", f"领取结果未确认：{exc.message}；读回失败：{read_exc.message}", f"确认 Hub 可用后重跑同一 start {task_id}；会读回并复用 operation_id={op}，不要换新标识。") from None
                if after.get("status") == "进行中" and after.get("assigned_agent") == agent and after.get("claim_operation_id") == op:
                    claim["status"] = "claimed"
                    claim["claimed_revision"] = after.get("revision")
                    state["claim"] = claim
                    _save_work_state(key, state)
                    text = format_start_brief(after, cwd, matched_root, endpoint.reports_dir, mode)
                    if warnings:
                        text += "\n注意：" + "；".join(warnings)
                    meta = {
                        "ok": True, "endpoint": endpoint.url, "task_id": task_id, "status": "进行中",
                        "revision": after.get("revision"), "agent": agent, "delivery_mode": mode,
                        "delivery_label": DELIVERY_LABELS[mode], "workspace": cwd,
                        "project": project.get("id"), "matched_root": matched_root,
                        "operation_id": op, "recovered": True, "warnings": warnings,
                    }
                    return text, meta
                if after.get("status") in CLAIMABLE_STATUSES:
                    raise ClientError("timeout_unconfirmed", f"领取结果未确认：{exc.message}；读回仍为「{after.get('status')}」revision {after.get('revision')}。", f"服务恢复后重跑同一 start {task_id}；会复用 operation_id={op}，不会重复认领。") from None
                if after.get("status") == "进行中":
                    raise ClientError("already_claimed", f"任务 {task_id} 已由 {after.get('assigned_agent')} 领取，本次未重复写入。", "由持有领取的会话继续；不要接管。") from None
                raise ClientError("invalid_state", f"领取结果未确认；读回状态为「{after.get('status')}」，不能继续。", f"先 show {task_id} 核对；待审查/已完成等状态由用户处理。") from None
            if claim.get("operation_id") == op and state.get("claim"):
                state.pop("claim", None)
                _save_work_state(key, state)
            raise _claim_error(exc, task_id) from None
        try:
            after = get_task(endpoint, task_id)["task"]
        except ClientError as read_exc:
            raise ClientError("timeout_unconfirmed", f"领取已提交，但状态复读失败：{read_exc.message}", f"服务恢复后重跑同一 start {task_id}；会读回并复用 operation_id={op}，不会重复认领。") from None
        if after.get("status") != "进行中" or after.get("assigned_agent") != agent or after.get("claim_operation_id") != op:
            raise ClientError("bad_response", f"领取请求已返回，但读回的任务不属于本次领取（operation_id={op}），未确认成功。", f"先 show {task_id} 核对；不要重复认领或接管。")
        claim["status"] = "claimed"
        claim["claimed_revision"] = after.get("revision")
        state["claim"] = claim
        _save_work_state(key, state)
        text = format_start_brief(after, cwd, matched_root, endpoint.reports_dir, mode)
        if warnings:
            text += "\n注意：" + "；".join(warnings)
        meta = {
            "ok": True, "endpoint": endpoint.url, "task_id": task_id, "status": "进行中",
            "revision": after.get("revision"), "agent": agent, "delivery_mode": task_delivery_mode(after, project),
            "delivery_label": DELIVERY_LABELS[task_delivery_mode(after, project)], "workspace": cwd,
            "project": project.get("id"), "matched_root": matched_root,
            "operation_id": op, "warnings": warnings,
        }
        return text, meta


def format_finish_success(task_id: str, status: str, report_path: str) -> str:
    return f"任务：{task_id} · 状态：{status}\n报告：{report_path}"


def finish_task(
    endpoint: Endpoint, task_id: str, cwd: str, project_id: str | None, agent: str,
    summary: str, changed_file: list[str], checks: list[str], unverified: list[str],
    evidence: list[str], risk: str = "", approval_id: str = "", workspace: str = "",
) -> tuple[str, dict[str, Any]]:
    """生成交付报告并一次调用完成回交；成功只返任务号、待审查状态和报告位置。"""
    task_id = task_id.strip().upper()
    cwd = os.path.abspath(cwd)
    agent = (agent or "DSH").strip()
    summary = (summary or "").strip()
    if not summary:
        raise ClientError("invalid_summary", "finish 需要非空的 --summary。", "写一句实际完成了什么；未运行项放 --unverified。")
    if len(summary) > 4000:
        raise ClientError("invalid_summary", "完成摘要不能超过 4000 字符。", "压缩成简短摘要，详细内容留在报告附件。")
    summary = summary
    changed = [str(item).strip() for item in changed_file if str(item).strip()]
    checks = [str(item).strip() for item in checks if str(item).strip()]
    unverified = [str(item).strip() for item in unverified if str(item).strip()]
    risk = (risk or "").strip()
    evidence_paths: list[str] = []
    for item in evidence:
        raw = str(item).strip()
        if not raw:
            continue
        path = raw if os.path.isabs(raw) else os.path.join(cwd, raw)
        if not os.path.exists(path):
            raise ClientError("invalid_evidence", f"证据路径不存在：{raw}", "只附真实存在且 Hub 可读的必要文件；不需要附件时省略 --evidence。")
        evidence_paths.append(path)
    evidence = evidence_paths
    key = _state_key(endpoint, task_id, cwd, agent)
    with _operation_lock(key, task_id):
        detail = get_task(endpoint, task_id)
        task = detail["task"]
        project, matched_root, warnings = resolve_task_project(endpoint, task, cwd, project_id)
        mode = task_delivery_mode(task, project)
        state = _load_work_state(key)
        report_state = state.get("report") if isinstance(state.get("report"), dict) else {}
        fingerprint = _finish_fingerprint(mode, summary, changed, checks, unverified, evidence, risk)
        status = str(task.get("status") or "")
        if status == "待审查":
            if report_state.get("operation_id") and task.get("report_operation_id") == report_state.get("operation_id"):
                if report_state.get("fingerprint") != fingerprint:
                    raise ClientError("already_finished", f"任务 {task_id} 已回交为待审查，不接受不同的交付内容。", "当前交付已受理；变更须由用户退回返工后重新 start → finish。")
                report_path = str(task.get("report_path") or report_state.get("path") or "")
                meta = {
                    "ok": True, "endpoint": endpoint.url, "task_id": task_id, "status": status,
                    "revision": task.get("revision"), "report_path": report_path,
                    "delivery_mode": mode, "delivery_label": DELIVERY_LABELS[mode],
                    "operation_id": report_state["operation_id"], "idempotent": True,
                }
                return format_finish_success(task_id, status, report_path), meta
            raise ClientError("already_finished", f"任务 {task_id} 已处于待审查，未重复回交。", "等待用户审查；返工须由用户退回后重新 start → finish。")
        if status == "需返工":
            raise ClientError("invalid_state", f"任务 {task_id} 当前为「需返工」，尚未重新领取。", f"先 start {task_id} 读取本轮返工要求，工作实际完成后才 finish。")
        if status in CLAIMABLE_STATUSES:
            raise ClientError("invalid_state", f"任务 {task_id} 当前为「{status}」，尚未由 start 领取。", f"先运行 start {task_id} 开始工作；不要直接回交。")
        if status in CLOSED_STATUSES:
            raise ClientError("invalid_state", f"任务 {task_id} 为「{status}」，不能回交。", "已结束任务不可覆盖；如需继续由用户新建或恢复任务。")
        if status != "进行中":
            raise ClientError("invalid_state", f"任务 {task_id} 当前为「{status}」，finish 只回交进行中的任务。", "等待用户处理；阻塞等情况用旧 report --status 阻塞，不要标已完成。")
        assigned = str(task.get("assigned_agent") or "")
        if assigned != agent:
            raise ClientError("not_assignable", f"任务 {task_id} 的当前执行者是「{assigned or '未指派'}」，{agent} 不能 finish，未写入。", "由实际领取者本人回交；其他 Agent 不要代交或重新认领。")
        stale_claim = (state.get("claim") or {}).get("operation_id")
        if stale_claim and task.get("claim_operation_id") != stale_claim:
            raise ClientError("already_claimed", f"任务 {task_id} 的领取已变化，与本地 start 记录不一致，未回交。", f"先 show {task_id} 核对；不要覆盖新的领取或他人工作。")
        for item in checks:
            if not check_has_result(item):
                raise ClientError("invalid_check_result", f"检查项没有可核实的实际执行结果：{item}", "未运行/跳过/只有命令的项不能当作通过；移到 --unverified，--check 只写「命令 -> 实际结果」。")
        if mode == "standard" and not any(check_has_result(item) for item in checks):
            raise ClientError("review_requires_results", f"任务 {task_id} 是正式交付，至少需要一条实际执行的检查结果。", "补写 --check \"命令 -> 实际结果\"；确实未运行的测试写到 --unverified，不能标为通过。")
        state_claim = state.get("claim") if isinstance(state.get("claim"), dict) else {}
        reuse_report = bool(report_state.get("operation_id")) and report_state.get("status") == "pending" and report_state.get("claim_operation_id") == (task.get("claim_operation_id") or "")
        if reuse_report:
            if report_state.get("fingerprint") != fingerprint:
                raise ClientError("report_operation_conflict", f"任务 {task_id} 上次 finish 尚待确认，不能更改摘要、改动文件、检查或证据。", f"用原参数原样重跑同一 finish {task_id}；会复用 operation_id 并先读回，不会重复写入。若任务已变化先 show。")
            op = str(report_state["operation_id"])
            path = str(report_state["path"])
            expected_revision = int(report_state.get("expected_revision"))
            eff_approval = str(report_state.get("approval_id") or "")
            eff_workspace = str(report_state.get("workspace") or "")
            if approval_id and approval_id.strip() != eff_approval:
                raise ClientError("report_operation_conflict", f"任务 {task_id} 上次 finish 的授权参数尚待确认，不能更换。", f"用原参数重跑 finish {task_id} 先读回；或 show {task_id} 确认是否已受理。")
        else:
            if approval_id.strip():
                eff_approval = approval_id.strip()
                eff_workspace = workspace or str(state_claim.get("workspace") or cwd)
            elif not approval_id and not state_claim.get("approval_id"):
                eff_approval = ""
                eff_workspace = ""
            else:
                eff_approval = str(state_claim.get("approval_id") or "")
                eff_workspace = str(workspace or state_claim.get("workspace") or cwd) if eff_approval else ""
            op = _new_operation_id("finish", task_id)
            path = default_report_path(endpoint.reports_dir, task_id, op)
            expected_revision = int(task.get("revision") or 0)
            report_state = {
                "operation_id": op, "path": path, "status": "pending",
                "claim_operation_id": str(task.get("claim_operation_id") or ""),
                "expected_revision": expected_revision, "approval_id": eff_approval,
                "workspace": eff_workspace, "summary": summary, "fingerprint": fingerprint,
            }
            state.setdefault("version", 1)
            state.setdefault("instance_id", endpoint.instance_id)
            state["task_id"] = task_id
            state["agent"] = agent
            state["cwd"] = normalize_path(cwd)
            state["report"] = report_state
            _save_work_state(key, state)
        content = build_finish_report_markdown(task, mode, op, summary, changed, checks, evidence, unverified, risk)
        try:
            _write_report_once(path, content)
        except ClientError as exc:
            if exc.code == "report_operation_conflict":
                raise ClientError(exc.code, exc.message, "复用上次 finish 的原参数读回结果；不要修改已写入的报告或另换标识覆盖。") from None
            raise
        body = {
            "operation_id": op, "expected_revision": expected_revision, "summary": summary,
            "report_path": path, "evidence": evidence, "checks": checks, "status": "待审查",
            "note": "", "approval_id": eff_approval, "workspace": eff_workspace,
        }
        try:
            http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}/report"), "POST", body)
        except ClientError as exc:
            if exc.code in UNCERTAIN_NETWORK_CODES:
                try:
                    after = get_task(endpoint, task_id)["task"]
                except ClientError as read_exc:
                    raise ClientError("timeout_unconfirmed", f"回交结果未确认：{exc.message}；读回失败：{read_exc.message}", f"服务恢复后原样重跑同一 finish {task_id}；会复用 operation_id 并先读回，不要改摘要或另换标识。") from None
                if after.get("status") == "待审查" and after.get("report_operation_id") == op:
                    report_state["status"] = "submitted"
                    state["report"] = report_state
                    _save_work_state(key, state)
                    report_path = str(after.get("report_path") or path)
                    meta = {
                        "ok": True, "endpoint": endpoint.url, "task_id": task_id, "status": "待审查",
                        "revision": after.get("revision"), "report_path": report_path,
                        "delivery_mode": mode, "delivery_label": DELIVERY_LABELS[mode],
                        "operation_id": op, "recovered": True,
                    }
                    return format_finish_success(task_id, "待审查", report_path), meta
                if after.get("status") == "进行中" and str(after.get("revision")) == str(expected_revision):
                    raise ClientError("timeout_unconfirmed", f"回交结果未确认：{exc.message}；任务仍为进行中。", f"服务恢复后原样重跑同一 finish {task_id}；会复用 operation_id，不要改摘要或另换标识。") from None
                if after.get("status") == "待审查":
                    raise ClientError("already_finished", f"任务 {task_id} 已由其他回交待审查，本次不再写入。", f"先 show {task_id} 核对报告；不要覆盖已受理内容。") from None
                raise ClientError("timeout_unconfirmed", f"回交结果未确认：{exc.message}；读回状态为「{after.get('status')}」revision {after.get('revision')}。", f"先 show {task_id} 核对；不要盲重试或覆盖，必要时请用户处理。") from None
            if (state.get("report") or {}).get("operation_id") == op and exc.code != "report_operation_conflict":
                state.pop("report", None)
                _save_work_state(key, state)
            raise _finish_error(exc, task_id) from None
        try:
            after = get_task(endpoint, task_id)["task"]
        except ClientError as read_exc:
            raise ClientError("timeout_unconfirmed", f"回交请求已返回，但状态复读失败：{read_exc.message}", f"不要更改摘要；服务恢复后重跑同一 finish {task_id}，会先读回确认，不重复写入。") from None
        stored_path = str(after.get("report_path") or "")
        if after.get("status") != "待审查" or after.get("report_operation_id") != op or not stored_path:
            raise ClientError("bad_response", f"回交请求已返回，但读回未确认 {task_id} 待审查或报告归属。", f"先 show {task_id} 核对状态与报告；不要换 operation-id 重复回交。")
        report_state["status"] = "submitted"
        state["report"] = report_state
        _save_work_state(key, state)
        meta = {
            "ok": True, "endpoint": endpoint.url, "task_id": task_id, "status": after.get("status"),
            "revision": after.get("revision"), "report_path": stored_path,
            "delivery_mode": mode, "delivery_label": DELIVERY_LABELS[mode],
            "operation_id": op,
        }
        return format_finish_success(task_id, str(after.get("status")), stored_path), meta


# ---------------------------------------------------------------- CLI


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--endpoint", help="覆盖端点（仅回环 http://）")
    parser.add_argument("--port", type=int, help="覆盖端口（等价 PROJECTHUB_PORT）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")



def _guard_task_project(endpoint: Endpoint, task_id: str, cwd: str, project_id: str | None):
    task = get_task(endpoint, task_id)["task"]
    project, matched_root, warnings = resolve_project(cwd, list_projects(endpoint), project_id)
    if str(task.get("project_id")) != str(project.get("id")):
        raise ClientError(
            "cross_project",
            f"任务 {task.get('task_id')} 属于项目 {task.get('project_id')}，当前目录匹配到 {project.get('id')}",
            "跨项目操作已停止；请用户确认是否切换目录或显式指定项目",
        )
    return task, project, matched_root, warnings


def latest_task(endpoint: Endpoint, cwd: str, task_id: str | None, project_id: str | None) -> str:
    project, matched_root, warnings = resolve_project(cwd, list_projects(endpoint), project_id)
    if task_id:
        task = get_task(endpoint, task_id)["task"]
        if str(task.get("project_id")) != str(project.get("id")):
            raise ClientError("cross_project", f"任务属于项目 {task.get('project_id')}，当前目录匹配到 {project.get('id')}", "已停止")
        text = format_preview(task, cwd, matched_root, endpoint.reports_dir)
        text += "\n（本次显式指定了任务号，按显式任务处理，不按「项目最新」切换）"
    else:
        data = http_json(api_url(endpoint, f"/api/tasks?project_id={urllib.parse.quote(str(project.get('id')))}&limit=500"))
        latest = (data.get("latest_by_project") or {}).get(str(project.get("id"))) or data.get("latest_task_id")
        if not latest:
            raise ClientError("no_latest", f"项目 {project.get('id')} 没有可用的最新任务", "可能全部已删除或已归档；请让用户确认")
        task = get_task(endpoint, latest)["task"]
        text = format_preview(task, cwd, matched_root, endpoint.reports_dir)
        if task.get("status") in ("已完成", "已取消", "待核实"):
            text += f"\n注意：项目最新任务当前状态为「{task.get('status')}」，不能直接执行；请让用户决定下一步。"
        else:
            text += "\n这是项目当前最新任务（未删除、未归档，按创建顺序）；预览只读，领取需要用户明确授权。"
    if warnings:
        text += "\n注意：" + "；".join(warnings)
    return text


def delete_task(
    endpoint: Endpoint,
    task_id: str,
    cwd: str,
    project_id: str | None,
    yes: bool,
    operation_id: str,
) -> str:
    task, project, matched_root, warnings = _guard_task_project(endpoint, task_id, cwd, project_id)
    settings = http_json(api_url(endpoint, "/api/settings")).get("settings") or {}
    if not (settings.get("task_policy") or {}).get("allow_ai_delete"):
        raise ClientError(
            "delete_disabled",
            "「允许 AI 在明确授权后删除任务」开关未开启，本次未做任何写入。",
            "请让用户在网页设置里开启该开关后再重试；开关默认关闭。",
        )
    if task.get("status") in ("已完成", "已取消"):
        raise ClientError("invalid_state", f"任务状态为「{task.get('status')}」，不执行 AI 删除", "请让用户确认是否需要人工处理")
    operation_id = (operation_id or "").strip()
    if not operation_id:
        raise ClientError("operation_id_required", "删除必须提供稳定 --operation-id", "生成一次并保留；重试必须复用同一个值")
    preview = format_preview(task, cwd, matched_root, endpoint.reports_dir)
    action = (
        f"将执行：POST /api/tasks/{task.get('task_id')}/delete（软删除，可 restore）\n"
        f"绑定：instance={endpoint.instance_id} project={task.get('project_id')} "
        f"task={task.get('task_id')} revision={task.get('revision')}"
    )
    if not yes:
        raise ClientError(
            "needs_authorization",
            preview + "\n" + action + "\n尚未删除。",
            "删除是写操作，需要用户看到上面的绑定后明确同意；确认后加 --yes 重跑，重试复用同一个 --operation-id",
        )
    approval = {
        "kind": "delete",
        "instance_id": endpoint.instance_id,
        "project_id": task.get("project_id"),
        "task_id": task.get("task_id"),
        "title": task.get("title"),
        "revision": task.get("revision"),
    }
    payload = http_json(
        api_url(endpoint, f"/api/tasks/{urllib.parse.quote(str(task.get('task_id')))}/delete"),
        "POST",
        {"approval": approval, "operation_id": operation_id},
    )
    suffix = "（幂等：该 operation_id 已删除过）" if payload.get("duplicate") else ""
    text = f"已软删除 {task.get('task_id')}（revision {task.get('revision')}）{suffix}；如需恢复用 restore。"
    if warnings:
        text += "\n注意：" + "；".join(warnings)
    return text


def restore_task(endpoint: Endpoint, task_id: str, yes: bool) -> str:
    if not yes:
        raise ClientError(
            "needs_authorization",
            f"将执行：POST /api/tasks/{task_id}/restore（恢复软删除任务）\n尚未恢复。",
            "恢复是写操作，确认后加 --yes 重跑",
        )
    payload = http_json(api_url(endpoint, f"/api/tasks/{urllib.parse.quote(task_id)}/restore"), "POST", {})
    task = payload.get("task") or {}
    return f"已恢复 {task.get('task_id')}，状态「{task.get('status')}」、revision {task.get('revision')}。"


def archive_task(
    endpoint: Endpoint,
    task_id: str,
    cwd: str,
    project_id: str | None,
    archived: bool,
    yes: bool,
) -> str:
    task, project, matched_root, warnings = _guard_task_project(endpoint, task_id, cwd, project_id)
    action = "归档" if archived else "取消归档"
    preview = format_preview(task, cwd, matched_root, endpoint.reports_dir)
    if not yes:
        raise ClientError(
            "needs_authorization",
            preview + f"\n将执行：POST /api/tasks/{task.get('task_id')}/archive（archived={archived}，expected_revision={task.get('revision')}）\n尚未{action}。",
            "归档会改变项目「最新任务」计算，确认后加 --yes 重跑",
        )
    payload = http_json(
        api_url(endpoint, f"/api/tasks/{urllib.parse.quote(str(task.get('task_id')))}/archive"),
        "POST",
        {"archived": archived, "expected_revision": task.get("revision")},
    )
    fresh = payload.get("task") or {}
    text = f"已{action} {task.get('task_id')}，revision {fresh.get('revision')}。"
    if warnings:
        text += "\n注意：" + "；".join(warnings)
    return text

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ProjectHub DSH 客户端")
    _add_common(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("discover", help="发现并校验端点")

    projects = sub.add_parser("projects", help="列出已登记项目")
    projects.add_argument("--cwd", default=None, help="用于匹配的目录（默认当前目录）")

    listing = sub.add_parser("list", help="列出任务")
    listing.add_argument("--project", dest="project_id")
    listing.add_argument("--status")
    listing.add_argument("--limit", type=int, default=20)

    preview = sub.add_parser("preview", help="只读预览任务并匹配项目")
    preview.add_argument("task_id")
    preview.add_argument("--cwd", default=None)
    preview.add_argument("--project", dest="project_id", help="冲突时显式指定项目 ID")

    show = sub.add_parser("show", help="读取单个任务")
    show.add_argument("task_id")

    latest = sub.add_parser("latest", help="预览项目最新任务（显式任务号优先）")
    latest.add_argument("task_id", nargs="?", default=None)
    latest.add_argument("--cwd", default=None)
    latest.add_argument("--project", dest="project_id")

    delete = sub.add_parser("delete", help="AI 授权软删除（需要开关与 --yes）")
    delete.add_argument("task_id")
    delete.add_argument("--cwd", default=None)
    delete.add_argument("--project", dest="project_id")
    delete.add_argument("--operation-id", required=True)
    delete.add_argument("--yes", action="store_true")

    restore = sub.add_parser("restore", help="恢复软删除任务（需要 --yes）")
    restore.add_argument("task_id")
    restore.add_argument("--yes", action="store_true")

    archive = sub.add_parser("archive", help="归档/取消归档（需要 --yes）")
    archive.add_argument("task_id")
    archive.add_argument("--cwd", default=None)
    archive.add_argument("--project", dest="project_id")
    archive.add_argument("--unarchive", action="store_true")
    archive.add_argument("--yes", action="store_true")

    start = sub.add_parser("start", help="一次完成定位、核对与条件认领，返回任务简报（仅在用户明确交办执行后使用）")
    start.add_argument("task_id")
    start.add_argument("--cwd", default=None)
    start.add_argument("--project", dest="project_id")
    start.add_argument("--agent", default="DSH", help="执行者，默认 DSH；卡片指派给其他执行者时传对应 ID")
    start.add_argument("--approval", default="", help="显式授权流程的 approval_id（普通任务不需要）")
    start.add_argument("--workspace", default="", help="授权绑定的工作目录")

    finish = sub.add_parser("finish", help="自动生成交付报告、条件回交并复读；正式任务要求实际检查结果")
    finish.add_argument("task_id")
    finish.add_argument("--summary", required=True, help="实际完成的简短摘要")
    finish.add_argument("--cwd", default=None)
    finish.add_argument("--project", dest="project_id")
    finish.add_argument("--agent", default="DSH", help="实际领取者，默认 DSH")
    finish.add_argument("--changed-file", action="append", default=[])
    finish.add_argument("--check", action="append", default=[], help="已实际执行的检查，如 \"pytest -q -> 12 passed\"")
    finish.add_argument("--unverified", action="append", default=[], help="未运行/未验证项，不当作通过")
    finish.add_argument("--risk", default="", help="剩余风险（可选）")
    finish.add_argument("--evidence", action="append", default=[], help="必要证据文件（可选，可重复）")
    finish.add_argument("--approval", default="", help="显式授权流程的 approval_id")
    finish.add_argument("--workspace", default="", help="授权绑定的工作目录")

    claim = sub.add_parser("claim", help="条件领取（需要 --yes）")
    claim.add_argument("task_id")
    claim.add_argument("--cwd", default=None)
    claim.add_argument("--project", dest="project_id")
    claim.add_argument("--agent", default="DSH", help="认领者，默认 DSH；卡片指派给其他执行者时传对应的 --agent")
    claim.add_argument("--yes", action="store_true", help="提交已交办任务的认领；省略时仅预览")
    claim.add_argument(
        "--operation-id",
        default="",
        help="领取操作标识，必填；生成唯一值，重试必须复用同一个值",
    )
    claim.add_argument("--approval", default="", help="approve 生成的 approval_id")
    claim.add_argument("--workspace", default="", help="授权时确认的工作目录")

    scopes = sub.add_parser("scopes", help="查看/检查/登记/释放修改范围")
    scopes.add_argument("task_id")
    scopes.add_argument("--path", action="append", default=[])
    scopes.add_argument("--kind", default="file", choices=["file", "dir"])
    scopes.add_argument("--repo", default="")
    scopes.add_argument("--check", action="store_true")
    scopes.add_argument("--register", action="store_true")
    scopes.add_argument("--release", action="store_true")
    scopes.add_argument("--reason", default="")
    scopes.add_argument("--yes", action="store_true")

    discuss = sub.add_parser("discuss", help="查看或发表任务讨论")
    discuss.add_argument("task_id")
    discuss.add_argument("--post", default="")
    discuss.add_argument("--kind", default="question", choices=["question", "blocker", "handoff"])
    discuss.add_argument("--related-task", default="")
    discuss.add_argument("--author", default="DSH")
    discuss.add_argument("--yes", action="store_true")

    verify = sub.add_parser("verify", help="查看或记录测试验证")
    verify.add_argument("task_id")
    verify.add_argument("--record", action="store_true")
    verify.add_argument("--command-id", default="")
    verify.add_argument("--result", default="passed", choices=["passed", "failed", "blocked"])
    verify.add_argument("--evidence", default="")
    verify.add_argument("--notes", default="")
    verify.add_argument("--yes", action="store_true")

    approve = sub.add_parser("approve", help="把一次预览固化成 approval（需要 --yes）")
    approve.add_argument("task_id")
    approve.add_argument("--cwd", default=None)
    approve.add_argument("--project", dest="project_id")
    approve.add_argument("--workspace", default="", help="规范化工作目录，默认当前目录")
    approve.add_argument("--git-root", default="", help="Git 根，默认匹配根")
    approve.add_argument("--summary", default="")
    approve.add_argument("--changed-file", action="append", default=[])
    approve.add_argument("--check", action="append", default=[])
    approve.add_argument("--evidence", action="append", default=[])
    approve.add_argument("--risk", default="")
    approve.add_argument("--yes", action="store_true", help="用户已确认预览与范围")

    report = sub.add_parser("report", help="写报告并幂等回交（需要 --yes 才写入）")
    report.add_argument("task_id")
    report.add_argument("--operation-id", required=True)
    report.add_argument("--summary", required=True)
    report.add_argument("--cwd", default=None)
    report.add_argument("--project", dest="project_id")
    report.add_argument("--agent", default="DSH", help="无项目任务回交时核对的执行者")
    report.add_argument("--changed-file", action="append", default=[])
    report.add_argument("--check", action="append", default=[])
    report.add_argument("--evidence", action="append", default=[])
    report.add_argument("--risk", default="")
    report.add_argument("--note", default="")
    report.add_argument("--status", default="待审查", choices=["待审查", "阻塞"])
    report.add_argument("--report-file", default=None)
    report.add_argument("--approval", default="", help="approve 生成的 approval_id")
    report.add_argument("--workspace", default="", help="授权时确认的工作目录")
    report.add_argument("--yes", action="store_true", help="用户已明确授权回交")
    return parser


def _print(obj: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    elif isinstance(obj, str):
        print(obj)
    else:
        print(json.dumps(obj, ensure_ascii=False, indent=2))


def run(args: argparse.Namespace) -> tuple[dict[str, Any] | str, int]:
    endpoint = discover(args.endpoint, getattr(args, "port", None))
    cwd = os.path.abspath(getattr(args, "cwd", None) or os.getcwd())

    if args.command == "discover":
        return {
            "url": endpoint.url,
            "source": endpoint.source,
            "version": endpoint.version,
            "instance_id": endpoint.instance_id,
            "reports_dir": endpoint.reports_dir,
            "warnings": endpoint.warnings,
        }, EXIT_OK

    if args.command == "projects":
        projects = list_projects(endpoint)
        matched = None
        try:
            project, root, warnings = resolve_project(cwd, projects)
            matched = {"project": project.get("id"), "root": root, "warnings": warnings}
        except ClientError as exc:
            matched = {"project": None, "root": None, "error": exc.code, "message": exc.message}
        return {"endpoint": endpoint.url, "cwd": cwd, "matched": matched, "projects": projects}, EXIT_OK

    if args.command == "list":
        tasks = list_tasks(endpoint, args.project_id, args.status, args.limit)
        return {"endpoint": endpoint.url, "count": len(tasks), "tasks": tasks}, EXIT_OK

    if args.command == "show":
        detail = get_task(endpoint, args.task_id)
        return detail, EXIT_OK

    if args.command == "preview":
        detail = get_task(endpoint, args.task_id)
        task = detail["task"]
        project, matched_root, warnings = resolve_task_project(endpoint, task, cwd, args.project_id)
        text = format_preview(detail["task"], cwd, matched_root, endpoint.reports_dir)
        if warnings:
            text += "\n注意：" + "；".join(warnings)
        return {"endpoint": endpoint.url, "preview": text, "task": detail["task"], "project": project.get("id")}, EXIT_OK

    if args.command == "latest":
        text = latest_task(endpoint, cwd, args.task_id, args.project_id)
        return text, EXIT_OK

    if args.command == "delete":
        text = delete_task(endpoint, args.task_id, cwd, args.project_id, args.yes, args.operation_id)
        return text, EXIT_OK

    if args.command == "restore":
        return restore_task(endpoint, args.task_id, args.yes), EXIT_OK

    if args.command == "archive":
        text = archive_task(endpoint, args.task_id, cwd, args.project_id, not args.unarchive, args.yes)
        return text, EXIT_OK

    if args.command == "start":
        text, meta = start_task(
            endpoint, args.task_id, cwd, args.project_id, args.agent,
            args.approval, args.workspace,
        )
        return (meta if args.json else text), EXIT_OK

    if args.command == "finish":
        text, meta = finish_task(
            endpoint, args.task_id, cwd, args.project_id, args.agent,
            args.summary, args.changed_file, args.check, args.unverified,
            args.evidence, args.risk, args.approval, args.workspace,
        )
        return (meta if args.json else text), EXIT_OK

    if args.command == "scopes":
        return scopes_command(endpoint, args), EXIT_OK

    if args.command == "discuss":
        return discuss_command(endpoint, args), EXIT_OK

    if args.command == "verify":
        return verify_command(endpoint, args), EXIT_OK

    if args.command == "approve":
        detail = get_task(endpoint, args.task_id)
        task = detail["task"]
        project, matched_root, warnings = resolve_task_project(endpoint, task, cwd, args.project_id)
        text = approve_task(
            endpoint, args.task_id, cwd, project, matched_root, args.yes,
            args.workspace, args.git_root, args.summary,
            args.changed_file, args.check, args.evidence, args.risk, task=task,
        )
        if warnings:
            text += "\n注意：" + "；".join(warnings)
        return text, EXIT_OK

    if args.command == "claim":
        detail = get_task(endpoint, args.task_id)
        task = detail["task"]
        project, matched_root, warnings = resolve_task_project(endpoint, task, cwd, args.project_id)
        text = claim_task(
            endpoint, args.task_id, cwd, project, matched_root, args.yes,
            args.operation_id, args.approval, args.workspace, agent=args.agent, task=task,
        )
        if warnings:
            text += "\n注意：" + "；".join(warnings)
        return text, EXIT_OK

    if args.command == "report":
        detail = get_task(endpoint, args.task_id)
        task = detail["task"]
        project, matched_root, warnings = resolve_task_project(endpoint, task, cwd, args.project_id)
        if task.get("project_id") == "" and task.get("assigned_agent") != args.agent:
            raise ClientError("not_assignable", "无项目任务必须由卡上对应的执行者回交。")
        text = report_task(
            endpoint,
            args.task_id,
            args.operation_id,
            args.summary,
            args.changed_file,
            args.check,
            args.evidence,
            args.risk,
            args.note,
            args.status,
            args.report_file,
            args.yes,
            args.approval,
            (args.workspace or cwd) if args.approval else args.workspace,
            task=task,
        )
        if warnings:
            text += "\n注意：" + "；".join(warnings)
        return text, EXIT_OK

    raise ClientError("unknown_command", f"未知命令：{args.command}")


def _exit_code(exc: ClientError) -> int:
    if exc.code == "needs_authorization":
        return EXIT_DENIED
    if exc.code in (
        "version_conflict", "already_claimed", "not_assignable", "invalid_state",
        "ambiguous_project", "no_match", "repo_outside", "cross_project",
        "multi_instance", "unknown_project", "handoff_conflict",
        "operation_in_progress", "already_finished",
        "scope_required", "scope_conflict",
    ):
        return EXIT_CONFLICT
    if exc.code in ("unreachable", "timeout", "redirect_blocked", "remote_endpoint"):
        return EXIT_NETWORK
    if exc.code in ("version_too_old", "incompatible"):
        return EXIT_VERSION
    if exc.code == "timeout_unconfirmed":
        return EXIT_NETWORK
    return EXIT_ERROR


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result, code = run(args)
    except ClientError as exc:
        stream = sys.stdout if exc.code == "needs_authorization" else sys.stderr
        print(f"[projecthub] {exc.message}", file=stream)
        if exc.hint:
            print(f"[projecthub] 提示：{exc.hint}", file=stream)
        return _exit_code(exc)
    _print(result, getattr(args, "json", False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
