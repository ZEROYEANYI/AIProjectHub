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
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

DEFAULT_PORT = 8765
MIN_VERSION = (1, 4, 0)
TIMEOUT = 3.0
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
CLOSED_STATUSES = {"已完成", "已取消"}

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

    claim = sub.add_parser("claim", help="条件领取（需要 --yes）")
    claim.add_argument("task_id")
    claim.add_argument("--cwd", default=None)
    claim.add_argument("--project", dest="project_id")
    claim.add_argument("--agent", default="DSH", help="认领者；无项目任务可指定 Hub 中启用的执行者")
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
        if task.get("project_id") != "" and args.agent != "DSH":
            raise ClientError("not_assignable", "已登记项目任务仍使用原有的 DSH 认领流程。")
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
    ):
        return EXIT_CONFLICT
    if exc.code in ("unreachable", "timeout", "redirect_blocked", "remote_endpoint"):
        return EXIT_NETWORK
    if exc.code in ("version_too_old", "incompatible"):
        return EXIT_VERSION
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
