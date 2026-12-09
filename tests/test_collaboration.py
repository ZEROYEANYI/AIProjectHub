"""HUB-0006 协作层验收：范围、领取快照、讨论、测试复用。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from server import make_server  # noqa: E402


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


class Fixture:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="ph-collab-")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "src"), exist_ok=True)
        os.makedirs(os.path.join(self.repo, "tests"), exist_ok=True)
        _write(os.path.join(self.repo, "README.md"), "# alpha\n")
        _write(os.path.join(self.repo, "src", "app.py"), "VALUE = 1\n")
        _write(os.path.join(self.repo, "tests", "test_app.py"), "def test_ok(): pass\n")
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "ProjectHub Test")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")
        _write(os.path.join(self.tmp, "web", "index.html"), "<!doctype html><title>t</title>")
        config = {
            "server": {"host": "127.0.0.1", "port": 0, "allow_remote": False},
            "database": "data/test.db",
            "log_dir": "logs",
            "task_policy": {"allow_unregistered_projects": False,
                            "allow_ai_delete": False, "require_scopes": False},
            "projects": [{
                "id": "alpha", "name": "Alpha", "code_prefix": "AL",
                "root": self.repo, "description": "test",
                "repos": [{"id": "main", "name": "Main", "path": self.repo}],
                "docs": [], "handoff_dir": None, "handoff_template_dir": None,
                "handoff_files": [],
            }],
        }
        _write(os.path.join(self.tmp, "config", "projects.json"),
               json.dumps(config, ensure_ascii=False, indent=2))
        self.httpd = make_server("127.0.0.1", 0, self.tmp,
                                 os.path.join(self.tmp, "config", "projects.json"))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def request(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url(path), data=data, method=method)
        if body is not None:
            req.add_header("Content-Type", "application/json")
            req.add_header("X-ProjectHub", "1")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def task(self, title: str, scope_policy: str = "required") -> dict:
        status, data = self.request("POST", "/api/tasks", {
            "project_id": "alpha", "title": title, "description": "d",
            "scope_policy": scope_policy,
        })
        assert status == 201, data
        return data["task"]

    def register(self, task_id: str, path: str = "src", kind: str = "dir"):
        return self.request("POST", f"/api/tasks/{task_id}/scopes/register", {
            "scopes": [{"repo_id": "main", "path": path, "kind": kind}],
        })

    def claim(self, task_id: str, revision: int, op: str):
        return self.request("POST", f"/api/tasks/{task_id}/claim", {
            "expected_revision": revision, "operation_id": op, "agent": "DSH",
        })

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)



class StandaloneTaskCliTests(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.addCleanup(self.fx.close)
        workspace = tempfile.TemporaryDirectory(prefix="ph-unregistered-")
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        status, _ = self.fx.request("PATCH", "/api/settings", {
            "task_policy": {"allow_unregistered_projects": True},
        })
        self.assertEqual(status, 200)

    def standalone(self, **fields):
        status, result = self.fx.request("POST", "/api/tasks", {
            "title": "Standalone", "assigned_agent": "MiniMax", **fields,
        })
        self.assertEqual(status, 201, result)
        self.assertEqual(result["task"]["project_id"], "")
        return result["task"]["task_id"]

    def cli(self, command, task_id, *args, cwd=None, error=None):
        script = Path(ROOT) / "dsh-skill/projecthub/scripts/projecthub_client.py"
        result = subprocess.run([
            sys.executable, str(script), "--endpoint", self.fx.url("").rstrip("/"),
            "--json", command, task_id,
            "--cwd", str(cwd or self.workspace), *args,
        ], cwd=self.workspace, capture_output=True, encoding="utf-8", timeout=20,
           env={**os.environ, "PYTHONUTF8": "1"})
        if error:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            output = result.stdout + result.stderr
            self.assertIn(error, output)
            return output
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def read_task(self, task_id):
        return self.fx.request("GET", f"/api/tasks/{task_id}")[1]["task"]

    def test_standalone_minimax_cycle_preserves_task_and_file_boundaries(self):
        task_id = self.standalone()
        preview = self.cli("preview", task_id)
        self.assertEqual(preview["task"]["revision"], 0)
        self.assertIn("无项目", preview["preview"])
        self.assertEqual(self.read_task(task_id)["status"], "待执行")
        self.cli("claim", task_id, "--operation-id", "claim-wrong", "--yes",
                 error="不能认领")
        self.assertEqual(self.read_task(task_id)["revision"], 0)
        claim = ("--agent", "MiniMax", "--operation-id", "claim-standalone", "--yes")
        self.cli("claim", task_id, *claim)
        self.cli("claim", task_id, *claim)
        self.assertEqual(self.read_task(task_id)["revision"], 1)

        evidence = self.workspace / "evidence.txt"
        evidence.write_text("evidence", encoding="utf-8")
        report = ("--operation-id", "report-standalone", "--summary", "Verified", "--yes")
        self.cli("report", task_id, *report, error="必须由卡上对应的执行者回交")
        self.cli("report", task_id, *report, "--agent", "MiniMax",
                 "--evidence", str(evidence), error="不在允许读取的目录内")
        self.assertEqual(self.read_task(task_id)["status"], "进行中")
        # Correcting the evidence changes the input, so use a new operation ID.
        allowed = Path(self.fx.tmp) / "data" / "reports" / task_id / "evidence.txt"
        allowed.parent.mkdir(parents=True, exist_ok=True)
        allowed.write_text("evidence copy", encoding="utf-8")
        report = ("--operation-id", "report-with-evidence", "--summary", "Verified",
                  "--agent", "MiniMax", "--evidence", str(allowed), "--yes")
        self.cli("report", task_id, *report)
        self.cli("report", task_id, *report)
        task = self.read_task(task_id)
        self.assertEqual((task["status"], task["project_id"], task["assigned_agent"], task["revision"]),
                         ("待审查", "", "MiniMax", 2))
        self.assertTrue(Path(task["report_path"]).is_file())

    def test_standalone_approval_and_scope_requirement_are_preserved(self):
        scoped_id = self.standalone(scope_policy="required")
        self.cli("claim", scoped_id, "--agent", "MiniMax", "--operation-id", "need-scope",
                 "--yes", error="要求先声明修改范围")
        self.assertEqual(self.read_task(scoped_id)["revision"], 0)
        task_id = self.standalone()
        approval = self.cli("approve", task_id, "--summary", "Approved", "--yes")
        approval_id = re.search(r"apr-[a-f0-9]+", json.dumps(approval)).group()
        self.cli("claim", task_id, "--agent", "MiniMax", "--operation-id", "approved-claim",
                 "--approval", approval_id, "--yes")
        self.cli("report", task_id, "--agent", "MiniMax", "--operation-id", "approved-report",
                 "--approval", "apr-invalid", "--summary", "Verified", "--yes", error="授权记录不存在或已失效")
        self.cli("report", task_id, "--agent", "MiniMax", "--operation-id", "approved-report",
                 "--approval", approval_id, "--summary", "Verified", "--yes")
        self.assertEqual(self.read_task(task_id)["status"], "待审查")

    def test_registered_and_unknown_nonempty_project_do_not_take_standalone_path(self):
        registered = self.fx.task("Registered", scope_policy="legacy")["task_id"]
        for command in ("preview", "claim", "report"):
            args = ("--operation-id", "blocked", "--summary", "Blocked") if command == "report" else ()
            self.cli(command, registered, *args, error="不属于任何已登记项目")
        self.assertEqual(self.cli("preview", registered, cwd=self.fx.repo)["project"], "alpha")
        self.assertEqual(self.read_task(registered)["revision"], 0)
        self.cli("preview", self.standalone(), "--project", "alpha", error="不应传入 --project")
        status, result = self.fx.request("POST", "/api/tasks", {
            "title": "Unknown", "project_id": "unknown-not-registered",
        })
        self.assertEqual(status, 201, result)
        self.assertEqual(result["task"]["project_id"], "unknown-not-registered")
        self.cli("preview", result["task"]["task_id"], cwd=self.fx.repo, error="跨项目操作已停止")


class CollaborationTests(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.close()

    def test_scope_overlap_conflict_and_release(self):
        a = self.fx.task("范围 A")
        b = self.fx.task("范围 B")
        status, data = self.fx.register(a["task_id"], "src", "dir")
        self.assertEqual(status, 201, data)
        status, data = self.fx.register(b["task_id"], "src/app.py", "file")
        self.assertEqual(status, 409, data)
        self.assertEqual(data["error"]["code"], "scope_conflict")
        status, _ = self.fx.request("POST", f"/api/tasks/{a['task_id']}/scopes/release", {"reason": "换任务"})
        self.assertEqual(status, 200)
        status, data = self.fx.register(b["task_id"], "src/app.py", "file")
        self.assertEqual(status, 201, data)

    def test_required_task_claim_needs_scope(self):
        task = self.fx.task("必须范围")
        status, data = self.fx.claim(task["task_id"], task["revision"], "op-no-scope")
        self.assertEqual(status, 409, data)
        self.assertEqual(data["error"]["code"], "scope_required")

    def test_concurrent_register_only_one_wins(self):
        a = self.fx.task("并发 A")
        b = self.fx.task("并发 B")
        results = []

        def go(task):
            results.append(self.fx.register(task["task_id"], "src", "dir")[0])

        threads = [threading.Thread(target=go, args=(a,)), threading.Thread(target=go, args=(b,))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), [201, 409])

    def test_concurrent_claim_only_one_wins(self):
        task = self.fx.task("领取竞争", scope_policy="legacy")
        results = []

        def go(op):
            results.append(self.fx.claim(task["task_id"], task["revision"], op)[0])

        threads = [threading.Thread(target=go, args=(f"op-{i}",)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), [200, 409])

    def test_out_of_scope_blocks_then_allows_and_releases(self):
        task = self.fx.task("越界检查")
        self.fx.register(task["task_id"], "src", "dir")
        status, claimed = self.fx.claim(task["task_id"], task["revision"], "op-scope")
        self.assertEqual(status, 200, claimed)
        rev = claimed["task"]["revision"]
        _write(os.path.join(self.fx.repo, "src", "app.py"), "VALUE = 2\n")
        _write(os.path.join(self.fx.repo, "README.md"), "# changed out of scope\n")
        report = os.path.join(self.fx.tmp, "data", "reports", "AL-0001", "report.md")
        _write(report, "# report\n")
        status, data = self.fx.request("POST", f"/api/tasks/{task['task_id']}/report", {
            "operation_id": "op-report", "expected_revision": rev,
            "summary": "完成", "report_path": report,
        })
        self.assertEqual(status, 409, data)
        self.assertEqual(data["error"]["code"], "scope_violation")
        self.assertTrue(any(v["path"] == "readme.md" for v in data["error"]["details"]["violations"]))
        status, data = self.fx.request("POST", f"/api/tasks/{task['task_id']}/report", {
            "operation_id": "op-report", "expected_revision": rev,
            "summary": "完成", "report_path": report, "allow_out_of_scope": True,
        })
        self.assertEqual(status, 200, data)
        self.assertIn("越界放行", data["task"]["notes"])
        status, data = self.fx.request("GET", f"/api/tasks/{task['task_id']}/scopes")
        self.assertEqual(data["scopes"], [])

    def test_comments_are_limited_and_project_bound(self):
        a = self.fx.task("讨论 A")
        b = self.fx.task("讨论 B")
        status, data = self.fx.request("POST", f"/api/tasks/{a['task_id']}/comments", {
            "body": "这里为什么这样改？", "kind": "question", "author": "DSH",
        })
        self.assertEqual(status, 201, data)
        self.assertEqual(data["comment"]["task_id"], a["task_id"])
        status, data = self.fx.request("GET", f"/api/tasks/{a['task_id']}/comments")
        self.assertEqual(len(data["comments"]), 1)
        status, data = self.fx.request("POST", f"/api/tasks/{a['task_id']}/comments", {
            "body": "关联别的任务", "kind": "handoff", "related_task_id": b["task_id"],
        })
        self.assertEqual(status, 201, data)
        status, data = self.fx.request("POST", f"/api/tasks/{a['task_id']}/comments", {
            "body": "非法类型", "kind": "chat",
        })
        self.assertEqual(status, 400, data)

    def test_verification_reuse_and_staleness(self):
        task = self.fx.task("验证复用", scope_policy="legacy")
        status, data = self.fx.request("POST", "/api/projects/alpha/test-commands", {
            "name": "单元测试", "command": "python -m unittest", "owner": "DSH",
        })
        self.assertEqual(status, 201, data)
        cmd = data["command"]
        evidence = os.path.join(self.fx.tmp, "data", "reports", "AL-0001", "evidence.txt")
        _write(evidence, "ok\n")
        status, data = self.fx.request("POST", f"/api/tasks/{task['task_id']}/verifications", {
            "command_id": cmd["command_id"], "result": "passed",
            "evidence_path": evidence, "executed_by": "DSH",
        })
        self.assertEqual(status, 201, data)
        status, data = self.fx.request("GET", f"/api/tasks/{task['task_id']}/verifications")
        self.assertEqual(status, 200, data)
        self.assertTrue(data["commands"][0]["reusable"])
        _write(os.path.join(self.fx.repo, "src", "app.py"), "VALUE = 3\n")
        status, data = self.fx.request("GET", f"/api/tasks/{task['task_id']}/verifications")
        self.assertFalse(data["commands"][0]["reusable"])
        self.assertEqual(data["commands"][0]["status"], "需重跑")

    def test_large_tracked_file_change_invalidates_reuse(self):
        task = self.fx.task("大文件快照", scope_policy="legacy")
        big = os.path.join(self.fx.repo, "src", "big.bin")
        os.makedirs(os.path.dirname(big), exist_ok=True)
        with open(big, "wb") as handle:
            handle.write(b"A" * (2100 * 1000))
        status, data = self.fx.request("POST", "/api/projects/alpha/test-commands", {
            "name": "大文件", "command": "python -m unittest", "owner": "DSH",
        })
        self.assertEqual(status, 201, data)
        cmd = data["command"]
        status, data = self.fx.request("POST", f"/api/tasks/{task['task_id']}/verifications", {
            "command_id": cmd["command_id"], "result": "passed", "executed_by": "DSH",
        })
        self.assertEqual(status, 201, data)
        status, data = self.fx.request("GET", f"/api/tasks/{task['task_id']}/verifications")
        self.assertTrue(data["commands"][0]["reusable"], data)
        with open(big, "r+b") as handle:
            handle.seek(1050 * 1000)
            handle.write(b"B")
        status, data = self.fx.request("GET", f"/api/tasks/{task['task_id']}/verifications")
        self.assertFalse(data["commands"][0]["reusable"], data)
        self.assertEqual(data["commands"][0]["status"], "需重跑")
        self.assertEqual(data["commands"][0]["reason"], "输入快照已变化")

    def test_user_can_edit_own_comment_but_not_agent_comment(self):
        task = self.fx.task("交流编辑", scope_policy="legacy")
        status, data = self.fx.request("POST", f"/api/tasks/{task['task_id']}/comments", {
            "body": "用户原话", "author": "用户", "kind": "question",
        })
        self.assertEqual(status, 201, data)
        cid = data["comment"]["comment_id"]
        status, data = self.fx.request("PATCH", f"/api/tasks/{task['task_id']}/comments/{cid}", {
            "body": "用户更正", "author": "用户",
            "expected_updated_at": data["comment"]["updated_at"],
        })
        self.assertEqual(status, 200, data)
        self.assertEqual(data["comment"]["body"], "用户更正")
        status, data = self.fx.request("POST", f"/api/tasks/{task['task_id']}/comments", {
            "body": "Agent 原文", "author": "DSH", "kind": "handoff",
        })
        self.assertEqual(status, 201, data)
        agent_id = data["comment"]["comment_id"]
        status, data = self.fx.request("PATCH", f"/api/tasks/{task['task_id']}/comments/{agent_id}", {
            "body": "用户改写", "author": "用户",
        })
        self.assertEqual(status, 409, data)
        self.assertEqual(data["error"]["code"], "comment_forbidden")
        other = self.fx.task("交流 B")
        status, data = self.fx.request("PATCH", f"/api/tasks/{other['task_id']}/comments/{cid}", {
            "body": "串任务改写", "author": "用户",
        })
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"]["code"], "not_found")

    def test_same_second_comment_edits_conflict_without_data_loss(self):
        task = self.fx.task("同秒并发编辑", scope_policy="legacy")
        status, data = self.fx.request("POST", f"/api/tasks/{task['task_id']}/comments", {
            "body": "原始", "author": "用户", "kind": "question",
        })
        self.assertEqual(status, 201, data)
        comment = data["comment"]
        self.assertEqual(int(comment["version"]), 1)
        first = self.fx.request("PATCH", f"/api/tasks/{task['task_id']}/comments/{comment['comment_id']}", {
            "body": "先保存", "author": "用户", "expected_version": 1,
        })
        self.assertEqual(first[0], 200, first[1])
        second = self.fx.request("PATCH", f"/api/tasks/{task['task_id']}/comments/{comment['comment_id']}", {
            "body": "后保存", "author": "用户", "expected_version": 1,
        })
        self.assertEqual(second[0], 409, second[1])
        self.assertEqual(second[1]["error"]["code"], "comment_conflict")
        status, data = self.fx.request("GET", f"/api/tasks/{task['task_id']}/comments")
        self.assertEqual(data["comments"][0]["body"], "先保存")

    def test_scope_path_traversal_rejected(self):
        task = self.fx.task("越界路径")
        status, data = self.fx.request("POST", f"/api/tasks/{task['task_id']}/scopes/check", {
            "scopes": [{"repo_id": "main", "path": "../outside", "kind": "file"}],
        })
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"]["code"], "invalid_scope_path")


if __name__ == "__main__":
    unittest.main()
