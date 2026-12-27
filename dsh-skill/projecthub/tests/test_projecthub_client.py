"""ProjectHub DSH 客户端单元测试（标准库 unittest）。

用本地假 Hub 覆盖：端点发现、版本/身份校验、重定向拒绝、项目匹配冲突、
预览只读、领取授权与幂等、回交写文件与幂等。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import projecthub_client as pc  # noqa: E402


def _git(repo: str, *args: str) -> None:
    subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


class FakeHub:
    def __init__(self, tmp: str):
        self.tmp = tmp
        self.reports_dir = os.path.join(tmp, "reports")
        os.makedirs(self.reports_dir, exist_ok=True)
        self.instance_id = "fake-instance"
        self.version = "1.4.0"
        self.app = "ProjectHub"
        self.redirect_health = False
        self.force_conflict = False
        self.projects: list[dict] = []
        self.tasks: dict[str, dict] = {}
        self.operations: dict[str, str] = {}
        self.claims = 0
        self.reports = 0
        self.claim_bodies: list[dict] = []
        self.report_bodies: list[dict] = []
        self.drop_claim_response = False
        self.drop_report_response = False
        self.abort_claim_before_write = False
        self.abort_report_before_write = False
        self.last_report_body: dict = {}

    @property
    def health(self) -> dict:
        return {
            "ok": True,
            "app": self.app,
            "version": self.version,
            "instance_id": self.instance_id,
            "pid": os.getpid() + 1,
            "database": {"counts": {"tasks": len(self.tasks)}},
            "config": os.path.join(self.tmp, "config.json"),
            "reports_dir": self.reports_dir,
            "projects": [],
        }


def _handler(hub: FakeHub):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # noqa: D401
            pass

        def _json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _error(self, code: int, error_code: str, message: str) -> None:
            self._json(code, {"ok": False, "error": {"code": error_code, "message": message}})

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/health":
                if hub.redirect_health:
                    self.send_response(302)
                    self.send_header("Location", "http://example.com/")
                    self.end_headers()
                    return None
                return self._json(200, hub.health)
            if path == "/api/projects":
                return self._json(200, {"ok": True, "projects": hub.projects})
            if path == "/api/tasks":
                return self._json(200, {"ok": True, "tasks": list(hub.tasks.values())})
            match = re.match(r"^/api/tasks/([^/]+)$", path)
            if match:
                task = hub.tasks.get(match.group(1))
                if task is None:
                    return self._error(404, "not_found", "任务不存在")
                return self._json(200, {"ok": True, "task": task})
            return self._error(404, "not_found", "未知接口")

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            match = re.match(r"^/api/tasks/([^/]+)/(claim|report)$", path)
            if not match:
                return self._error(404, "not_found", "未知接口")
            task_id, action = match.group(1), match.group(2)
            task = hub.tasks.get(task_id)
            if task is None:
                return self._error(404, "not_found", "任务不存在")
            if action == "claim":
                if hub.abort_claim_before_write:
                    hub.abort_claim_before_write = False
                    return None
                if (
                    task["status"] == "进行中"
                    and task["assigned_agent"] == body.get("agent")
                    and task.get("claim_operation_id") == body.get("operation_id")
                ):
                    return self._json(200, {"ok": True, "task": task, "duplicate": True})
                if task["status"] == "需返工" and task.get("claim_operation_id") == body.get("operation_id"):
                    return self._error(409, "operation_reused", "本轮返工必须使用新的 operation_id")
                if task["status"] == "进行中" and task["assigned_agent"] == body.get("agent"):
                    return self._error(409, "already_claimed", f"任务已由 {task['assigned_agent']} 领取")
                if task["status"] == "进行中":
                    return self._error(409, "already_claimed", f"任务已被 {task['assigned_agent']} 领取")
                if body.get("expected_revision") != task["revision"] or hub.force_conflict:
                    return self._error(409, "version_conflict", "任务已被其他客户端更新")
                if task["status"] not in {"待规划", "待执行", "需返工", "阻塞"}:
                    return self._error(409, "invalid_state", "当前状态不能领取")
                if body.get("agent") in {"未指派", "人工"} or task["assigned_agent"] not in {body.get("agent"), "未指派"}:
                    return self._error(
                        409, "not_assignable",
                        f"任务执行者是「{task['assigned_agent']}」，{body.get('agent')} 不能认领",
                    )
                task.update(
                    status="进行中",
                    assigned_agent=body.get("agent"),
                    claim_operation_id=body.get("operation_id"),
                    revision=task["revision"] + 1,
                )
                hub.claims += 1
                hub.claim_bodies.append(dict(body))
                if hub.drop_claim_response:
                    hub.drop_claim_response = False
                    return None
                return self._json(200, {"ok": True, "task": task, "duplicate": False})
            operation_id = body.get("operation_id")
            if hub.abort_report_before_write:
                hub.abort_report_before_write = False
                return None
            if task.get("report_operation_id") == operation_id:
                if task.get("report_summary") != body.get("summary") or task.get("report_path") != body.get("report_path"):
                    return self._error(409, "report_operation_conflict", "同一 operation_id 的回交内容不同")
                return self._json(200, {"ok": True, "task": task, "duplicate": True})
            if body.get("expected_revision") != task["revision"] or hub.force_conflict:
                return self._error(409, "version_conflict", "任务已被其他客户端更新")
            if task.get("status") in {"已完成", "已取消"}:
                return self._error(409, "invalid_state", "当前状态不能回交")
            if not os.path.exists(body.get("report_path") or ""):
                return self._error(400, "invalid_report", "报告文件不存在")
            project = next((item for item in hub.projects if item.get("id") == task.get("project_id")), {})
            tier = task.get("delivery_mode") or task.get("review_tier") or project.get("review_tier") or "lightweight"
            checks = body.get("checks") or []
            if tier == "standard" and not any(pc.check_has_result(item) for item in checks):
                return self._error(400, "review_requires_results", "标准审查要求提交实际执行结果")
            hub.operations[operation_id] = task_id
            hub.last_report_body = dict(body)
            hub.report_bodies.append(dict(body))
            task.update(
                status=body.get("status", "待审查"),
                revision=task["revision"] + 1,
                report_path=body["report_path"],
                report_operation_id=operation_id,
                report_summary=body.get("summary", ""),
                notes=(task.get("notes") or "") + "\n" + body.get("summary", ""),
            )
            hub.reports += 1
            if hub.drop_report_response:
                hub.drop_report_response = False
                return None
            return self._json(200, {"ok": True, "task": task, "duplicate": False})

    return Handler


class ClientTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="projecthub-client-")
        self.hub = FakeHub(self.tmp)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self.hub))
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self._saved_env = {key: os.environ.get(key) for key in ("PROJECTHUB_ENDPOINT", "PROJECTHUB_PORT", "LOCALAPPDATA")}
        os.environ.pop("PROJECTHUB_PORT", None)
        os.environ["LOCALAPPDATA"] = os.path.join(self.tmp, "localappdata")
        os.environ["PROJECTHUB_ENDPOINT"] = self.base

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pc.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def add_task(self, task_id: str = "AL-0001", project: str = "alpha", **fields) -> dict:
        task = {
            "task_id": task_id,
            "project_id": project,
            "title": "实现条件写入",
            "description": "目标：加版本前置\n\n验收：\n- 并发不覆盖\n- 冲突返回 409",
            "priority": "高",
            "status": "待执行",
            "assigned_agent": "未指派",
            "revision": 0,
            "notes": "",
            "report_path": None,
            "updated_at": "2026-01-01 00:00:00",
        }
        task.update(fields)
        self.hub.tasks[task_id] = task
        return task

    def make_repo(self, name: str = "alpha", parent: str | None = None) -> str:
        root = os.path.join(parent or self.tmp, name)
        os.makedirs(root, exist_ok=True)
        _git(root, "init", "-b", "main")
        return root

    def project(self, project_id: str = "alpha", root: str | None = None) -> dict:
        return {"id": project_id, "root": root or os.path.join(self.tmp, "alpha"), "repos": []}


class DiscoveryTests(ClientTestBase):
    def test_explicit_endpoint_ok(self) -> None:
        endpoint = pc.discover(self.base)
        self.assertEqual(endpoint.source, "explicit")
        self.assertEqual(endpoint.version, "1.4.0")
        self.assertEqual(endpoint.reports_dir, self.hub.reports_dir)

    def test_rejects_non_loopback(self) -> None:
        with self.assertRaises(pc.ClientError) as ctx:
            pc.normalize_endpoint("http://10.1.2.3:8765")
        self.assertEqual(ctx.exception.code, "remote_endpoint")
        with self.assertRaises(pc.ClientError) as ctx:
            pc.normalize_endpoint("https://127.0.0.1:8765")
        self.assertEqual(ctx.exception.code, "bad_endpoint")

    def test_rejects_redirect(self) -> None:
        self.hub.redirect_health = True
        with self.assertRaises(pc.ClientError) as ctx:
            pc.check_health(self.base)
        self.assertEqual(ctx.exception.code, "redirect_blocked")

    def test_rejects_other_service(self) -> None:
        self.hub.app = "OtherApp"
        with self.assertRaises(pc.ClientError) as ctx:
            pc.check_health(self.base)
        self.assertEqual(ctx.exception.code, "not_projecthub")

    def test_rejects_old_version(self) -> None:
        self.hub.version = "1.3.0"
        with self.assertRaises(pc.ClientError) as ctx:
            pc.check_health(self.base)
        self.assertEqual(ctx.exception.code, "version_too_old")

    def test_uses_endpoint_record_and_warns_on_pid_mismatch(self) -> None:
        os.environ.pop("PROJECTHUB_ENDPOINT", None)
        record_path = pc.endpoint_record_path()
        os.makedirs(os.path.dirname(record_path), exist_ok=True)
        with open(record_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "schema": 1,
                    "app": "ProjectHub",
                    "version": "1.4.0",
                    "instance_id": "fake-instance",
                    "pid": 999999,
                    "url": self.base,
                },
                handle,
            )
        endpoint = pc.discover()
        self.assertEqual(endpoint.source, "record")
        self.assertTrue(endpoint.warnings)
        self.assertIn("pid", endpoint.warnings[0])

    def test_stale_record_reports_without_scanning(self) -> None:
        os.environ.pop("PROJECTHUB_ENDPOINT", None)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]
        record_path = pc.endpoint_record_path()
        os.makedirs(os.path.dirname(record_path), exist_ok=True)
        with open(record_path, "w", encoding="utf-8") as handle:
            json.dump({"schema": 1, "url": f"http://127.0.0.1:{free_port}"}, handle)
        with self.assertRaises(pc.ClientError) as ctx:
            pc.discover()
        self.assertEqual(ctx.exception.code, "unreachable")
        self.assertIn("过期", ctx.exception.hint)

    def test_multiple_instances_are_reported(self) -> None:
        os.environ.pop("PROJECTHUB_ENDPOINT", None)
        other_hub = FakeHub(os.path.join(self.tmp, "other"))
        other_hub.instance_id = "fake-instance-2"
        other_httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler(other_hub))
        other_port = other_httpd.server_address[1]
        thread = threading.Thread(target=other_httpd.serve_forever, daemon=True)
        thread.start()
        try:
            registry = pc.endpoint_registry_dir()
            os.makedirs(registry, exist_ok=True)
            for instance_id, url in (("fake-instance", self.base), ("fake-instance-2", f"http://127.0.0.1:{other_port}")):
                with open(os.path.join(registry, instance_id + ".json"), "w", encoding="utf-8") as handle:
                    json.dump({"schema": 1, "instance_id": instance_id, "url": url}, handle)
            with self.assertRaises(pc.ClientError) as ctx:
                pc.discover()
            self.assertEqual(ctx.exception.code, "multi_instance")
            self.assertIn(f"127.0.0.1:{other_port}", ctx.exception.message)
        finally:
            other_httpd.shutdown()
            other_httpd.server_close()

    def test_environment_port_fallback(self) -> None:
        os.environ.pop("PROJECTHUB_ENDPOINT", None)
        os.environ["PROJECTHUB_PORT"] = str(self.port)
        endpoint = pc.discover()
        self.assertEqual(endpoint.source, "env")


class ProjectMatchTests(ClientTestBase):
    def test_matches_project_root_and_repo(self) -> None:
        repo = self.make_repo("alpha")
        project = self.project("alpha", self.tmp)
        project["repos"] = [{"id": "main", "path": repo}]
        found, root, _ = pc.resolve_project(repo, [project])
        self.assertEqual(found["id"], "alpha")
        self.assertEqual(pc.normalize_path(root), pc.normalize_path(repo))

    def test_no_match_stops(self) -> None:
        other = os.path.join(self.tmp, "elsewhere")
        os.makedirs(other, exist_ok=True)
        with self.assertRaises(pc.ClientError) as ctx:
            pc.resolve_project(other, [self.project()])
        self.assertEqual(ctx.exception.code, "no_match")

    def test_nested_projects_are_ambiguous(self) -> None:
        outer = os.path.join(self.tmp, "outer")
        inner = os.path.join(outer, "inner")
        os.makedirs(inner)
        projects = [self.project("outer", outer), self.project("inner", inner)]
        with self.assertRaises(pc.ClientError) as ctx:
            pc.resolve_project(inner, projects)
        self.assertEqual(ctx.exception.code, "ambiguous_project")
        found, _, _ = pc.resolve_project(inner, projects, explicit_id="inner")
        self.assertEqual(found["id"], "inner")

    def test_repo_outside_registered_range_stops(self) -> None:
        root = os.path.join(self.tmp, "project")
        os.makedirs(root)
        work = os.path.join(root, "sub")
        os.makedirs(work)
        _git(self.tmp, "init", "-b", "main")
        with self.assertRaises(pc.ClientError) as ctx:
            pc.resolve_project(work, [self.project("alpha", root)], top=self.tmp)
        self.assertEqual(ctx.exception.code, "repo_outside")


class TaskFlowTests(ClientTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.make_repo("alpha")
        self.hub.projects.clear()
        self.hub.projects.append({"id": "alpha", "root": self.tmp, "repos": [{"id": "main", "path": self.repo}]})
        self.task = self.add_task()

    def test_preview_is_read_only_and_shows_acceptance(self) -> None:
        code, out, _ = self.run_cli("preview", "AL-0001", "--cwd", self.repo)
        self.assertEqual(code, 0, out)
        self.assertIn("验收", out)
        self.assertIn("并发不覆盖", out)
        self.assertEqual(self.hub.tasks["AL-0001"]["status"], "待执行")
        self.assertEqual(self.hub.claims, 0)

    def test_claim_requires_yes(self) -> None:
        code, out, _ = self.run_cli(
            "claim", "AL-0001", "--cwd", self.repo, "--operation-id", "claim-preview"
        )
        self.assertEqual(code, 2)
        self.assertIn("尚未领取", out)
        self.assertEqual(self.hub.claims, 0)

    def test_claim_without_operation_id_is_refused(self) -> None:
        code, _, err = self.run_cli("claim", "AL-0001", "--cwd", self.repo, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("operation-id", err)
        self.assertEqual(self.hub.claims, 0)

    def test_claim_is_idempotent_on_retry(self) -> None:
        code, out, _ = self.run_cli(
            "claim", "AL-0001", "--cwd", self.repo, "--yes", "--operation-id", "claim-test"
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(self.hub.tasks["AL-0001"]["revision"], 1)
        self.assertEqual(self.hub.claims, 1)
        code, out, _ = self.run_cli(
            "claim", "AL-0001", "--cwd", self.repo, "--yes", "--operation-id", "claim-test"
        )
        self.assertEqual(code, 0, out)
        self.assertIn("幂等", out)
        self.assertEqual(self.hub.claims, 1)

    def test_second_client_with_new_operation_is_refused(self) -> None:
        code, _, _ = self.run_cli(
            "claim", "AL-0001", "--cwd", self.repo, "--yes", "--operation-id", "claim-a"
        )
        self.assertEqual(code, 0)
        code, _, err = self.run_cli(
            "claim", "AL-0001", "--cwd", self.repo, "--yes", "--operation-id", "claim-b"
        )
        self.assertEqual(code, 3)
        self.assertIn("已由 DSH 领取", err)
        self.assertEqual(self.hub.claims, 1)

    def test_claim_version_conflict_is_refused(self) -> None:
        self.hub.force_conflict = True
        code, _, err = self.run_cli(
            "claim", "AL-0001", "--cwd", self.repo, "--yes", "--operation-id", "claim-conflict"
        )
        self.assertEqual(code, 3)
        self.assertIn("已被其他客户端更新", err)
        self.assertEqual(self.hub.claims, 0)

    def test_registered_project_card_is_claimable_by_assignee(self) -> None:
        self.hub.tasks["AL-0001"].update(assigned_agent="Codex")
        code, _, err = self.run_cli(
            "claim", "AL-0001", "--cwd", self.repo, "--yes", "--operation-id", "claim-codex"
        )
        self.assertEqual(code, 3)
        self.assertIn("不能认领", err)
        self.assertEqual(self.hub.claims, 0)
        code, out, _ = self.run_cli(
            "claim", "AL-0001", "--cwd", self.repo, "--yes",
            "--operation-id", "claim-codex", "--agent", "Codex",
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(self.hub.tasks["AL-0001"]["assigned_agent"], "Codex")
        self.assertEqual(self.hub.claims, 1)

    def test_report_writes_and_is_idempotent(self) -> None:
        self.hub.tasks["AL-0001"].update(status="进行中", assigned_agent="DSH", revision=1)
        code, out, _ = self.run_cli(
            "report", "AL-0001", "--cwd", self.repo, "--yes",
            "--operation-id", "op-1", "--summary", "完成初版",
            "--check", "python -m unittest -> OK",
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(self.hub.last_report_body.get("checks"), ["python -m unittest -> OK"])
        path = pc.default_report_path(self.hub.reports_dir, "AL-0001", "op-1")
        self.assertTrue(os.path.exists(path))
        with open(path, encoding="utf-8") as handle:
            self.assertIn("完成初版", handle.read())
        self.assertEqual(self.hub.reports, 1)
        code, out, _ = self.run_cli(
            "report", "AL-0001", "--cwd", self.repo, "--yes",
            "--operation-id", "op-1", "--summary", "完成初版",
            "--check", "python -m unittest -> OK",
        )
        self.assertEqual(code, 0, out)
        self.assertIn("幂等", out)
        self.assertEqual(self.hub.reports, 1)

    def test_report_preview_does_not_create_file(self) -> None:
        self.hub.tasks["AL-0001"].update(status="进行中", assigned_agent="DSH", revision=1)
        code, out, _ = self.run_cli(
            "report", "AL-0001", "--cwd", self.repo,
            "--operation-id", "op-preview", "--summary", "未授权",
        )
        self.assertEqual(code, 2)
        self.assertIn("预览阶段不创建", out)
        path = pc.default_report_path(self.hub.reports_dir, "AL-0001", "op-preview")
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(os.path.dirname(path)))

    def test_report_same_operation_different_content_is_refused(self) -> None:
        self.hub.tasks["AL-0001"].update(status="进行中", assigned_agent="DSH", revision=1)
        code, out, _ = self.run_cli(
            "report", "AL-0001", "--cwd", self.repo, "--yes",
            "--operation-id", "op-dup", "--summary", "第一版",
        )
        self.assertEqual(code, 0, out)
        path = pc.default_report_path(self.hub.reports_dir, "AL-0001", "op-dup")
        before = hashlib.sha256()
        with open(path, "rb") as handle:
            before.update(handle.read())
        before_digest = before.hexdigest()
        code, _, err = self.run_cli(
            "report", "AL-0001", "--cwd", self.repo, "--yes",
            "--operation-id", "op-dup", "--summary", "第二版",
        )
        self.assertEqual(code, 1)
        self.assertIn("内容不同", err)
        after = hashlib.sha256()
        with open(path, "rb") as handle:
            after.update(handle.read())
        self.assertEqual(before_digest, after.hexdigest())
        self.assertEqual(self.hub.reports, 1)

    def test_report_paths_do_not_collide_after_sanitizing(self) -> None:
        first = pc.default_report_path(self.hub.reports_dir, "AL-0001", "a/b")
        second = pc.default_report_path(self.hub.reports_dir, "AL-0001", "a_b")
        self.assertNotEqual(first, second)

    def test_report_requires_authorization(self) -> None:
        self.hub.tasks["AL-0001"].update(status="进行中", assigned_agent="DSH", revision=1)
        report_file = os.path.join(self.tmp, "r.md")
        with open(report_file, "w", encoding="utf-8") as handle:
            handle.write("# report\n")
        code, out, _ = self.run_cli(
            "report", "AL-0001", "--cwd", self.repo,
            "--operation-id", "op-2", "--summary", "未授权", "--report-file", report_file,
        )
        self.assertEqual(code, 2)
        self.assertIn("尚未回交", out)
        self.assertEqual(self.hub.reports, 0)

    def test_cross_project_preview_stops(self) -> None:
        other = self.add_task("BE-0001", project="beta")
        self.assertIsNotNone(other)
        code, _, err = self.run_cli("preview", "BE-0001", "--cwd", self.repo)
        self.assertEqual(code, 3)
        self.assertIn("跨项目", err)

    def test_report_missing_evidence_is_refused(self) -> None:
        self.hub.tasks["AL-0001"].update(status="进行中", assigned_agent="DSH", revision=1)
        code, out, err = self.run_cli(
            "report", "AL-0001", "--cwd", self.repo, "--yes",
            "--operation-id", "op-3", "--summary", "带证据",
            "--evidence", os.path.join(self.tmp, "missing.png"),
        )
        self.assertEqual(code, 1)
        self.assertIn("证据路径不存在", out + err)
        self.assertEqual(self.hub.reports, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
