"""ProjectHub 第一阶段验收测试（标准库 unittest）。

运行：
    python -m unittest discover -s tests -v

测试使用临时目录里的假工作区：临时 Git 仓库、临时配置、临时数据库，
不会触碰真实项目、真实 AI-HANDOFF 或 data/projecthub.db。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from adapters.ai_handoff import HandoffAdapter, HandoffError  # noqa: E402
from database import Database  # noqa: E402
from git_reader import read_git  # noqa: E402
from project_manager import ConfigError, ProjectManager  # noqa: E402
from server import App, make_server  # noqa: E402
from task_manager import TaskError, TaskManager  # noqa: E402

REQUEST_TEMPLATE = "# {{ID}} — {{TITLE}}\n\n## 目标\n\n（待填写）\n"
RETURN_TEMPLATE = "# {{ID}} — 实现报告\n\nReport-State: PENDING\n\n（待填写）\n"
BRIEF_TEXT = "# Alpha · 合同后的第一次出发\n\n单文件简报，无 STATUS.md。\n"


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def read_text(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _digest_tree(path: str) -> str:
    h = hashlib.sha256()
    for base, dirs, files in os.walk(path):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(base, name)
            h.update(os.path.relpath(full, path).replace("\\", "/").encode("utf-8"))
            with open(full, "rb") as fh:
                h.update(fh.read())
    return h.hexdigest()


def init_repo(path: str, commit_message: str = "init") -> None:
    os.makedirs(path, exist_ok=True)
    _write(os.path.join(path, "README.md"), "# fixture\n")
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "ProjectHub Test")
    _git(path, "config", "commit.gpgsign", "false")
    _git(path, "add", ".")
    result = _git(path, "commit", "-m", commit_message)
    if result.returncode != 0:
        raise RuntimeError(f"git commit 失败：{result.stderr}")


class Fixture:
    """临时工作区：三个项目、两个 Git 仓库、一个交接目录。"""

    def __init__(self, base: str):
        self.base = base
        self.root = os.path.join(base, "hub")
        os.makedirs(os.path.join(self.root, "config"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "data"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "logs"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "web"), exist_ok=True)

        self.alpha = os.path.join(base, "projects", "alpha")
        self.repo = os.path.join(self.alpha, "game")
        self.design = os.path.join(self.alpha, "design")
        self.beta = os.path.join(base, "projects", "beta")
        self.gamma = os.path.join(base, "projects", "gamma_missing")
        self.handoff = os.path.join(base, "handoff")
        self.templates = os.path.join(self.handoff, "templates")

        init_repo(self.repo, "initial commit")
        os.makedirs(self.design)
        _write(os.path.join(self.design, "CHANGELOG.md"), "# changelog\n")
        os.makedirs(self.beta)
        _write(os.path.join(self.beta, "docs", "mech.md"), "# mech\n")

        os.makedirs(os.path.join(self.handoff, "requests"))
        os.makedirs(os.path.join(self.handoff, "archive"))
        _write(os.path.join(self.handoff, "README.md"), "# handoff fixture\n")
        _write(os.path.join(self.templates, "REQUEST_TEMPLATE.md"), REQUEST_TEMPLATE)
        _write(os.path.join(self.templates, "RETURN_TEMPLATE.md"), RETURN_TEMPLATE)

        draft = os.path.join(self.handoff, "requests", "20261120-145825263-7ebaaa6dc0ba")
        _write(os.path.join(draft, "STATUS.md"), "# draft\n\nState: DRAFT\n")
        _write(os.path.join(draft, "REQUEST.md"), "# 中文任务名称交接测试\n")
        _write(os.path.join(draft, "RETURN_TO_DSH.md"), "# return\n\nReport-State: PENDING\n")

        done = os.path.join(self.handoff, "requests", "20261121-053159649-cab686d5e23d")
        _write(os.path.join(done, "STATUS.md"), "# done\n\nState: READY_FOR_DSH\n")
        _write(os.path.join(done, "REQUEST.md"), "# 示例历史任务\n")
        _write(os.path.join(done, "RETURN_TO_DSH.md"), "# return\n\nReport-State: COMPLETE\n")
        _write(os.path.join(done, "SNAPSHOT.md"), "# snapshot\n\n- Branch: main\n- HEAD: abc123\n- Worktree at capture: clean\n")
        for i in range(5):
            _write(os.path.join(done, "evidence", f"shot_{i}.jpg"), "fake")

        self.brief = os.path.join(self.handoff, "20261129_FIRST_PLAYABLE_DSH.md")
        _write(self.brief, BRIEF_TEXT)

        _write(os.path.join(self.root, "web", "index.html"), "<!doctype html><title>ProjectHub Test</title>")
        _write(os.path.join(self.root, "web", "style.css"), "body{background:#0e1014}")

        self.config = {
            "server": {"host": "127.0.0.1", "port": 0, "allow_remote": False},
            "database": "data/projecthub.db",
            "log_dir": "logs",
            "projects": [
                {
                    "id": "alpha", "name": "Alpha", "code_prefix": "AL",
                    "description": "fixture alpha", "root": self.alpha,
                    "repos": [
                        {"id": "game", "name": "游戏主仓", "path": self.repo},
                        {"id": "design", "name": "设计文档仓", "path": self.design},
                    ],
                    "handoff_dir": self.handoff,
                    "handoff_template_dir": self.templates,
                    "handoff_files": [self.brief],
                    "docs": [self.design],
                },
                {
                    "id": "beta", "name": "Beta", "code_prefix": "BE",
                    "description": "fixture beta", "root": self.beta,
                    "repos": [], "handoff_dir": None, "handoff_template_dir": None,
                    "handoff_files": [], "docs": [os.path.join(self.beta, "docs")],
                },
                {
                    "id": "gamma", "name": "Gamma", "code_prefix": "GA",
                    "description": "fixture gamma", "root": self.gamma,
                    "repos": [], "handoff_dir": None, "handoff_template_dir": None,
                    "handoff_files": [], "docs": [],
                },
            ],
        }
        self.write_config(self.config)

    def write_config(self, data: dict) -> None:
        _write(os.path.join(self.root, "config", "projects.json"), json.dumps(data, ensure_ascii=False, indent=2))

    def app(self) -> App:
        app = App(self.root)
        app.init()
        return app


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="projecthub-test-")
        self.fx = Fixture(self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json; charset=utf-8")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                return resp.status, ctype, raw
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.headers.get("Content-Type", ""), exc.read()

    def json_call(self, path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
        status, _, raw = self.call(path, method, body, headers)
        return status, json.loads(raw.decode("utf-8"))


class ProjectReadTests(BaseCase):
    """A. 项目读取：配置、真实路径、多仓库、路径缺失。"""

    def test_reads_three_projects_and_multiple_repos(self) -> None:
        pm = ProjectManager(self.fx.root, os.path.join(self.fx.root, "config", "projects.json"))
        self.assertEqual([p["id"] for p in pm.projects], ["alpha", "beta", "gamma"])
        alpha = pm.public_project("alpha")
        self.assertEqual(alpha["root"], self.fx.alpha)
        self.assertTrue(alpha["configured"])
        self.assertTrue(alpha["root_exists"])
        self.assertEqual(len(alpha["repos"]), 2)

        game, design = alpha["repos"]
        self.assertTrue(game["exists"])
        self.assertTrue(game["git"]["available"])
        self.assertTrue(game["git"]["is_repo"])
        self.assertEqual(game["git"]["branch"], "main")
        self.assertFalse(game["git"]["dirty"])
        self.assertEqual(game["git"]["change_count"], 0)

        self.assertTrue(design["exists"])
        self.assertFalse(design["git"]["is_repo"])
        self.assertFalse(design["git"]["available"])
        self.assertTrue(design["git"]["error"])

    def test_missing_project_path_is_reported_not_crashing(self) -> None:
        pm = ProjectManager(self.fx.root, os.path.join(self.fx.root, "config", "projects.json"))
        mc = pm.public_project("gamma")
        self.assertFalse(mc["configured"])
        self.assertFalse(mc["root_exists"])
        self.assertTrue(any("不存在" in issue for issue in mc["issues"]))

    def test_git_read_does_not_rewrite_index(self) -> None:
        """只刷新跟踪文件 mtime 时，read_git 不应顺手刷新 .git/index。"""
        tracked = os.path.join(self.fx.repo, "README.md")
        index = os.path.join(self.fx.repo, ".git", "index")
        with open(index, "rb") as fh:
            before = hashlib.sha256(fh.read()).hexdigest()
        future = time.time() + 30
        os.utime(tracked, (future, future))
        git = read_git(self.fx.repo)
        with open(index, "rb") as fh:
            after = hashlib.sha256(fh.read()).hexdigest()
        self.assertTrue(git["available"])
        self.assertFalse(git["dirty"])
        self.assertEqual(git["change_count"], 0)
        self.assertEqual(before, after, "读取 Git 状态不应改写 .git/index")

    def test_dirty_git_is_detected(self) -> None:
        _write(os.path.join(self.fx.repo, "dirty.txt"), "x")
        app = self.fx.app()
        detail = app.pm.public_project("alpha", app.git_cache)
        game = detail["repos"][0]["git"]
        self.assertTrue(game["dirty"])
        self.assertGreaterEqual(game["change_count"], 1)

    def test_missing_git_repo_does_not_crash(self) -> None:
        config = json.loads(json.dumps(self.fx.config))
        config["projects"][0]["repos"][0]["path"] = os.path.join(self.tmp, "no-such-repo")
        self.fx.write_config(config)
        app = self.fx.app()
        detail = app.pm.public_project("alpha")
        repo = detail["repos"][0]
        self.assertFalse(repo["exists"])
        self.assertFalse(repo["git"]["is_repo"])
        self.assertTrue(any("不存在" in issue for issue in detail["issues"]))

    def test_handoff_modes_distinguish_structured_brief_and_none(self) -> None:
        os.makedirs(self.fx.gamma, exist_ok=True)
        gamma_brief = os.path.join(self.fx.gamma, "DSH_HANDOFF.md")
        _write(gamma_brief, "# 地下补给线简报\\n")
        config = json.loads(json.dumps(self.fx.config))
        config["projects"][2]["handoff_files"] = [gamma_brief]
        self.fx.write_config(config)

        app = self.fx.app()
        cards = {p["id"]: p for p in app.project_cards()}
        self.assertEqual(cards["alpha"]["handoff"]["mode"], "structured")
        self.assertEqual(cards["beta"]["handoff"]["mode"], "none")
        self.assertEqual(cards["gamma"]["handoff"]["mode"], "brief")
        self.assertEqual(cards["gamma"]["handoff"]["brief_count"], 1)
        self.assertFalse(cards["gamma"]["handoff_can_create"])

    def test_duplicate_project_id_rejected(self) -> None:
        config = json.loads(json.dumps(self.fx.config))
        config["projects"].append(dict(config["projects"][0]))
        self.fx.write_config(config)
        with self.assertRaises(ConfigError):
            ProjectManager(self.fx.root, os.path.join(self.fx.root, "config", "projects.json"))

    def test_arbitrary_project_and_prefix_are_supported(self) -> None:
        config = json.loads(json.dumps(self.fx.config))
        config["projects"].append({
            "id": "delta",
            "name": "Delta",
            "code_prefix": "DE",
            "description": "任意项目",
            "root": self.tmp,
            "repos": [],
            "handoff_dir": None,
            "handoff_template_dir": None,
            "handoff_files": [],
            "docs": [],
        })
        self.fx.write_config(config)
        pm = ProjectManager(self.fx.root, os.path.join(self.fx.root, "config", "projects.json"))
        self.assertIsNotNone(pm.get("delta"))
        self.assertEqual(pm.get("delta")["code_prefix"], "DE")

    def test_duplicate_prefix_rejected(self) -> None:
        config = json.loads(json.dumps(self.fx.config))
        config["projects"][1]["code_prefix"] = config["projects"][0]["code_prefix"]
        self.fx.write_config(config)
        with self.assertRaises(ConfigError):
            ProjectManager(self.fx.root, os.path.join(self.fx.root, "config", "projects.json"))

    def test_example_config_is_loadable_and_generic(self) -> None:
        example = os.path.join(ROOT, "config", "projects.example.json")
        pm = ProjectManager(self.fx.root, example)
        self.assertEqual([p["id"] for p in pm.projects], ["example"])
        self.assertEqual(pm.projects[0]["code_prefix"], "EX")


class TaskManagerTests(BaseCase):
    """B. 任务管理：创建、修改、状态、持久化、项目隔离、ID 唯一。"""

    def test_create_update_and_persist(self) -> None:
        db = Database(os.path.join(self.fx.root, "data", "projecthub.db"))
        db.init()
        pm = ProjectManager(self.fx.root, os.path.join(self.fx.root, "config", "projects.json"))
        tasks = TaskManager(db, pm)

        task = tasks.create("alpha", "实现地图 A", "描述", priority="高", assigned_agent="DSH")
        self.assertEqual(task["task_id"], "AL-0001")
        self.assertEqual(task["status"], "待执行")
        self.assertEqual(task["priority"], "高")

        updated = tasks.update("AL-0001", {"status": "进行中", "notes": "开工"})
        self.assertEqual(updated["status"], "进行中")
        self.assertEqual(updated["status_source"], "manual")

        reopened = TaskManager(Database(os.path.join(self.fx.root, "data", "projecthub.db")), pm)
        self.assertEqual(reopened.get("AL-0001")["status"], "进行中")
        self.assertEqual(reopened.get("AL-0001")["notes"], "开工")

    def test_ids_unique_per_project_and_projects_isolated(self) -> None:
        app = self.fx.app()
        alpha1 = app.tasks.create("alpha", "AL 任务一")
        alpha2 = app.tasks.create("alpha", "AL 任务二")
        beta = app.tasks.create("beta", "BE 任务一")
        gamma = app.tasks.create("gamma", "GA 任务一")
        self.assertEqual([alpha1["task_id"], alpha2["task_id"]], ["AL-0001", "AL-0002"])
        self.assertEqual(beta["task_id"], "BE-0001")
        self.assertEqual(gamma["task_id"], "GA-0001")
        self.assertEqual(len(app.tasks.list(project_id="alpha")), 2)
        self.assertEqual(len(app.tasks.list(project_id="beta")), 1)

    def test_invalid_values_rejected(self) -> None:
        app = self.fx.app()
        with self.assertRaises(TaskError):
            app.tasks.create("alpha", "")
        with self.assertRaises(TaskError):
            app.tasks.create("alpha", "x", status="未知状态")
        with self.assertRaises(TaskError):
            app.tasks.create("unknown", "x")
        task = app.tasks.create("alpha", "x")
        with self.assertRaises(TaskError):
            app.tasks.update(task["task_id"], {"status": "乱写"})
        with self.assertRaises(TaskError):
            app.tasks.update(task["task_id"], {"task_id": "AL-9999"})

    def test_logical_delete_hides_task_and_keeps_sequence(self) -> None:
        app = self.fx.app()
        first = app.tasks.create("alpha", "待删除任务")
        second = app.tasks.create("alpha", "保留任务")
        app.tasks.delete(first["task_id"])

        self.assertIsNone(app.tasks.get(first["task_id"]))
        deleted = app.tasks.get(first["task_id"], include_deleted=True)
        self.assertIsNotNone(deleted)
        self.assertTrue(deleted["deleted_at"])
        self.assertEqual([t["task_id"] for t in app.tasks.list()], [second["task_id"]])
        self.assertEqual(app.tasks.stats()["total"], 1)
        with self.assertRaises(TaskError):
            app.tasks.update(first["task_id"], {"status": "进行中"})

        third = app.tasks.create("alpha", "删除后新建")
        self.assertEqual(third["task_id"], "AL-0003", "删除不应复用旧编号")

        reopened = self.fx.app()
        self.assertIsNone(reopened.tasks.get(first["task_id"]))
        self.assertEqual(reopened.tasks.get(third["task_id"])["title"], "删除后新建")

    def test_filters(self) -> None:
        app = self.fx.app()
        app.tasks.create("alpha", "地图敌人", priority="高", status="进行中", assigned_agent="DSH")
        app.tasks.create("alpha", "地图道具", priority="低", status="已完成", assigned_agent="人工")
        app.tasks.create("beta", "集群兼容", priority="高", status="待审查")
        self.assertEqual(len(app.tasks.list(query="地图")), 2)
        self.assertEqual(len(app.tasks.list(status="进行中")), 1)
        self.assertEqual(len(app.tasks.list(priority="高")), 2)
        self.assertEqual(len(app.tasks.list(agent="DSH")), 1)
        self.assertEqual(len(app.tasks.list(project_id="beta")), 1)
        stats = app.tasks.stats()
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["in_progress"], 1)
        self.assertEqual(stats["in_review"], 1)
        self.assertEqual(stats["done"], 1)


class HandoffTests(BaseCase):
    """C. AI-HANDOFF：识别、去重、关联、生成、不修改历史文件。"""

    def test_scan_maps_real_formats(self) -> None:
        app = self.fx.app()
        items = {item["request_path"]: item for item in app.handoffs.scan()}
        self.assertEqual(len(items), 3)
        draft = items[os.path.join(self.fx.handoff, "requests", "20261120-145825263-7ebaaa6dc0ba")]
        done = items[os.path.join(self.fx.handoff, "requests", "20261121-053159649-cab686d5e23d")]
        brief = items[self.fx.brief]
        self.assertEqual(draft["derived_status"], "待规划")
        self.assertEqual(draft["status_text"], "DRAFT")
        self.assertEqual(done["derived_status"], "待审查")
        self.assertEqual(done["report_state"], "COMPLETE")
        self.assertEqual(done["title"], "示例历史任务")
        self.assertEqual(done["evidence_count"], 5)
        self.assertEqual(brief["kind"], "brief")
        self.assertEqual(brief["derived_status"], "待核实")

    def test_sync_is_idempotent_and_inputs_untouched(self) -> None:
        app = self.fx.app()
        before = _digest_tree(self.fx.handoff)
        first = app.handoffs.sync()
        second = app.handoffs.sync()
        after = _digest_tree(self.fx.handoff)
        self.assertEqual(first["imported"], 3)
        self.assertEqual(second["imported"], 0)
        self.assertEqual(second["existing"], 3)
        self.assertEqual(before, after, "同步不应修改任何交接文件")
        self.assertEqual(app.db.health()["counts"]["handoffs"], 3)

        alpha_tasks = app.tasks.list(project_id="alpha")
        self.assertEqual(len(alpha_tasks), 3)
        by_source = {t["source_handoff"]: t for t in alpha_tasks}
        done_task = by_source[os.path.join(self.fx.handoff, "requests", "20261121-053159649-cab686d5e23d")]
        self.assertEqual(done_task["status"], "待审查")
        self.assertEqual(done_task["status_source"], "auto")
        self.assertTrue(done_task["report_path"].endswith("RETURN_TO_DSH.md"))

    def test_manual_status_not_overwritten_by_sync(self) -> None:
        app = self.fx.app()
        app.handoffs.sync()
        done = app.tasks.get_by_source(os.path.join(self.fx.handoff, "requests", "20261121-053159649-cab686d5e23d"))
        app.tasks.update(done["task_id"], {"status": "已完成"})
        app.handoffs.sync()
        self.assertEqual(app.tasks.get(done["task_id"])["status"], "已完成")
        self.assertEqual(app.tasks.get(done["task_id"])["status_source"], "manual")

    def test_archive_move_keeps_task_identity_and_path(self) -> None:
        app = self.fx.app()
        app.handoffs.sync()
        done_path = os.path.join(self.fx.handoff, "requests", "20261121-053159649-cab686d5e23d")
        task = app.tasks.get_by_source(done_path)
        app.tasks.update(task["task_id"], {"status": "进行中", "notes": "人工备注，归档后必须保留"})

        archived = os.path.join(self.fx.handoff, "archive", os.path.basename(done_path))
        shutil.move(done_path, archived)

        first = app.handoffs.sync()
        second = app.handoffs.sync()
        self.assertEqual(first["imported"], 0)
        self.assertEqual(second["imported"], 0)
        self.assertEqual(app.tasks.stats()["total"], 3, "归档不应新增任务")
        self.assertEqual(app.db.health()["counts"]["handoffs"], 3)

        kept = app.tasks.get(task["task_id"])
        self.assertEqual(kept["status"], "进行中")
        self.assertEqual(kept["status_source"], "manual")
        self.assertEqual(kept["notes"], "人工备注，归档后必须保留")
        self.assertEqual(os.path.normcase(kept["source_handoff"]), os.path.normcase(archived))

        detail = app.task_detail(task["task_id"])
        self.assertTrue(detail["files"]["source_handoff"]["exists"])
        self.assertEqual(
            os.path.normcase(detail["files"]["source_handoff"]["path"]), os.path.normcase(archived)
        )
        self.assertTrue(detail["files"]["source_handoff"]["request"]["exists"])
        self.assertTrue(detail["files"]["report"]["exists"])

    def test_deleted_imported_task_is_not_recreated_by_sync(self) -> None:
        app = self.fx.app()
        app.handoffs.sync()
        done_path = os.path.join(self.fx.handoff, "requests", "20261121-053159649-cab686d5e23d")
        task = app.tasks.get_by_source(done_path)
        app.tasks.delete(task["task_id"])

        result = app.handoffs.sync()
        self.assertEqual(result["imported"], 0, "已删除的导入任务不能因日常同步被重新创建")
        self.assertEqual(len(app.tasks.list()), 2)
        self.assertIsNotNone(app.tasks.get(task["task_id"], include_deleted=True))
        self.assertEqual(app.db.health()["counts"]["handoffs"], 3)

    def test_same_package_in_both_folders_is_one_handoff(self) -> None:
        app = self.fx.app()
        app.handoffs.sync()
        done_path = os.path.join(self.fx.handoff, "requests", "20261121-053159649-cab686d5e23d")
        archived = os.path.join(self.fx.handoff, "archive", os.path.basename(done_path))
        shutil.move(done_path, archived)
        shutil.copytree(archived, done_path)

        matches = [
            i for i in app.handoffs.scan()
            if i["identity_key"] == "pkg:" + os.path.basename(done_path)
        ]
        self.assertEqual(len(matches), 1, "同一包同时出现在两处时只能有一条交接记录")
        self.assertEqual(os.path.normcase(matches[0]["request_path"]), os.path.normcase(done_path))
        self.assertIn(archived, matches[0].get("duplicate_paths", []))

        result = app.handoffs.sync()
        self.assertEqual(result["imported"], 0)
        self.assertEqual(app.tasks.stats()["total"], 3)

    def test_late_report_is_linked_without_overwriting_manual_status(self) -> None:
        app = self.fx.app()
        draft = os.path.join(self.fx.handoff, "requests", "20261120-145825263-7ebaaa6dc0ba")
        report = os.path.join(draft, "RETURN_TO_DSH.md")
        os.remove(report)

        app.handoffs.sync()
        task = app.tasks.get_by_source(draft)
        self.assertIsNone(task["report_path"])
        self.assertEqual(task["status"], "待规划")
        app.tasks.update(task["task_id"], {"status": "进行中"})

        _write(report, "# return\\n\\nReport-State: COMPLETE\\n")
        result = app.handoffs.sync()
        self.assertEqual(result["imported"], 0)
        refreshed = app.tasks.get(task["task_id"])
        self.assertEqual(refreshed["status"], "进行中", "人工状态不能被报告同步覆盖")
        self.assertEqual(refreshed["status_source"], "manual")
        self.assertEqual(os.path.normcase(refreshed["report_path"]), os.path.normcase(report))

        detail = app.task_detail(task["task_id"])
        self.assertTrue(detail["files"]["report"]["exists"])

    def test_manual_report_path_is_preserved(self) -> None:
        app = self.fx.app()
        app.handoffs.sync()
        done = os.path.join(self.fx.handoff, "requests", "20261121-053159649-cab686d5e23d")
        task = app.tasks.get_by_source(done)
        custom = os.path.join(self.tmp, "my-report.md")
        _write(custom, "# 人工指定的报告\\n")
        app.tasks.update(task["task_id"], {"report_path": custom})

        app.handoffs.sync()
        self.assertEqual(os.path.normcase(app.tasks.get(task["task_id"])["report_path"]), os.path.normcase(custom))

    def test_create_request_follows_existing_layout(self) -> None:
        app = self.fx.app()
        task = app.tasks.create("alpha", "新交接任务", "实现一个可验证的改动。", priority="高", assigned_agent="DSH")
        templates_before = _digest_tree(self.fx.templates)
        result = app.handoffs.create_request(task)
        self.assertTrue(os.path.isdir(result["request_path"]))
        for name in ("REQUEST.md", "RETURN_TO_DSH.md", "STATUS.md", "SNAPSHOT.md", "evidence"):
            self.assertTrue(os.path.exists(os.path.join(result["request_path"], name)), name)
        status_text = read_text(os.path.join(result["request_path"], "STATUS.md"))
        self.assertIn("State: DRAFT", status_text)
        request_text = read_text(os.path.join(result["request_path"], "REQUEST.md"))
        self.assertIn(task["task_id"], request_text)
        self.assertIn("ProjectHub 任务", request_text)
        snapshot = read_text(os.path.join(result["request_path"], "SNAPSHOT.md"))
        self.assertIn("Branch: main", snapshot)
        self.assertIn("Worktree at capture: clean", snapshot)
        self.assertEqual(templates_before, _digest_tree(self.fx.templates), "不得修改原模板")

        updated = app.tasks.get(task["task_id"])
        self.assertEqual(updated["source_handoff"], result["request_path"])
        self.assertIsNotNone(updated["handoff_id"])
        with self.assertRaises(HandoffError) as ctx:
            app.handoffs.create_request(updated)
        self.assertEqual(ctx.exception.code, "already_linked")

    def test_create_request_rejected_on_dirty_worktree(self) -> None:
        app = self.fx.app()
        task = app.tasks.create("alpha", "脏工作区交接")
        _write(os.path.join(self.fx.repo, "dirty.txt"), "x")
        requests_dir = os.path.join(self.fx.handoff, "requests")
        before = sorted(os.listdir(requests_dir))
        with self.assertRaises(HandoffError) as ctx:
            app.handoffs.create_request(task)
        self.assertEqual(ctx.exception.code, "dirty_worktree")
        self.assertEqual(sorted(os.listdir(requests_dir)), before, "失败不得留下半成品")

    def test_create_request_requires_configured_project(self) -> None:
        app = self.fx.app()
        task = app.tasks.create("beta", "无交接目录的项目")
        with self.assertRaises(HandoffError) as ctx:
            app.handoffs.create_request(task)
        self.assertEqual(ctx.exception.code, "handoff_unavailable")


class MigrationTests(BaseCase):
    """旧库就地升级：保留任务 ID、人工状态和 handoff_id。"""

    def _legacy_db(self) -> tuple[str, str, str]:
        db_path = os.path.join(self.fx.root, "data", "projecthub.db")
        done = os.path.join(self.fx.handoff, "requests", "20261121-053159649-cab686d5e23d")
        legacy_handoff = "hof-legacy000001"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '', priority TEXT NOT NULL DEFAULT '中',
                status TEXT NOT NULL DEFAULT '待执行', status_source TEXT NOT NULL DEFAULT 'manual',
                assigned_agent TEXT NOT NULL DEFAULT '未指派', created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, source_handoff TEXT, report_path TEXT,
                notes TEXT NOT NULL DEFAULT '', handoff_id TEXT
            );
            CREATE TABLE task_seq (project_id TEXT PRIMARY KEY, last_seq INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE handoffs (
                handoff_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'request', request_path TEXT NOT NULL, report_path TEXT,
                status_text TEXT, report_state TEXT, derived_status TEXT NOT NULL DEFAULT '待核实',
                updated_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO task_seq(project_id, last_seq) VALUES('alpha', 1)"
        )
        conn.execute(
            "INSERT INTO tasks(task_id, project_id, title, status, status_source, assigned_agent, "
            "created_at, updated_at, source_handoff, report_path, notes, handoff_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "AL-0001", "alpha", "旧库人工任务", "进行中", "manual", "DSH",
                "2026-01-01 00:00:00", "2026-01-02 00:00:00", done,
                os.path.join(done, "RETURN_TO_DSH.md"), "旧库备注", legacy_handoff,
            ),
        )
        conn.execute(
            "INSERT INTO handoffs(handoff_id, project_id, title, kind, request_path, report_path, "
            "status_text, report_state, derived_status, updated_at, last_seen_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                legacy_handoff, "alpha", "示例历史任务", "request", done,
                os.path.join(done, "RETURN_TO_DSH.md"), "READY_FOR_DSH", "COMPLETE", "待审查",
                "2026-01-02 00:00:00", "2026-01-02 00:00:00",
            ),
        )
        conn.commit()
        conn.close()
        return db_path, done, legacy_handoff

    def test_old_database_migrates_and_syncs_without_losing_identity(self) -> None:
        db_path, done, legacy_handoff = self._legacy_db()
        app = self.fx.app()  # App.init 触发迁移
        conn = sqlite3.connect(db_path)
        try:
            task_cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
            handoff_cols = {row[1] for row in conn.execute("PRAGMA table_info(handoffs)")}
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            identity = conn.execute(
                "SELECT identity_key FROM handoffs WHERE handoff_id = ?", (legacy_handoff,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertIn("deleted_at", task_cols)
        self.assertIn("revision", task_cols)
        self.assertIn("report_operation_id", task_cols)
        self.assertIn("claim_operation_id", task_cols)
        self.assertIn("report_summary", task_cols)
        self.assertIn("report_digest", task_cols)
        self.assertIn("delete_operation_id", task_cols)
        self.assertIn("archived_at", task_cols)
        self.assertIn("review_tier", task_cols)
        self.assertIn("rework_note", task_cols)
        self.assertIn("identity_key", handoff_cols)
        self.assertEqual(version, 11)
        self.assertIn("approvals", tables)
        self.assertEqual(app.db.health()["migration_conflicts"], 0)
        self.assertEqual(identity, "pkg:" + os.path.basename(done))
        self.assertEqual(app.db.health()["migration_conflicts"], 0)

        app.handoffs.sync()
        task = app.tasks.get("AL-0001")
        self.assertEqual(task["status"], "进行中")
        self.assertEqual(task["status_source"], "manual")
        self.assertEqual(task["notes"], "旧库备注")
        self.assertEqual(task["handoff_id"], legacy_handoff)
        self.assertEqual(app.tasks.stats()["total"], 3)

        archived = os.path.join(self.fx.handoff, "archive", os.path.basename(done))
        shutil.move(done, archived)
        app.handoffs.sync()
        app.handoffs.sync()
        task = app.tasks.get("AL-0001")
        self.assertEqual(task["handoff_id"], legacy_handoff)
        self.assertEqual(task["status"], "进行中")
        self.assertEqual(os.path.normcase(task["source_handoff"]), os.path.normcase(archived))
        self.assertEqual(app.tasks.stats()["total"], 3)


class ConflictSyncTests(BaseCase):
    """旧库历史重复记录：跳过冲突包，其余交接仍能正常同步。"""

    PKG = "20261121-053159649-cab686d5e23d"

    def _legacy_conflict_db(self) -> tuple[str, str, str, str]:
        """两条同身份历史记录（requests/archive 各一条，各关联任务），磁盘只留归档包。"""
        done = os.path.join(self.fx.handoff, "requests", self.PKG)
        archived = os.path.join(self.fx.handoff, "archive", self.PKG)
        shutil.move(done, archived)
        shutil.rmtree(os.path.join(self.fx.handoff, "requests", "20261120-145825263-7ebaaa6dc0ba"))
        os.remove(self.fx.brief)

        normal = os.path.join(self.fx.handoff, "requests", "20261122-101010101-normal000001")
        _write(os.path.join(normal, "STATUS.md"), "# normal\n\nState: READY_FOR_CODEX\n")
        _write(os.path.join(normal, "REQUEST.md"), "# 正常待导入任务\n")
        _write(os.path.join(normal, "RETURN_TO_DSH.md"), "# return\n\nReport-State: PENDING\n")

        db_path = os.path.join(self.fx.root, "data", "projecthub.db")
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE tasks (
                    task_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '', priority TEXT NOT NULL DEFAULT '中',
                    status TEXT NOT NULL DEFAULT '待执行', status_source TEXT NOT NULL DEFAULT 'manual',
                    assigned_agent TEXT NOT NULL DEFAULT '未指派', created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, source_handoff TEXT, report_path TEXT,
                    notes TEXT NOT NULL DEFAULT '', handoff_id TEXT
                );
                CREATE TABLE task_seq (project_id TEXT PRIMARY KEY, last_seq INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE handoffs (
                    handoff_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'request', request_path TEXT NOT NULL, report_path TEXT,
                    status_text TEXT, report_state TEXT, derived_status TEXT NOT NULL DEFAULT '待核实',
                    updated_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
                );
                """
            )
            conn.execute("INSERT INTO task_seq(project_id, last_seq) VALUES('alpha', 2)")
            for handoff_id, path in (
                ("hof-hist-requests", done),
                ("hof-hist-archive", archived),
            ):
                conn.execute(
                    "INSERT INTO handoffs(handoff_id, project_id, title, kind, request_path, "
                    "status_text, report_state, derived_status, updated_at, last_seen_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        handoff_id, "alpha", "历史重复任务", "request", path,
                        "READY_FOR_DSH", "COMPLETE", "待审查", "2026-01-02 00:00:00",
                        "2026-01-02 00:00:00",
                    ),
                )
            for task_id, handoff_id, path, status, note in (
                ("AL-0001", "hof-hist-requests", done, "进行中", "requests 侧备注"),
                ("AL-0002", "hof-hist-archive", archived, "已完成", "archive 侧备注"),
            ):
                conn.execute(
                    "INSERT INTO tasks(task_id, project_id, title, status, status_source, "
                    "assigned_agent, created_at, updated_at, source_handoff, notes, handoff_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        task_id, "alpha", f"历史任务 {task_id}", status, "manual", "DSH",
                        "2026-01-01 00:00:00", "2026-01-02 00:00:00", path, note, handoff_id,
                    ),
                )
            conn.commit()
        finally:
            conn.close()
        return db_path, done, archived, normal

    def test_conflict_does_not_block_other_handoffs(self) -> None:
        db_path, done, archived, normal = self._legacy_conflict_db()
        app = self.fx.app()
        self.assertEqual(app.db.health()["migration_conflicts"], 1)

        first = app.handoffs.sync()
        self.assertEqual(first["scanned"], 2)
        self.assertEqual(first["imported"], 1)
        self.assertEqual(first["conflict_count"], 1)
        self.assertEqual(first["skipped_conflicts"], 1)
        self.assertEqual(len(first["conflicts"][0]["records"]), 2)
        normal_task = app.tasks.get_by_source(normal)
        self.assertIsNotNone(normal_task)
        self.assertEqual(normal_task["status"], "待执行")

        second = app.handoffs.sync()
        self.assertEqual(second["imported"], 0, "第二次同步不能重复导入")
        self.assertEqual(second["existing"], 1)
        self.assertEqual(second["conflict_count"], 1)

        # 两条历史记录及其任务关联、人工状态、备注原样保留。
        self.assertEqual(app.db.health()["counts"]["handoffs"], 3)
        self.assertEqual(app.db.health()["counts"]["tasks"], 3)
        for task_id, handoff_id, path, status, note in (
            ("AL-0001", "hof-hist-requests", done, "进行中", "requests 侧备注"),
            ("AL-0002", "hof-hist-archive", archived, "已完成", "archive 侧备注"),
        ):
            task = app.tasks.get(task_id)
            self.assertEqual(task["handoff_id"], handoff_id)
            self.assertEqual(task["source_handoff"], path)
            self.assertEqual(task["status"], status)
            self.assertEqual(task["status_source"], "manual")
            self.assertEqual(task["notes"], note)

    def test_single_import_of_conflict_returns_business_error(self) -> None:
        self._legacy_conflict_db()
        app = self.fx.app()
        conflict_item = next(item for item in app.handoffs.scan() if item.get("conflict"))
        with self.assertRaises(HandoffError) as ctx:
            app.handoffs.import_one(conflict_item["handoff_id"])
        self.assertEqual(ctx.exception.code, "handoff_conflict")
        self.assertEqual(app.db.health()["counts"]["handoffs"], 2)
        self.assertEqual(app.db.health()["counts"]["tasks"], 2)
        self.assertEqual(app.db.health()["migration_conflicts"], 1)

    def test_http_conflict_list_and_import_error(self) -> None:
        self._legacy_conflict_db()
        app = self.fx.app()
        httpd = make_server("127.0.0.1", 0, self.fx.root)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        def call(path: str, method: str = "GET", body: dict | None = None):
            data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(base + path, data=data, method=method)
            req.add_header("Content-Type", "application/json; charset=utf-8")
            req.add_header("X-ProjectHub", "1")
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                with exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

        try:
            status, body = call("/api/handoffs")
            self.assertEqual(status, 200)
            self.assertEqual(body["conflict_count"], 1)
            conflict = body["conflicts"][0]
            self.assertEqual(conflict["identity_key"], "pkg:" + self.PKG)
            self.assertEqual(len(conflict["records"]), 2)
            conflict_item = next(item for item in body["handoffs"] if item.get("conflict"))
            self.assertFalse(conflict_item["can_import"])
            self.assertTrue(conflict_item["conflict"])

            status, body = call(
                f"/api/handoffs/{conflict_item['handoff_id']}/import", method="POST", body={}
            )
            self.assertEqual(status, 409)
            self.assertEqual(body["error"]["code"], "handoff_conflict")
            self.assertEqual(len(body["error"]["details"]["records"]), 2)

            status, body = call("/api/handoffs/sync", method="POST", body={})
            self.assertEqual(status, 200)
            self.assertEqual(body["imported"], 1)
            self.assertEqual(body["conflict_count"], 1)
        finally:
            httpd.shutdown()
            httpd.server_close()


class TaskPolicyTests(BaseCase):
    """G. 无项目任务策略：开关持久化、自动登记、拒绝孤儿任务。"""

    def test_default_policy_is_deny_and_persists(self) -> None:
        app = self.fx.app()
        self.assertFalse(app.pm.task_policy()["allow_unregistered_projects"])
        app.pm.save_task_policy(True)
        self.assertTrue(app.pm.task_policy()["allow_unregistered_projects"])

        reopened = self.fx.app()
        self.assertTrue(reopened.pm.task_policy()["allow_unregistered_projects"])

    def test_desktop_notifications_default_on_and_persist(self) -> None:
        app = self.fx.app()
        policy = app.pm.task_policy()
        self.assertTrue(policy["allow_desktop_notifications"])
        app.pm.save_task_policy(allow_desktop_notifications=False)
        self.assertFalse(self.fx.app().pm.task_policy()["allow_desktop_notifications"])
        app.pm.save_task_policy(allow_desktop_notifications=True)
        self.assertTrue(self.fx.app().pm.task_policy()["allow_desktop_notifications"])

    def test_http_settings_roundtrip_and_header(self) -> None:
        app = self.fx.app()
        httpd = make_server("127.0.0.1", 0, self.fx.root)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            status, body = self.json_call("/api/settings")
            self.assertEqual(status, 200)
            self.assertFalse(body["settings"]["task_policy"]["allow_unregistered_projects"])

            status, body = self.json_call(
                "/api/settings", "PATCH",
                {"task_policy": {"allow_unregistered_projects": True}},
            )
            self.assertEqual(status, 400)
            self.assertEqual(body["error"]["code"], "missing_header")

            status, body = self.json_call(
                "/api/settings", "PATCH",
                {"task_policy": {"allow_unregistered_projects": True}},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 200)
            self.assertTrue(body["settings"]["task_policy"]["allow_unregistered_projects"])
            status, body = self.json_call("/api/settings")
            self.assertTrue(body["settings"]["task_policy"]["allow_unregistered_projects"])
            reopened = self.fx.app()
            self.assertTrue(reopened.pm.task_policy()["allow_unregistered_projects"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_unknown_project_without_metadata_is_rejected(self) -> None:
        app = self.fx.app()
        httpd = make_server("127.0.0.1", 0, self.fx.root)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            status, body = self.json_call(
                "/api/tasks", "POST",
                {"project_id": "ghost", "title": "不应创建"},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 400)
            self.assertEqual(body["error"]["code"], "project_required")
            status, listing = self.json_call("/api/tasks")
            self.assertEqual(listing["count"], 0)
            status, _ = self.json_call("/api/projects/ghost")
            self.assertEqual(status, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_metadata_registers_project_and_creates_task(self) -> None:
        app = self.fx.app()
        root = os.path.join(self.fx.root, "delta_project")
        os.makedirs(root, exist_ok=True)
        httpd = make_server("127.0.0.1", 0, self.fx.root)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            status, body = self.json_call(
                "/api/tasks", "POST",
                {
                    "project_id": "delta",
                    "project": {"id": "delta", "name": "Delta", "code_prefix": "DE", "root": root},
                    "title": "自动登记后的任务",
                },
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 201, body)
            self.assertEqual(body["task"]["task_id"], "DE-0001")
            status, project = self.json_call("/api/projects/delta")
            self.assertEqual(status, 200)
            self.assertEqual(project["project"]["root"], root)

            reopened = self.fx.app()
            self.assertIsNotNone(reopened.pm.get("delta"))
            self.assertEqual(reopened.tasks.get("DE-0001")["title"], "自动登记后的任务")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_allowed_policy_creates_projectless_task(self) -> None:
        app = self.fx.app()
        app.pm.save_task_policy(True)
        httpd = make_server("127.0.0.1", 0, self.fx.root)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            status, body = self.json_call(
                "/api/tasks", "POST",
                {"project_id": "solo", "title": "无项目任务"},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 201, body)
            self.assertEqual(body["task"]["task_id"], "SOL-0001")
            self.assertEqual(body["task"]["project_id"], "solo")
            self.assertIsNone(app.pm.get("solo"))
            self.assertNotIn("solo", [p["id"] for p in app.pm.projects])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_invalid_task_does_not_register_project(self) -> None:
        root = os.path.join(self.fx.root, "delta_invalid")
        os.makedirs(root, exist_ok=True)
        httpd = make_server("127.0.0.1", 0, self.fx.root)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"
        meta = {"id": "delta", "name": "Delta", "code_prefix": "DE", "root": root}
        try:
            for title, status_value, expected in (
                ("   ", "待执行", "invalid_title"),
                ("合法标题", "不存在状态", "invalid_value"),
            ):
                code, body = self.json_call(
                    "/api/tasks",
                    "POST",
                    {"project_id": "delta", "project": meta, "title": title, "status": status_value},
                    {"X-ProjectHub": "1"},
                )
                self.assertEqual(code, 400, body)
                self.assertEqual(body["error"]["code"], expected)
                self.assertIsNone(httpd.app.pm.get("delta"))
                with open(os.path.join(self.fx.root, "config", "projects.json"), encoding="utf-8") as fh:
                    raw = json.load(fh)
                self.assertNotIn("delta", [p["id"] for p in raw["projects"]])
                code, listing = self.json_call("/api/tasks")
                self.assertEqual(listing["count"], 0)
                with httpd.app.db.connect() as conn:
                    self.assertEqual(
                        conn.execute("SELECT COUNT(*) AS n FROM task_seq WHERE project_id='delta'").fetchone()["n"],
                        0,
                    )
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_failed_persist_rolls_back_auto_registered_project(self) -> None:
        root = os.path.join(self.fx.root, "delta_rollback")
        os.makedirs(root, exist_ok=True)
        httpd = make_server("127.0.0.1", 0, self.fx.root)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def fail_create(**kwargs):
            raise RuntimeError("simulated persistence failure")

        httpd.app.tasks.create = fail_create  # type: ignore[method-assign]
        try:
            status, body = self.json_call(
                "/api/tasks",
                "POST",
                {
                    "project_id": "delta",
                    "project": {"id": "delta", "name": "Delta", "code_prefix": "DE", "root": root},
                    "title": "模拟写库失败",
                },
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 500, body)
            self.assertIsNone(httpd.app.pm.get("delta"))
            with open(os.path.join(self.fx.root, "config", "projects.json"), encoding="utf-8") as fh:
                raw = json.load(fh)
            self.assertNotIn("delta", [p["id"] for p in raw["projects"]])
            self.assertIn("alpha", [p["id"] for p in raw["projects"]])
            with httpd.app.db.connect() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"], 0)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) AS n FROM task_seq WHERE project_id='delta'").fetchone()["n"],
                    0,
                )
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_allowed_policy_accepts_empty_project_id(self) -> None:
        app = self.fx.app()
        app.pm.save_task_policy(True)
        httpd = make_server("127.0.0.1", 0, self.fx.root)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            status, body = self.json_call(
                "/api/tasks", "POST", {"project_id": "", "title": "真正无项目"},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 201, body)
            self.assertEqual(body["task"]["task_id"], "TASK-0001")
            self.assertEqual(body["task"]["project_id"], "")
            status, detail = self.json_call("/api/tasks/TASK-0001")
            self.assertEqual(status, 200)
            self.assertIsNone(detail["project"])
            reopened = self.fx.app()
            self.assertEqual(reopened.tasks.get("TASK-0001")["title"], "真正无项目")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_metadata_requires_real_root_and_unique_prefix(self) -> None:
        app = self.fx.app()
        with self.assertRaises(ConfigError):
            app.pm.add_project({"id": "nope", "code_prefix": "NO", "root": os.path.join(self.fx.root, "missing")})
        with self.assertRaises(ConfigError):
            app.pm.add_project({"id": "dup", "code_prefix": "AL", "root": self.fx.alpha})
        self.assertIsNone(app.pm.get("nope"))
        self.assertIsNone(app.pm.get("dup"))


class AgentRegistryTests(BaseCase):
    """H. 执行 Agent 注册表：内置常见 Agent、自定义、停用与历史兼容。"""

    def test_builtin_registry_includes_common_agents_as_manual(self) -> None:
        app = self.fx.app()
        agents = {a["id"]: a for a in app.pm.agent_list()}
        for agent_id in ("DSH", "Codex", "人工", "未指派", "MiniMax", "Claude", "Gemini", "Grok", "Copilot"):
            self.assertIn(agent_id, agents)
        for agent_id in ("MiniMax", "Claude", "Gemini", "Grok", "Copilot"):
            self.assertEqual(agents[agent_id]["name"], agent_id)
            self.assertEqual(agents[agent_id]["mode"], "manual")
            self.assertTrue(agents[agent_id]["builtin"])
            self.assertTrue(agents[agent_id]["enabled"])
            self.assertIn("人工交接", agents[agent_id]["note"])
            normalized = app.tasks.validate_new("内置 Agent 建单校验", assigned_agent=agent_id)
            self.assertEqual(normalized["assigned_agent"], agent_id)

    def test_custom_agent_create_rename_disable_and_validation(self) -> None:
        app = self.fx.app()
        agent = app.pm.add_agent("像素画师", "只接美术任务")
        self.assertTrue(agent["id"].startswith("agent-"))
        self.assertEqual(agent["name"], "像素画师")
        self.assertEqual(agent["mode"], "manual")
        self.assertTrue(agent["enabled"])
        self.assertIn(agent["id"], app.pm.enabled_agent_ids())

        with self.assertRaises(ConfigError):
            app.pm.add_agent("像素画师")
        with self.assertRaises(ConfigError):
            app.pm.add_agent("   ")
        with self.assertRaises(ConfigError):
            app.pm.add_agent("x" * 41)
        with self.assertRaises(ConfigError):
            app.pm.update_agent("MiniMax", name="改名")
        with self.assertRaises(ConfigError):
            app.pm.update_agent(agent["id"], enabled="false")  # type: ignore[arg-type]

        renamed = app.pm.update_agent(agent["id"], name="Pixel Artist")
        self.assertEqual(renamed["name"], "Pixel Artist")
        disabled = app.pm.update_agent(agent["id"], enabled=False)
        self.assertFalse(disabled["enabled"])
        self.assertNotIn(agent["id"], app.pm.enabled_agent_ids())
        reopened = self.fx.app()
        self.assertEqual(reopened.pm.get_agent(agent["id"])["name"], "Pixel Artist")
        self.assertFalse(reopened.pm.get_agent(agent["id"])["enabled"])

    def test_http_custom_agent_create_assign_filter_and_disable_history(self) -> None:
        httpd = make_server("127.0.0.1", 0, self.fx.root)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            status, body = self.json_call("/api/agents")
            self.assertEqual(status, 200)
            self.assertIn("MiniMax", [a["id"] for a in body["agents"]])

            status, body = self.json_call(
                "/api/agents", "POST", {"name": "Pixel", "note": "前端与美术"},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 201, body)
            agent_id = body["agent"]["id"]

            status, body = self.json_call(
                "/api/tasks", "POST",
                {"project_id": "alpha", "title": "MiniMax 可接的前端任务", "assigned_agent": agent_id},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 201, body)
            task_id = body["task"]["task_id"]
            self.assertEqual(body["task"]["assigned_agent"], agent_id)

            status, body = self.json_call("/api/tasks?agent=" + urllib.parse.quote(agent_id))
            self.assertEqual(status, 200)
            self.assertEqual([t["task_id"] for t in body["tasks"]], [task_id])

            status, body = self.json_call(
                f"/api/agents/{agent_id}", "PATCH", {"enabled": False},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 200, body)
            self.assertFalse(body["agent"]["enabled"])

            status, body = self.json_call(f"/api/tasks/{task_id}")
            self.assertEqual(status, 200)
            self.assertEqual(body["task"]["assigned_agent"], agent_id)
            status, body = self.json_call("/api/tasks?agent=" + urllib.parse.quote(agent_id))
            self.assertEqual([t["task_id"] for t in body["tasks"]], [task_id])
            status, body = self.json_call(
                f"/api/tasks/{task_id}", "PATCH",
                {"title": "停用后仍可改标题", "assigned_agent": agent_id, "expected_revision": 0},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 200, body)

            status, body = self.json_call(
                "/api/tasks", "POST",
                {"project_id": "alpha", "title": "不应指派已停用项", "assigned_agent": agent_id},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 400, body)
            self.assertEqual(body["error"]["code"], "invalid_value")
            status, body = self.json_call(
                f"/api/tasks/{task_id}", "PATCH",
                {"assigned_agent": "MiniMax", "expected_revision": 1},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 200, body)

            status, body = self.json_call(
                "/api/agents/MiniMax", "PATCH", {"enabled": False},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 400, body)
            self.assertEqual(body["error"]["code"], "invalid_agent")
        finally:
            httpd.shutdown()
            httpd.server_close()


class HttpTests(BaseCase):
    """D/E. Web 面板、写接口、文件接口与安全边界。"""

    def setUp(self) -> None:
        super().setUp()
        self.app = self.fx.app()
        self.httpd = make_server("127.0.0.1", 0, self.fx.root)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def test_rework_http_round_trip(self) -> None:
        task = self.app.tasks.create(project_id="beta", title="HTTP 返工")
        self.app.tasks.update(task["task_id"], {"status": "待审查"}, expected_revision=0)
        status, body = self.json_call(
            f"/api/tasks/{task['task_id']}/rework", "POST",
            {"note": "HTTP 层返工内容", "expected_revision": 1},
            {"X-ProjectHub": "1"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["task"]["status"], "需返工")
        self.assertEqual(body["task"]["rework_note"], "HTTP 层返工内容")
        status, listing = self.json_call("/api/tasks?status=" + urllib.parse.quote("需返工"))
        self.assertEqual(status, 200)
        self.assertIn(task["task_id"], [t["task_id"] for t in listing["tasks"]])

    def test_health_overview_and_static(self) -> None:
        status, _, raw = self.call("/")
        self.assertEqual(status, 200)
        self.assertIn(b"ProjectHub Test", raw)
        status, _, raw = self.call("/style.css")
        self.assertEqual(status, 200)
        self.assertIn("text/css", self.call("/style.css")[1])
        status, body = self.json_call("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["app"], "ProjectHub")
        self.assertEqual(body["version"], "1.7.0")
        self.assertTrue(body["instance_id"])
        self.assertEqual(body["root_dir"], os.path.abspath(self.fx.root))
        self.assertEqual(body["config"], os.path.abspath(os.path.join(self.fx.root, "config", "projects.json")))
        self.assertIsInstance(body["pid"], int)
        self.assertTrue(body["reports_dir"].endswith(os.path.join("data", "reports")))
        self.assertEqual(body["database"]["counts"]["tasks"], 0)
        status, body = self.json_call("/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(body["totals"]["projects"], 3)
        self.assertEqual(len(body["projects"]), 3)
        mc = next(p for p in body["projects"] if p["id"] == "gamma")
        self.assertFalse(mc["configured"])

    def test_write_requires_header_and_json(self) -> None:
        status, body = self.json_call("/api/tasks", "POST", {"project_id": "beta", "title": "x"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "missing_header")
        status, body = self.json_call(
            "/api/tasks", "POST", {"project_id": "beta", "title": "x"}, {"X-ProjectHub": "1"}
        )
        self.assertEqual(status, 201, body)

    def test_task_crud_over_http(self) -> None:
        payload = {
            "project_id": "beta",
            "title": "中途加入存档兼容复验",
            "description": "验证 FirstAttach / Existing / NewGame。",
            "priority": "高",
            "assigned_agent": "DSH",
        }
        status, body = self.json_call("/api/tasks", "POST", payload, {"X-ProjectHub": "1"})
        self.assertEqual(status, 201)
        task_id = body["task"]["task_id"]
        self.assertEqual(task_id, "BE-0001")

        status, listing = self.json_call("/api/tasks?project_id=beta&status=%E5%BE%85%E6%89%A7%E8%A1%8C")
        self.assertEqual(status, 200)
        self.assertEqual(listing["count"], 1)

        status, body = self.json_call(f"/api/tasks/{task_id}", "PATCH", {"status": "进行中"}, {"X-ProjectHub": "1"})
        self.assertEqual(status, 200)
        self.assertEqual(body["task"]["status"], "进行中")

        # 条件更新：expected_status 不匹配时拒绝，避免撤回覆盖另一端的修改。
        status, body = self.json_call(
            f"/api/tasks/{task_id}", "PATCH",
            {"status": "阻塞", "expected_status": "待审查"}, {"X-ProjectHub": "1"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "status_conflict")
        self.assertEqual(body["error"]["details"]["current_status"], "进行中")

        status, body = self.json_call(
            f"/api/tasks/{task_id}", "PATCH",
            {"status": "阻塞", "expected_status": "进行中"}, {"X-ProjectHub": "1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["task"]["status"], "阻塞")

        status, detail = self.json_call(f"/api/tasks/{task_id}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["task"]["title"], payload["title"])
        self.assertEqual(detail["project"]["id"], "beta")
        self.assertIn("files", detail)
        self.assertIn("allowed_actions", detail)

        status, body = self.json_call("/api/tasks/AL-9999")
        self.assertEqual(status, 404)

    def test_handoff_sync_and_file_links(self) -> None:
        status, body = self.json_call("/api/handoffs/sync", "POST", {}, {"X-ProjectHub": "1"})
        self.assertEqual(status, 200)
        self.assertEqual(body["imported"], 3)
        status, body = self.json_call("/api/handoffs")
        self.assertEqual(body["count"], 3)
        done = next(h for h in body["handoffs"] if h["derived_status"] == "待审查")
        self.assertTrue(done["imported"])
        self.assertTrue(done["report_exists"])

        query = urllib.parse.urlencode({"path": done["report_path"]})
        status, ctype, raw = self.call("/api/file?" + query)
        self.assertEqual(status, 200)
        self.assertIn("text/plain", ctype)
        self.assertIn("Report-State: COMPLETE", raw.decode("utf-8"))

        # 目录型交接：详情应如实标记 is_dir，并给出目录内真实存在的 REQUEST.md。
        status, detail = self.json_call(f"/api/tasks/{done['task_id']}")
        self.assertEqual(status, 200)
        source = detail["files"]["source_handoff"]
        self.assertTrue(source["is_dir"])
        self.assertTrue(source["request"]["exists"])
        query = urllib.parse.urlencode({"path": source["request"]["path"]})
        status, ctype, raw = self.call("/api/file?" + query)
        self.assertEqual(status, 200)
        self.assertIn("text/plain", ctype)
        self.assertIn("# 示例历史任务", raw.decode("utf-8"))

    def test_delete_task_over_http_is_logical_and_persistent(self) -> None:
        status, body = self.json_call(
            "/api/tasks", "POST",
            {"project_id": "beta", "title": "待删除 HTTP 任务"},
            {"X-ProjectHub": "1"},
        )
        self.assertEqual(status, 201)
        task_id = body["task"]["task_id"]

        status, body = self.json_call(f"/api/tasks/{task_id}", "DELETE", None, {"X-ProjectHub": "1"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["deleted"]["deleted_at"] is not None, True)
        self.assertEqual(body["deleted"]["deleted_by"], "AI")

        status, body = self.json_call(f"/api/tasks/{task_id}")
        self.assertEqual(status, 404)
        status, body = self.json_call("/api/tasks?project_id=beta")
        self.assertEqual(body["count"], 0)
        status, body = self.json_call("/api/overview")
        self.assertEqual(body["totals"]["tasks"], 0)

        reopened = App(self.fx.root)
        reopened.init()
        self.assertIsNone(reopened.tasks.get(task_id))

        status, body = self.json_call(
            "/api/tasks", "POST",
            {"project_id": "beta", "title": "手动删除 HTTP 任务"},
            {"X-ProjectHub": "1"},
        )
        manual_id = body["task"]["task_id"]
        status, body = self.json_call(
            f"/api/tasks/{manual_id}", "DELETE", None,
            {"X-ProjectHub": "1", "X-ProjectHub-Actor": "manual"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["deleted"]["deleted_by"], "manual")

    def test_deleted_only_preserves_unknown_legacy_source(self) -> None:
        status, body = self.json_call(
            "/api/tasks", "POST",
            {"project_id": "beta", "title": "来源未知的旧删除记录"},
            {"X-ProjectHub": "1"},
        )
        self.assertEqual(status, 201)
        task_id = body["task"]["task_id"]
        status, _ = self.json_call(f"/api/tasks/{task_id}", "DELETE", None, {"X-ProjectHub": "1"})
        self.assertEqual(status, 200)
        with sqlite3.connect(self.app.db.path) as conn:
            conn.execute("UPDATE tasks SET deleted_by = NULL WHERE task_id = ?", (task_id,))
        status, body = self.json_call("/api/tasks?deleted_only=true&limit=200")
        self.assertEqual(status, 200, body)
        legacy = [t for t in body["tasks"] if t["task_id"] == task_id]
        self.assertEqual(len(legacy), 1)
        self.assertIsNone(legacy[0]["deleted_by"])

    def test_late_report_over_http(self) -> None:
        draft = os.path.join(self.fx.handoff, "requests", "20261120-145825263-7ebaaa6dc0ba")
        report = os.path.join(draft, "RETURN_TO_DSH.md")
        os.remove(report)
        status, body = self.json_call("/api/handoffs/sync", "POST", {}, {"X-ProjectHub": "1"})
        self.assertEqual(status, 200)
        task = self.app.tasks.get_by_source(draft)
        status, body = self.json_call(
            f"/api/tasks/{task['task_id']}", "PATCH", {"status": "进行中"}, {"X-ProjectHub": "1"}
        )
        self.assertEqual(status, 200)

        _write(report, "# return\\n\\nReport-State: COMPLETE\\n")
        status, body = self.json_call("/api/handoffs/sync", "POST", {}, {"X-ProjectHub": "1"})
        self.assertEqual(status, 200)
        self.assertEqual(body["imported"], 0)
        status, detail = self.json_call(f"/api/tasks/{task['task_id']}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["task"]["status"], "进行中")
        self.assertEqual(detail["task"]["status_source"], "manual")
        self.assertTrue(detail["files"]["report"]["exists"])

        query = urllib.parse.urlencode({"path": detail["files"]["report"]["path"]})
        status, ctype, raw = self.call("/api/file?" + query)
        self.assertEqual(status, 200)
        self.assertIn("text/plain", ctype)
        self.assertIn("Report-State: COMPLETE", raw.decode("utf-8"))

    def test_file_access_is_restricted(self) -> None:
        query = urllib.parse.urlencode({"path": r"C:\Windows\win.ini"})
        status, _, raw = self.call("/api/file?" + query)
        self.assertEqual(status, 403)
        self.assertIn(b"forbidden_path", raw)

        git_config = os.path.join(self.fx.repo, ".git", "config")
        query = urllib.parse.urlencode({"path": git_config})
        status, _, raw = self.call("/api/file?" + query)
        self.assertEqual(status, 403)

        query = urllib.parse.urlencode({"path": os.path.join(self.fx.repo, "README.md")})
        status, _, raw = self.call("/api/file?" + query)
        self.assertEqual(status, 200)
        self.assertIn(b"fixture", raw)

    def test_unknown_route_and_bad_method(self) -> None:
        status, body = self.json_call("/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "not_found")
        status, body = self.json_call("/api/tasks", "PUT", {}, {"X-ProjectHub": "1"})
        self.assertEqual(status, 405)
        self.assertEqual(body["error"]["code"], "method_not_allowed")


class FocusArchiveBackupTests(BaseCase):
    """HUB-0010：定位请求、归档与任务备份。"""

    def setUp(self) -> None:
        super().setUp()
        self.app = self.fx.app()
        self.httpd = make_server("127.0.0.1", 0, self.fx.root)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def _task(self, title: str = "协作测试") -> dict:
        status, body = self.json_call("/api/tasks", "POST", {
            "project_id": "alpha", "title": title, "description": "d",
        }, {"X-ProjectHub": "1"})
        self.assertEqual(status, 201, body)
        return body["task"]

    def test_focus_request_dedup_claim_and_receipt(self) -> None:
        first = self.json_call("/api/focus", "POST", {
            "task_id": "AL-0001", "notification_id": "ntf-1", "url": "http://127.0.0.1:8765/#task=AL-0001",
        }, {"X-ProjectHub": "1"})[1]
        self.assertTrue(first["request_id"])
        self.assertFalse(first["focused"])
        second = self.json_call("/api/focus", "POST", {
            "task_id": "AL-0001", "notification_id": "ntf-1", "url": "http://127.0.0.1:8765/#task=AL-0001",
        }, {"X-ProjectHub": "1"})[1]
        self.assertEqual(second["request_id"], first["request_id"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(self.json_call("/api/focus/pending")[1]["pending"]), 1)
        claimed = self.json_call("/api/focus/claim", "POST", {"consumer": "tab-a"}, {"X-ProjectHub": "1"})[1]
        self.assertIsNone(self.json_call("/api/focus/claim", "POST", {"consumer": "tab-b"}, {"X-ProjectHub": "1"})[1]["request"])
        receipt = self.json_call("/api/focus/receipt", "POST", {
            "request_id": claimed["request"]["request_id"], "consumer": "tab-a", "shown": True,
        }, {"X-ProjectHub": "1"})[1]
        self.assertTrue(receipt["ok"])
        self.assertEqual(self.json_call("/api/focus/pending")[1]["pending"], [])

    def test_archive_hides_restores_and_rejects_in_progress(self) -> None:
        task = self._task("归档测试")
        archived = self.json_call(f"/api/tasks/{task['task_id']}/archive", "POST", {
            "expected_revision": task["revision"], "archived": True,
        }, {"X-ProjectHub": "1"})[1]["task"]
        self.assertTrue(archived["archived_at"])
        self.assertEqual(self.json_call("/api/tasks")[1]["tasks"], [])
        self.assertEqual(len(self.json_call("/api/tasks?archived=1")[1]["tasks"]), 1)
        restored = self.json_call(f"/api/tasks/{task['task_id']}/archive", "POST", {
            "expected_revision": archived["revision"], "archived": False,
        }, {"X-ProjectHub": "1"})[1]["task"]
        self.assertIsNone(restored["archived_at"])
        running = self.json_call(f"/api/tasks/{task['task_id']}", "PATCH", {"status": "进行中"}, {"X-ProjectHub": "1"})[1]["task"]
        status, body = self.json_call(f"/api/tasks/{task['task_id']}/archive", "POST", {
            "expected_revision": running["revision"], "archived": True,
        }, {"X-ProjectHub": "1"})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "task_in_progress")

    def test_bulk_archive_scope_matches_batch_delete(self) -> None:
        """批量归档沿用「清理已完成」的范围：全部项目中未归档、未删除的已完成任务。"""
        completed = self._task("批量归档-已完成")
        completed = self.json_call(
            f"/api/tasks/{completed['task_id']}", "PATCH",
            {
                "status": "已完成",
                "report_path": os.path.join(self.app.reports_dir, completed["task_id"], "r.md"),
            },
            {"X-ProjectHub": "1"},
        )[1]["task"]
        other_project = self.json_call(
            "/api/tasks", "POST",
            {"project_id": "alpha", "title": "批量归档-其他项目", "status": "已完成"},
            {"X-ProjectHub": "1"},
        )[1]["task"]
        running = self._task("批量归档-进行中")
        running = self.json_call(
            f"/api/tasks/{running['task_id']}", "PATCH", {"status": "进行中"}, {"X-ProjectHub": "1"}
        )[1]["task"]
        archived_already = self._task("批量归档-已归档")
        archived_already = self.json_call(
            f"/api/tasks/{archived_already['task_id']}", "PATCH", {"status": "已完成"}, {"X-ProjectHub": "1"}
        )[1]["task"]
        archived_already = self.json_call(
            f"/api/tasks/{archived_already['task_id']}/archive", "POST",
            {"archived": True, "expected_revision": archived_already["revision"]},
            {"X-ProjectHub": "1"},
        )[1]["task"]
        deleted = self._task("批量归档-已删除")
        self.json_call(
            f"/api/tasks/{deleted['task_id']}", "DELETE", None,
            {"X-ProjectHub": "1", "X-ProjectHub-Actor": "manual"},
        )

        queue = self.json_call(
            "/api/tasks?status=" + urllib.parse.quote("已完成") + "&limit=500"
        )[1]["tasks"]
        self.assertEqual({t["task_id"] for t in queue}, {completed["task_id"], other_project["task_id"]})
        for task in queue:
            status, body = self.json_call(
                f"/api/tasks/{task['task_id']}/archive", "POST",
                {"archived": True, "expected_revision": task["revision"]},
                {"X-ProjectHub": "1"},
            )
            self.assertEqual(status, 200, body)

        self.assertEqual(
            {t["task_id"] for t in self.json_call("/api/tasks")[1]["tasks"]},
            {running["task_id"]},
        )
        archived_rows = {
            t["task_id"]: t for t in self.json_call("/api/tasks?archived=1")[1]["tasks"]
        }
        self.assertEqual(
            set(archived_rows),
            {completed["task_id"], other_project["task_id"], archived_already["task_id"]},
        )
        restored = self.json_call(
            f"/api/tasks/{completed['task_id']}/archive", "POST",
            {"archived": False, "expected_revision": archived_rows[completed["task_id"]]["revision"]},
            {"X-ProjectHub": "1"},
        )[1]["task"]
        self.assertEqual(restored["task_id"], completed["task_id"])
        self.assertEqual(restored["status"], "已完成")
        self.assertEqual(restored["report_path"], completed["report_path"])
        self.assertIsNotNone(self.app.tasks.get(running["task_id"]))
        self.assertIsNone(self.app.tasks.get(deleted["task_id"]))

    def test_task_backup_restore_does_not_overwrite(self) -> None:
        task = self._task("备份测试")
        report = os.path.join(self.fx.root, "data", "reports", task["task_id"], "r.md")
        os.makedirs(os.path.dirname(report), exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            fh.write("# report" + chr(10))
        self.json_call(f"/api/tasks/{task['task_id']}", "PATCH", {"report_path": report}, {"X-ProjectHub": "1"})
        status, created = self.json_call(f"/api/tasks/{task['task_id']}/backup", "POST", {}, {"X-ProjectHub": "1"})
        self.assertEqual(status, 201, created)
        backup_id = created["backup"]["backup_id"]
        self.assertTrue(created["backup"]["report_sha256"])
        self.assertEqual(len(self.json_call("/api/task-backups")[1]["backups"]), 1)
        preview = self.json_call(f"/api/task-backups/{backup_id}/restore", "POST", {"confirm": False}, {"X-ProjectHub": "1"})[1]
        self.assertTrue(preview["preview"]["conflict"])
        restored = self.json_call(f"/api/task-backups/{backup_id}/restore", "POST", {"confirm": True}, {"X-ProjectHub": "1"})[1]
        self.assertNotEqual(restored["restored"]["task_id"], task["task_id"])
        self.assertTrue(os.path.isfile(restored["report_path"]))
        self.assertEqual(self.json_call(f"/api/tasks/{task['task_id']}")[1]["task"]["title"], "备份测试")


class ConditionalWriteTests(BaseCase):
    """F. 条件写入：版本前置、原子领取、幂等回交。"""

    def setUp(self) -> None:
        super().setUp()
        self.app = self.fx.app()
        self.httpd = make_server("127.0.0.1", 0, self.fx.root)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def _new_task(self, **kwargs):
        fields = {"project_id": "beta", "title": "条件写入任务"}
        fields.update(kwargs)
        return self.app.tasks.create(**fields)

    def _report_file(self, task_id: str, name: str = "op.md") -> str:
        path = os.path.join(self.app.reports_dir, task_id, name)
        _write(path, "# 报告\n\n- 结果：通过\n")
        return path

    def test_update_requires_matching_revision(self) -> None:
        task = self._new_task()
        self.assertEqual(task["revision"], 0)
        updated = self.app.tasks.update(task["task_id"], {"status": "进行中"}, expected_revision=0)
        self.assertEqual(updated["revision"], 1)
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.update(task["task_id"], {"status": "阻塞"}, expected_revision=0)
        self.assertEqual(ctx.exception.code, "version_conflict")
        self.assertEqual(ctx.exception.details["current_revision"], 1)
        patched = self.app.tasks.update(task["task_id"], {"status": "阻塞"}, expected_revision=1)
        self.assertEqual(patched["status"], "阻塞")
        self.assertEqual(patched["revision"], 2)

    def test_claim_is_atomic_and_idempotent(self) -> None:
        task = self._new_task()
        claimed, duplicate = self.app.tasks.claim(task["task_id"], 0, "claim-1")
        self.assertFalse(duplicate)
        self.assertEqual(claimed["status"], "进行中")
        self.assertEqual(claimed["assigned_agent"], "DSH")
        self.assertEqual(claimed["revision"], 1)
        again, duplicate = self.app.tasks.claim(task["task_id"], 0, "claim-1")
        self.assertTrue(duplicate)
        self.assertEqual(again["revision"], 1)
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.claim(task["task_id"], 5, "claim-2")
        self.assertEqual(ctx.exception.code, "already_claimed")
        fresh = self._new_task()
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.claim(fresh["task_id"], 5, "claim-fresh")
        self.assertEqual(ctx.exception.code, "version_conflict")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.claim(task["task_id"], 0, "claim-2")
        self.assertEqual(ctx.exception.code, "already_claimed")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.claim(task["task_id"], 0, "claim-3", agent="Codex")
        self.assertEqual(ctx.exception.code, "already_claimed")

    def test_claim_rejects_assignee_and_closed_state(self) -> None:
        task = self._new_task(assigned_agent="Codex")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.claim(task["task_id"], 0, "claim-1")
        self.assertEqual(ctx.exception.code, "not_assignable")
        done = self._new_task(status="已完成")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.claim(done["task_id"], 0, "claim-1")
        self.assertEqual(ctx.exception.code, "invalid_state")

    def test_registered_project_claim_follows_assignee(self) -> None:
        """已登记项目卡由卡片指派的执行者认领，未指派卡任一已启用执行者都可认领。"""
        codex_task = self._new_task(assigned_agent="Codex")
        claimed, duplicate = self.app.tasks.claim(
            codex_task["task_id"], 0, "claim-codex", agent="Codex"
        )
        self.assertFalse(duplicate)
        self.assertEqual(claimed["status"], "进行中")
        self.assertEqual(claimed["assigned_agent"], "Codex")
        report_file = self._report_file(codex_task["task_id"], "codex.md")
        reported, _ = self.app.tasks.report(
            codex_task["task_id"], "rep-codex", claimed["revision"], "Codex 阶段交付", report_file
        )
        self.assertIn("Codex 回交", reported["notes"])

        unassigned = self._new_task()
        claimed_unassigned, _ = self.app.tasks.claim(
            unassigned["task_id"], 0, "claim-codex-2", agent="Codex"
        )
        self.assertEqual(claimed_unassigned["assigned_agent"], "Codex")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.claim(self._new_task()["task_id"], 0, "claim-manual", agent="人工")
        self.assertEqual(ctx.exception.code, "not_assignable")

    def test_report_is_idempotent_and_appends(self) -> None:
        task = self._new_task()
        claimed, _ = self.app.tasks.claim(task["task_id"], 0, "claim-1")
        report_file = self._report_file(task["task_id"], "op-1.md")
        reported, duplicate = self.app.tasks.report(
            task["task_id"], "op-1", claimed["revision"], "完成初版", report_file, evidence=[report_file]
        )
        self.assertFalse(duplicate)
        self.assertEqual(reported["status"], "待审查")
        self.assertEqual(reported["report_path"], report_file)
        self.assertIn("完成初版", reported["notes"])
        self.assertEqual(reported["revision"], claimed["revision"] + 1)

        same, duplicate = self.app.tasks.report(
            task["task_id"], "op-1", claimed["revision"], "完成初版", report_file
        )
        self.assertTrue(duplicate)
        self.assertEqual(same["revision"], reported["revision"])

        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.report(task["task_id"], "op-2", claimed["revision"], "补充", report_file)
        self.assertEqual(ctx.exception.code, "version_conflict")

        second, duplicate = self.app.tasks.report(
            task["task_id"], "op-2", reported["revision"], "补充说明", report_file, note="追加"
        )
        self.assertFalse(duplicate)
        self.assertIn("完成初版", second["notes"])
        self.assertIn("补充说明", second["notes"])
        self.assertEqual(second["status"], "待审查")

    def test_report_same_operation_rejects_different_summary_or_changed_file(self) -> None:
        task = self._new_task()
        claimed, _ = self.app.tasks.claim(task["task_id"], 0, "claim-conflict")
        report_file = self._report_file(task["task_id"], "op-conflict.md")
        reported, duplicate = self.app.tasks.report(
            task["task_id"], "op-conflict", claimed["revision"], "第一版", report_file
        )
        self.assertFalse(duplicate)
        digest = hashlib.sha256(Path(report_file).read_bytes()).hexdigest()

        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.report(
                task["task_id"], "op-conflict", claimed["revision"], "第二版", report_file
            )
        self.assertEqual(ctx.exception.code, "report_operation_conflict")
        self.assertEqual(hashlib.sha256(Path(report_file).read_bytes()).hexdigest(), digest)

        _write(report_file, "# 报告\n\n- 结果：被改动\n")
        changed = hashlib.sha256(Path(report_file).read_bytes()).hexdigest()
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.report(
                task["task_id"], "op-conflict", claimed["revision"], "第一版", report_file
            )
        self.assertEqual(ctx.exception.code, "report_operation_conflict")
        self.assertNotEqual(changed, digest)
        self.assertEqual(self.app.tasks.get(task["task_id"])["revision"], reported["revision"])

    def test_report_rejects_closed_task(self) -> None:
        done = self._new_task(status="已完成")
        report_file = self._report_file(done["task_id"])
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.report(done["task_id"], "op-done", 0, "不能回交", report_file)
        self.assertEqual(ctx.exception.code, "invalid_state")

    def test_http_claim_and_report_contract(self) -> None:
        status, body = self.json_call(
            "/api/tasks", "POST", {"project_id": "beta", "title": "HTTP 条件写入"}, {"X-ProjectHub": "1"}
        )
        self.assertEqual(status, 201, body)
        task_id, revision = body["task"]["task_id"], body["task"]["revision"]

        status, body = self.json_call(
            f"/api/tasks/{task_id}/claim", "POST", {"expected_revision": revision + 5, "operation_id": "http-claim-1"}, {"X-ProjectHub": "1"}
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "version_conflict")

        status, body = self.json_call(
            f"/api/tasks/{task_id}/claim", "POST", {"expected_revision": revision, "operation_id": "http-claim-1"}, {"X-ProjectHub": "1"}
        )
        self.assertEqual(status, 200, body)
        self.assertFalse(body["duplicate"])
        revision = body["task"]["revision"]

        report_file = self._report_file(task_id, "http-op.md")
        payload = {
            "operation_id": "http-op-1",
            "expected_revision": revision,
            "summary": "HTTP 回交",
            "report_path": report_file,
            "evidence": [report_file],
        }
        status, body = self.json_call(f"/api/tasks/{task_id}/report", "POST", payload, {"X-ProjectHub": "1"})
        self.assertEqual(status, 200, body)
        self.assertFalse(body["duplicate"])
        self.assertEqual(body["task"]["status"], "待审查")
        self.assertEqual(body["task"]["revision"], revision + 1)

        status, body = self.json_call(f"/api/tasks/{task_id}/report", "POST", payload, {"X-ProjectHub": "1"})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["duplicate"])
        self.assertEqual(body["task"]["revision"], revision + 1)

        outside = os.path.join(self.tmp, "outside.md")
        _write(outside, "# outside\n")
        payload.update({"operation_id": "http-op-2", "expected_revision": revision + 1, "report_path": outside})
        status, body = self.json_call(f"/api/tasks/{task_id}/report", "POST", payload, {"X-ProjectHub": "1"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_report")

        query = urllib.parse.urlencode({"path": report_file})
        status, _, raw = self.call("/api/file?" + query)
        self.assertEqual(status, 200)
        self.assertIn("结果".encode("utf-8"), raw)



class TaskExperienceTests(BaseCase):
    """H. 授权删除、恢复、归档与项目最新任务。"""

    def setUp(self) -> None:
        super().setUp()
        self.app = self.fx.app()
        self.httpd = make_server("127.0.0.1", 0, self.fx.root)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def _new_task(self, **kwargs):
        fields = {"project_id": "beta", "title": "体验任务"}
        fields.update(kwargs)
        return self.app.tasks.create(**fields)

    def _approval(self, task, **overrides):
        approval = {
            "kind": "delete",
            "instance_id": self.app.instance_id,
            "project_id": task["project_id"],
            "task_id": task["task_id"],
            "title": task["title"],
            "revision": task["revision"],
        }
        approval.update(overrides)
        return approval

    def test_delete_is_disabled_by_default(self) -> None:
        task = self._new_task()
        status, body = self.json_call(
            f"/api/tasks/{task['task_id']}/delete", "POST",
            {"approval": self._approval(task), "operation_id": "del-1"},
            {"X-ProjectHub": "1"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "delete_disabled")
        self.assertEqual(self.app.tasks.get(task["task_id"])["status"], "待执行")

    def test_delete_requires_matching_binding_and_is_idempotent(self) -> None:
        self.app.pm.save_task_policy(allow_ai_delete=True)
        task = self._new_task()
        for field, value in (
            ("instance_id", "other-instance"),
            ("project_id", "alpha"),
            ("task_id", "BE-9999"),
            ("revision", 99),
        ):
            with self.assertRaises(TaskError) as ctx:
                self.app.tasks.delete_authorized(
                    task["task_id"], self._approval(task, **{field: value}), f"del-{field}", self.app.instance_id
                )
            self.assertIn(
                ctx.exception.code,
                ("instance_mismatch", "project_mismatch", "task_mismatch", "version_conflict"),
            )
        self.assertIsNotNone(self.app.tasks.get(task["task_id"]))

        deleted, duplicate = self.app.tasks.delete_authorized(
            task["task_id"], self._approval(task), "del-ok", self.app.instance_id
        )
        self.assertFalse(duplicate)
        self.assertEqual(deleted["revision"], task["revision"] + 1)
        self.assertEqual(deleted["deleted_by"], "AI")
        self.assertIsNone(self.app.tasks.get(task["task_id"]))
        self.assertEqual(self.app.tasks.list(deleted_only=True)[0]["task_id"], task["task_id"])

        again, duplicate = self.app.tasks.delete_authorized(
            task["task_id"], self._approval(task), "del-ok", self.app.instance_id
        )
        self.assertTrue(duplicate)
        self.assertEqual(again["revision"], deleted["revision"])

        restored = self.app.tasks.restore(task["task_id"])
        self.assertEqual(restored["status"], "待执行")
        self.assertIsNotNone(self.app.tasks.get(task["task_id"]))

    def test_latest_task_rule_ignores_edits_and_deleted_archived(self) -> None:
        a = self._new_task(title="A")
        b = self._new_task(title="B")
        c = self._new_task(title="C")
        self.assertEqual(self.app.tasks.latest("beta")["task_id"], c["task_id"])

        self.app.tasks.update(a["task_id"], {"title": "A2"}, expected_revision=0)
        self.assertEqual(self.app.tasks.latest("beta")["task_id"], c["task_id"])

        self.app.tasks.delete_authorized(c["task_id"], self._approval(c), "del-c", self.app.instance_id)
        self.assertEqual(self.app.tasks.latest("beta")["task_id"], b["task_id"])

        self.app.tasks.set_archived(b["task_id"], True, expected_revision=0)
        self.assertEqual(self.app.tasks.latest("beta")["task_id"], a["task_id"])

        self.app.tasks.set_archived(b["task_id"], False, expected_revision=1)
        self.assertEqual(self.app.tasks.latest("beta")["task_id"], b["task_id"])

    def test_latest_tiebreaks_on_creation_sequence_not_string(self) -> None:
        first = self._new_task(title="先创建")
        second = self._new_task(title="后创建")
        with self.app.db.connect() as conn:
            conn.execute("UPDATE tasks SET created_at = ? WHERE task_id IN (?, ?)",
                         ("2026-01-01 00:00:00", first["task_id"], second["task_id"]))
        self.assertEqual(self.app.tasks.latest("beta")["task_id"], second["task_id"])

    def test_deleted_only_query_and_archive_conflict(self) -> None:
        task = self._new_task()
        self.app.tasks.set_archived(task["task_id"], True, expected_revision=0)
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.set_archived(task["task_id"], False, expected_revision=0)
        self.assertEqual(ctx.exception.code, "version_conflict")
        status, body = self.json_call("/api/tasks?deleted_only=true")
        self.assertEqual(status, 200)
        self.assertEqual(body["tasks"], [])


class ApprovalContractTests(BaseCase):
    """HUB-0003：预览授权绑定领取与回交。"""

    def setUp(self) -> None:
        super().setUp()
        self.app = self.fx.app()
        self.report = os.path.join(self.fx.root, "approval-report.md")
        with open(self.report, "w", encoding="utf-8") as fh:
            fh.write("# 报告")

    def _task(self, **kwargs):
        fields = {"project_id": "beta", "title": "授权任务"}
        fields.update(kwargs)
        return self.app.tasks.create(**fields)

    def _approve(self, task, workspace=r"E:\ws", scope=None):
        return self.app.tasks.approve(
            task["task_id"],
            instance_id=self.app.instance_id,
            project_id=task["project_id"],
            workspace=workspace,
            git_root=workspace,
            revision=task["revision"],
            scope=scope or {"summary": "实现并测试"},
        )

    def test_approve_rejects_wrong_revision_and_project(self) -> None:
        task = self._task()
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.approve(task["task_id"], self.app.instance_id, task["project_id"],
                                   "E:\ws", "E:\ws", 99, {"summary": "x"})
        self.assertEqual(ctx.exception.code, "version_conflict")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.approve(task["task_id"], self.app.instance_id, "alpha",
                                   "E:\ws", "E:\ws", task["revision"], {"summary": "x"})
        self.assertEqual(ctx.exception.code, "project_mismatch")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.approve(task["task_id"], self.app.instance_id, task["project_id"],
                                   "E:\ws", "E:\ws", task["revision"], {})
        self.assertEqual(ctx.exception.code, "invalid_scope")

    def test_claim_binds_approval_workspace_and_revision_chain(self) -> None:
        task = self._task()
        approval = self._approve(task)
        claimed, duplicate = self.app.tasks.claim(
            task["task_id"], task["revision"], "claim-apr-1",
            approval_id=approval["approval_id"], workspace=r"E:\ws",
            instance_id=self.app.instance_id,
        )
        self.assertFalse(duplicate)
        self.assertEqual(claimed["status"], "进行中")
        stored = self.app.tasks.get_approval(approval["approval_id"])
        self.assertEqual(stored["claimed_revision"], claimed["revision"])

        again, duplicate = self.app.tasks.claim(
            task["task_id"], task["revision"], "claim-apr-1",
            approval_id=approval["approval_id"], workspace=r"E:\ws",
            instance_id=self.app.instance_id,
        )
        self.assertTrue(duplicate)
        self.assertEqual(again["revision"], claimed["revision"])

    def test_claim_rejects_wrong_workspace_and_instance(self) -> None:
        task = self._task()
        approval = self._approve(task)
        for kwargs, code in (
            ({"workspace": "E:\other"}, "workspace_mismatch"),
            ({"instance_id": "other"}, "instance_mismatch"),
            ({"approval_id": "apr-missing"}, "approval_invalid"),
        ):
            with self.assertRaises(TaskError) as ctx:
                self.app.tasks.claim(
                    task["task_id"], task["revision"], "claim-x",
                    approval_id=kwargs.get("approval_id", approval["approval_id"]),
                    workspace=kwargs.get("workspace", "E:\ws"),
                    instance_id=kwargs.get("instance_id", self.app.instance_id),
                )
            self.assertEqual(ctx.exception.code, code)

    def test_report_requires_claimed_approval_then_marks_used(self) -> None:
        task = self._task()
        approval = self._approve(task)
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.report(task["task_id"], "rep-x", task["revision"], "摘要", self.report,
                                  approval_id=approval["approval_id"], workspace=r"E:\ws",
                                  instance_id=self.app.instance_id)
        self.assertEqual(ctx.exception.code, "approval_unclaimed")

        claimed, _ = self.app.tasks.claim(
            task["task_id"], task["revision"], "claim-apr-2",
            approval_id=approval["approval_id"], workspace=r"E:\ws",
            instance_id=self.app.instance_id,
        )
        reported, duplicate = self.app.tasks.report(
            claimed["task_id"], "rep-ok", claimed["revision"], "摘要", self.report,
            approval_id=approval["approval_id"], workspace=r"E:\ws",
            instance_id=self.app.instance_id,
        )
        self.assertFalse(duplicate)
        self.assertEqual(reported["status"], "待审查")
        self.assertIsNotNone(self.app.tasks.get_approval(approval["approval_id"])["used_at"])

    def test_stale_approval_rejected_after_external_update(self) -> None:
        task = self._task()
        approval = self._approve(task)
        self.app.tasks.update(task["task_id"], {"notes": "外部修改"}, expected_revision=task["revision"])
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.claim(
                task["task_id"], task["revision"], "claim-stale",
                approval_id=approval["approval_id"], workspace=r"E:\ws",
                instance_id=self.app.instance_id,
            )
        self.assertIn(ctx.exception.code, ("version_conflict", "approval_stale"))

    def test_standard_tier_requires_checks(self) -> None:
        task = self._task()
        approval = self._approve(task, scope={"summary": "只有摘要"})
        claimed, _ = self.app.tasks.claim(
            task["task_id"], task["revision"], "claim-std",
            approval_id=approval["approval_id"], workspace=r"E:\ws",
            instance_id=self.app.instance_id,
        )
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.report(
                claimed["task_id"], "rep-std", claimed["revision"], "摘要", self.report,
                approval_id=approval["approval_id"], workspace=r"E:\ws",
                instance_id=self.app.instance_id, project_review_tier="standard",
            )
        self.assertEqual(ctx.exception.code, "review_requires_checks")

    def test_same_plan_passes_lightweight_but_not_standard(self) -> None:
        plan = ["python -m unittest discover -s tests"]
        for tier, expected in (("lightweight", "待审查"), ("standard", None)):
            with self.subTest(tier=tier):
                task = self._task()
                if tier == "lightweight":
                    reported, _ = self.app.tasks.report(
                        task["task_id"], f"rep-{tier}", task["revision"], "计划", self.report,
                        checks=plan, project_review_tier=tier,
                    )
                else:
                    with self.assertRaises(TaskError) as ctx:
                        self.app.tasks.report(
                            task["task_id"], f"rep-{tier}", task["revision"], "计划", self.report,
                            checks=plan, project_review_tier=tier,
                        )
                    self.assertEqual(ctx.exception.code, "review_requires_results")
                    self.assertIsNone(expected)

    def test_standard_tier_rejects_plan_and_skips(self) -> None:
        task = self._task()
        approval = self._approve(task, scope={"summary": "实现并测试",
                                              "tests": ["python -m unittest"]})
        claimed, _ = self.app.tasks.claim(
            task["task_id"], task["revision"], "claim-std-strict",
            approval_id=approval["approval_id"], workspace=r"E:\ws",
            instance_id=self.app.instance_id,
        )
        for bad in ("python -m unittest", "python -m unittest ->", "python -m unittest -> 未执行",
                    "pytest -> 跳过", "未验证（等待人工）", "pytest -> pending"):
            with self.subTest(check=bad):
                with self.assertRaises(TaskError) as ctx:
                    self.app.tasks.report(
                        claimed["task_id"], "rep-bad", claimed["revision"], "不合格", self.report,
                        checks=[bad], approval_id=approval["approval_id"], workspace=r"E:\ws",
                        instance_id=self.app.instance_id, project_review_tier="standard",
                    )
                self.assertEqual(ctx.exception.code, "review_requires_results")
        for good in ("python -m unittest -> OK", "pytest -> 3 passed", "npm test => exit 0", "检查 -> 通过"):
            with self.subTest(check=good):
                self.assertTrue(self.app.tasks._check_has_result(good))

    def test_standard_tier_requires_executed_results_not_only_plan(self) -> None:
        task = self._task()
        approval = self._approve(task, scope={"summary": "实现并测试",
                                              "tests": ["python -m unittest discover -s tests"]})
        claimed, _ = self.app.tasks.claim(
            task["task_id"], task["revision"], "claim-std-results",
            approval_id=approval["approval_id"], workspace=r"E:\ws",
            instance_id=self.app.instance_id,
        )
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.report(
                claimed["task_id"], "rep-std-plan", claimed["revision"], "只有计划", self.report,
                approval_id=approval["approval_id"], workspace=r"E:\ws",
                instance_id=self.app.instance_id, project_review_tier="standard",
            )
        self.assertEqual(ctx.exception.code, "review_requires_results")
        reported, _ = self.app.tasks.report(
            claimed["task_id"], "rep-std-run", claimed["revision"], "已执行", self.report,
            checks=["python -m unittest discover -s tests -> 82 tests OK"],
            approval_id=approval["approval_id"], workspace=r"E:\ws",
            instance_id=self.app.instance_id, project_review_tier="standard",
        )
        self.assertEqual(reported["status"], "待审查")
        self.assertIn("自验结果", reported["notes"])


class TaskReworkTests(BaseCase):
    """HUB-0021：退回返工的状态流转、返工内容与 operation_id 轮换。"""

    def setUp(self) -> None:
        super().setUp()
        self.app = self.fx.app()
        self.report = os.path.join(self.fx.root, "rework-report.md")
        with open(self.report, "w", encoding="utf-8") as fh:
            fh.write("# 报告\n")

    def _claimed_then_reviewed(self):
        task = self.app.tasks.create(project_id="beta", title="返工任务", description="原始说明")
        self.app.tasks.claim(task["task_id"], 0, "claim-round-1")
        reviewed, _ = self.app.tasks.report(
            task["task_id"], "report-round-1", 1, "第一轮完成", self.report
        )
        return reviewed

    def test_rework_requires_note_review_status_and_revision(self) -> None:
        task = self._claimed_then_reviewed()
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.rework(task["task_id"], "   ", task["revision"])
        self.assertEqual(ctx.exception.code, "missing_rework_note")
        draft = self.app.tasks.create(project_id="beta", title="进行中", status="进行中")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.rework(draft["task_id"], "问题", draft["revision"])
        self.assertEqual(ctx.exception.code, "invalid_state")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.rework(task["task_id"], "问题", task["revision"] + 5)
        self.assertEqual(ctx.exception.code, "version_conflict")

    def test_rework_saves_note_and_keeps_assignee_and_description(self) -> None:
        task = self._claimed_then_reviewed()
        note = "问题：导出无反馈；期望：先校验再提交；复验：提示与文件生成"
        updated = self.app.tasks.rework(task["task_id"], note, task["revision"])
        self.assertEqual(updated["status"], "需返工")
        self.assertEqual(updated["rework_note"], note)
        self.assertEqual(updated["revision"], task["revision"] + 1)
        self.assertEqual(updated["assigned_agent"], "DSH")
        self.assertEqual(updated["description"], "原始说明")
        self.assertEqual(updated["report_path"], task["report_path"])

    def test_reclaim_rejects_old_operation_and_report_moves_note_to_history(self) -> None:
        task = self._claimed_then_reviewed()
        note = "问题：缺少导出入口"
        self.app.tasks.rework(task["task_id"], note, task["revision"])

        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.claim(task["task_id"], task["revision"] + 1, "claim-round-1")
        self.assertEqual(ctx.exception.code, "operation_reused")

        claimed, duplicate = self.app.tasks.claim(task["task_id"], task["revision"] + 1, "claim-round-2")
        self.assertFalse(duplicate)
        self.assertEqual(claimed["status"], "进行中")
        self.assertEqual(claimed["rework_note"], note)

        reported, _ = self.app.tasks.report(
            claimed["task_id"], "report-round-2", claimed["revision"], "第二轮完成", self.report
        )
        self.assertEqual(reported["status"], "待审查")
        self.assertIsNone(reported["rework_note"])
        self.assertIn("返工内容（本轮已处理）", reported["notes"])
        self.assertIn(note, reported["notes"])
        self.assertEqual(reported["task_id"], task["task_id"])
        self.assertEqual(reported["description"], "原始说明")

    def test_rework_and_status_filter(self) -> None:
        task = self._claimed_then_reviewed()
        updated = self.app.tasks.rework(task["task_id"], "接口层返工", task["revision"])
        self.assertEqual(updated["status"], "需返工")
        listing = self.app.tasks.list(status="需返工")
        self.assertEqual([t["task_id"] for t in listing], [task["task_id"]])

    def test_rework_note_follows_new_round(self) -> None:
        task = self._claimed_then_reviewed()
        self.app.tasks.rework(task["task_id"], "第一轮问题", task["revision"])
        claimed, _ = self.app.tasks.claim(task["task_id"], task["revision"] + 1, "claim-round-2")
        reported, _ = self.app.tasks.report(claimed["task_id"], "report-round-2", claimed["revision"],
                                            "第二轮完成", self.report)
        self.assertIsNone(reported["rework_note"])
        second = self.app.tasks.rework(reported["task_id"], "第二轮新问题", reported["revision"])
        self.assertEqual(second["rework_note"], "第二轮新问题")
        self.assertIn("第一轮问题", second["notes"])


class ReworkEditTests(BaseCase):
    """HUB-0021 补充：用户可手动编辑当前返工要求。"""

    def setUp(self) -> None:
        super().setUp()
        self.app = self.fx.app()

    def _reworked(self):
        task = self.app.tasks.create(project_id="beta", title="返工编辑")
        self.app.tasks.update(task["task_id"], {"status": "待审查"}, expected_revision=0)
        return self.app.tasks.rework(task["task_id"], "原返工要求", 1)

    def test_edit_rework_note_requires_rework_state(self) -> None:
        task = self.app.tasks.create(project_id="beta", title="普通任务")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.update(task["task_id"], {"rework_note": "x"}, expected_revision=0)
        self.assertEqual(ctx.exception.code, "invalid_state")

    def test_edit_rework_note_updates_text_and_bumps_revision(self) -> None:
        task = self._reworked()
        updated = self.app.tasks.update(
            task["task_id"], {"rework_note": "  改成新的验收点  "}, expected_revision=task["revision"]
        )
        self.assertEqual(updated["rework_note"], "改成新的验收点")
        self.assertEqual(updated["status"], "需返工")
        self.assertEqual(updated["revision"], task["revision"] + 1)
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.update(task["task_id"], {"rework_note": "x"}, expected_revision=task["revision"])
        self.assertEqual(ctx.exception.code, "version_conflict")

    def test_edit_rework_note_rejects_blank(self) -> None:
        task = self._reworked()
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.update(task["task_id"], {"rework_note": "   "}, expected_revision=task["revision"])
        self.assertEqual(ctx.exception.code, "missing_rework_note")


class WebUiTests(unittest.TestCase):
    """Web 资源包含主题、帮助、首次使用与最近更新设置。"""

    def test_theme_help_and_recent_controls_are_wired(self) -> None:
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as fh:
            app = fh.read()
        with open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8") as fh:
            css = fh.read()
        for token in ("projecthub.theme", "dataset.theme", "theme-select", "help-dialog", "recent-count", "recent-project", "delete-completed-btn", "task-backups-btn", "backup-dialog", "view-settings", "security-mode", "require-scopes", "allow-desktop-notifications", 'aria-live="polite"', "github.com/ZEROYEANYI/AIProjectHub", "filter-agent", "agent-list", "agent-form"):
            self.assertIn(token, html)
        for token in ("任务已删除", 'deleted_by === "AI"', "删除来源未记录"):
            self.assertIn(token, app)
        self.assertIn('id="recent-count" type="number" min="1" max="99"', html)
        for token in ("prefers-color-scheme", "applyTheme", "loadHealth", "renderRecent", "recentPool", "loadRecent", "deleteCompletedTasks", "clampRecentCount", "RECENT_MAX = 99", "saveSecurityMode", "openBackups", "restoreBackup", "loadAgents", "renderAgentSettings", "agentBadge", "agentLabel", "人工交接"):
            self.assertIn(token, app)
        self.assertIn('class="status status-select s-', app)
        for token in ('html[data-theme="light"]', "@media (max-width: 480px)", ":focus-visible", "@media (prefers-reduced-motion: reduce)", ".agent-settings", ".badge.agent-manual"):
            self.assertIn(token, css)
        self.assertNotIn("E:\\", html)

    def test_agent_registry_controls_are_wired(self) -> None:
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as fh:
            app = fh.read()
        for token in ('id="filter-agent"', 'id="form-agent"', 'id="edit-agent"', 'id="agent-name"', 'id="agent-list"'):
            self.assertIn(token, html)
        for token in ("/api/agents", "data-agent-toggle", "data-agent-edit", "agent.mode === \"manual\"",
                      "includeDisabled: true", "fillAgentSelect"):
            self.assertIn(token, app)

    def test_comment_editor_supports_user_drafts_and_edit(self) -> None:
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as fh:
            app = fh.read()
        with open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8") as fh:
            css = fh.read()
        for token in ("renderCommentList", "COMMENT_DRAFTS", "data-edit-comment",
                      "data-save-comment", "comment_conflict", "expected_updated_at", "expected_version", "comment.version",
                      'author: "用户"', "用户（你）", "Agent · "):
            self.assertIn(token, app)
        for token in (".comment-author.user", ".comment-author.agent", ".comment-edit",
                      ".comment-actions"):
            self.assertIn(token, css)


class TaskRowActionTests(unittest.TestCase):
    """任务行：直接完成、10 秒撤回、默认排序与状态脉冲。"""

    def test_complete_undo_sort_and_pulse_are_wired(self) -> None:
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as fh:
            app = fh.read()
        with open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8") as fh:
            css = fh.read()
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        for token in (
            "completeTask", "undoTask", "UNDO_WINDOW_MS", "sortTasks", "applyPendingStatus",
            "expected_status", "data-complete-task", "data-undo-task", "pendingStatus",
            "STATUS_SORT_GROUP", "COMPLETABLE_STATUSES", "adjustOverviewTotals",
            "renderTaskSurfaces", "findAnyTask", 'data-complete-task="${escapeHtml(t.task_id)}"',
        ):
            self.assertIn(token, app)
        for token in ("status-pulse-progress", "status-pulse-review", ".btn-undo", "prefers-reduced-motion"):
            self.assertIn(token, css)
        self.assertIn('class="tactions"', app)
        self.assertIn("width:168px", html)

    def test_completed_rows_archive_and_batch_actions_are_wired(self) -> None:
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as fh:
            app = fh.read()
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        for token in (
            "archiveCompletedTasks", "archiveTaskFromRow", "applyArchiveChange",
            "data-archive-task", 'data-archive-task="${taskId}"',
            "归档已完成（${count}）", "范围：全部项目",
        ):
            self.assertIn(token, app)
        self.assertIn('id="archive-completed-btn"', html)
        # 批量删除必须声明手动来源，否则服务端会记成 AI 删除。
        start = app.index("async function deleteCompletedTasks")
        end = app.index("async function archiveTaskFromRow", start)
        self.assertIn('"X-ProjectHub-Actor": "manual"', app[start:end])

    def test_tray_has_stop_service_entry(self) -> None:
        with open(os.path.join(ROOT, "scripts", "tray.ps1"), encoding="utf-8") as fh:
            tray = fh.read()
        self.assertIn("停止本地服务", tray)
        self.assertIn("stop.ps1", tray)
        self.assertIn("stopChild", tray)


    def test_agent_filter_has_all_option_and_defaults_to_all(self) -> None:
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as fh:
            app = fh.read()
        self.assertIn('<select id="filter-agent"><option value="">全部</option></select>', html)
        self.assertIn("/app.js?v=20261227d", html)
        fill_start = app.index("function fillAgentSelect")
        fill_end = app.index("function populateAgentSelects", fill_start)
        fill = app[fill_start:fill_end]
        self.assertIn("const includeAll = Boolean(options.includeAll);", fill)
        self.assertIn('const allOption = includeAll ? ', fill)
        self.assertIn('<option value="">', fill)
        self.assertIn('options.allLabel || "全部"', fill)
        self.assertIn("sel.innerHTML = allOption + list.map", fill)
        self.assertIn("sel.value = includeAll ? current : (current || list[0]?.id || \"未指派\");", fill)
        pop_start = fill_end
        pop_end = app.index("function renderAgentSettings", pop_start)
        populate = app[pop_start:pop_end]
        self.assertIn('fillAgentSelect("filter-agent", { includeDisabled: true, includeAll: true, current: document.getElementById("filter-agent")?.value || "" });', populate)
        # 只有任务筛选带「全部」；新建/编辑任务的执行者选择器仍默认到具体执行者。
        self.assertNotIn("includeAll: true", populate.replace('fillAgentSelect("filter-agent", { includeDisabled: true, includeAll: true', ""))

    def test_semantic_palette_and_action_hierarchy_are_wired(self) -> None:
        with open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8") as fh:
            css = fh.read()
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as fh:
            app = fh.read()
        for token in ("/style.css?v=20261227a", 'class="stat stat-violet"', 'class="stat stat-cyan"', 'class="stat stat-accent"', 'class="stat stat-warn"', 'class="stat stat-ok"', 'id="complete-review-btn" class="btn btn-review"', 'id="delete-completed-btn" class="btn btn-danger"'):
            self.assertIn(token, html)
        # 总览最近更新与任务行两个入口都使用翠绿完成按钮；其他状态操作仍保持次级样式。
        self.assertEqual(app.count('class="btn btn-sm btn-success" data-complete-task='), 2)
        self.assertNotIn('btn-sm btn-ghost" data-complete-task', app)
        for token in ("--body-glow-2", "--body-glow-3", "--violet:", "--pink:", "--orange:", "--cyan:", ".stat-violet", ".stat-cyan", ".btn-primary {", "background: var(--btn-primary-bg)", "var(--btn-primary-shadow-hover)", ".btn-success {", ".btn-review {", ".btn-danger {", ".btn-undo {", 'html[data-theme="light"] .btn-success', 'html[data-theme="light"] .btn-review', 'html[data-theme="light"] .btn-undo', ".status.s-待规划", ".status.s-待执行", ".status.s-需返工", ".project-card::before", ".bulk-review-item:has(input:checked)"):
            self.assertIn(token, css)
        # 渐变按钮仍保留禁用态，键盘焦点和减少动态偏好不受影响。
        for token in (".btn:disabled, .btn:disabled:hover", ":focus-visible", "@media (prefers-reduced-motion: reduce)"):
            self.assertIn(token, css)

    def test_direct_completion_updates_one_row_and_keeps_undo_visible(self) -> None:
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as fh:
            app = fh.read()
        with open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8") as fh:
            css = fh.read()
        start = app.index("async function completeTask(taskId)")
        end = app.index("async function undoTask(taskId)", start)
        complete = app[start:end]
        self.assertIn("renderTaskSurfaces(taskId);", complete)
        self.assertIn("pending: true", complete)
        self.assertIn("ensureUndoTicker();", complete)
        self.assertIn("btn.disabled = false", complete)
        self.assertIn("rememberTaskListSignature();", complete)
        self.assertNotIn("renderTaskList", complete)
        self.assertNotIn("renderRecent", complete)
        self.assertNotIn("innerHTML", complete)
        self.assertNotIn("renderTaskSurfaces();", complete)
        self.assertIn("function patchAnyTask(taskId, changes)", app)
        self.assertIn("function taskListSignature(tasks, latest)", app)
        self.assertIn("const signature = taskListSignature(data.tasks, state.latestByProject);", app)
        self.assertIn("if (entry.pending) continue;", app)
        refresh = app[app.index("function refreshTaskRow(taskId)"):app.index("function adjustOverviewTotals", app.index("function refreshTaskRow(taskId)"))]
        self.assertIn("state.tasks = sortTasks(state.tasks);", refresh)
        self.assertIn("function positionTaskRow(row, taskId)", refresh)
        self.assertIn("body.insertBefore(row, following)", refresh)
        self.assertIn("updated_at: localTimestamp()", complete)
        self.assertIn("positionTaskRow(document.querySelector", complete)
        self.assertNotIn("renderTaskList", refresh)
        row = app[app.index("function taskRow(task)"):app.index("async function changeStatus", app.index("function taskRow(task)"))]
        self.assertIn("const undoActive = Boolean(undo && undoLeft > 0);", row)
        self.assertIn("undoActive", row)
        self.assertIn('data-undo-task=', row)
        self.assertIn(": canArchive", row)
        # 撤回窗口内不再同时渲染归档按钮，两个按钮的宽度落在既有操作列内，无需扩大或裁切。
        self.assertEqual(app.count('undo.pending ? " disabled" : ""'), 2)
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as fh:
            self.assertIn("width:168px", fh.read())
        self.assertIn(".btn:disabled, .btn:disabled:hover", css)

    def test_direct_complete_does_not_move_focus_or_scroll(self) -> None:
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as fh:
            app = fh.read()
        self.assertNotIn("focusUndoButton", app)
        start = app.index("async function completeTask")
        end = app.index("/* ---------- 批量标记完成待审查", start)
        complete = app[start:end]
        for forbidden in ("focusUndoButton", ".focus(", "scrollIntoView", "scrollTo("):
            self.assertNotIn(forbidden, complete)
        # 直接完成仍保留乐观状态、条件写入和 10 秒逐项撤回。
        for required in ("state.pendingStatus.set", "expected_status: before.status", "state.undo.set", "ensureUndoTicker", "renderTaskSurfaces"):
            self.assertIn(required, complete)

    def test_bulk_complete_review_allows_keeping_specific_tasks(self) -> None:
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as fh:
            app = fh.read()
        with open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8") as fh:
            css = fh.read()
        for token in ('id="complete-review-btn"', "全部完成待审查（0）", 'id="complete-review-dialog"', 'id="complete-review-all"', 'id="complete-review-none"', 'id="complete-review-list"', 'id="complete-review-summary"', 'id="complete-review-submit"', "取消勾选即可把对应任务保留", "全部保留"):
            self.assertIn(token, html)
        for token in ("openCompleteReviewDialog", "completeSelectedReviewTasks", "fetchAllReviewTasks", "selectedReviewIds", "updateBulkReviewControls", "setAllReviewChoices", "data-review-complete", "全部完成待审查（", "reviewCount", "正在标记完成…", "已勾选 ", "将标记完成，保留 "):
            self.assertIn(token, app)
        start = app.index("async function fetchAllReviewTasks")
        end = app.index("/* ---------- 任务详情", start)
        bulk = app[start:end]
        for required in ('encodeURIComponent("待审查")', "limit=500&offset=", "data-review-complete=", "checked aria-label=", 'status: "已完成"', "expected_revision: task.revision", 'expected_status: "待审查"', "adjustOverviewTotals", "UNDO_WINDOW_MS", "failed.push"):
            self.assertIn(required, bulk)
        for token in (".bulk-review-list", ".bulk-review-item", ".bulk-review-toolbar", ".bulk-review-title", ".bulk-review-meta"):
            self.assertIn(token, css)

    def test_tray_auto_starts_service_and_exposes_autostart_option(self) -> None:
        with open(os.path.join(ROOT, "scripts", "tray.ps1"), encoding="utf-8-sig") as fh:
            tray = fh.read()
        with open(os.path.join(ROOT, "scripts", "autostart.ps1"), encoding="utf-8-sig") as fh:
            autostart = fh.read()
        with open(os.path.join(ROOT, "scripts", "create-shortcut.ps1"), encoding="utf-8-sig") as fh:
            shortcut = fh.read()
        for token in ("[switch]$NoAutoStart", "autostart.ps1", "开机自启", "if (!$NoAutoStart) { Use-Hub -StartOnly }", "$autoStartItem.Add_Click", "autoStart = $autoStartItem.Checked"):
            self.assertIn(token, tray)
        for token in ('"ProjectHub Tray.lnk"', 'GetFolderPath("Startup")', '[ValidateSet("status", "enable", "disable")]', '"enable"', '"disable"', "-STA -File", "GetFullPath", "登录 Windows 后自动启动 ProjectHub 托盘与本地服务"):
            self.assertIn(token, autostart)
        self.assertIn("启动 ProjectHub 托盘并自动启动本地服务", shortcut)


class SecurityTests(unittest.TestCase):
    """E. 安全：只读 Git 命令、默认回环、不启动 Agent。"""

    def test_git_reader_uses_readonly_commands_only(self) -> None:
        path = os.path.join(ROOT, "src", "git_reader.py")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        for forbidden in ("checkout", "reset", "clean", "pull", "push", "commit", "stash", "merge", "rebase"):
            self.assertNotIn(f'"{forbidden}"', text, f"git_reader 不应执行 {forbidden}")

    def test_server_defaults_to_loopback(self) -> None:
        with open(os.path.join(ROOT, "src", "server.py"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("LOOPBACK_HOSTS", text)
        self.assertIn("allow_remote", text)
        self.assertIn('"127.0.0.1"', text)

    def test_no_agent_or_network_process_spawn(self) -> None:
        for folder in ("src",):
            for base, _, files in os.walk(os.path.join(ROOT, folder)):
                for name in files:
                    if not name.endswith(".py"):
                        continue
                    with open(os.path.join(base, name), encoding="utf-8") as fh:
                        text = fh.read()
                    # 唯一的子进程调用是本地 Windows 通知（Toast），不是 Agent/网络。
                    if "subprocess.Popen" in text:
                        start = text.find("def _show_desktop_toast")
                        end = text.find("\ndef ", start + 1) if start >= 0 else -1
                        body = text[start:end if end > 0 else len(text)] if start >= 0 else ""
                        self.assertNotIn("subprocess.Popen", text.replace(body, ""))
                    self.assertNotIn("os.system", text)
                    self.assertNotIn("urllib.request", text)


class DeliveryModeTests(BaseCase):
    """轻量/正式交付：复用 review_tier，新单可选，旧单继续继承项目默认。"""

    def setUp(self) -> None:
        super().setUp()
        self.fx.config["projects"][1]["review_tier"] = "standard"
        self.fx.write_config(self.fx.config)
        self.app = self.fx.app()
        self.httpd = make_server("127.0.0.1", 0, self.fx.root)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.write_headers = {"X-ProjectHub": "1"}

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def _create(self, project_id: str, title: str, **extra):
        body = {"project_id": project_id, "title": title}
        body.update(extra)
        return self.json_call("/api/tasks", "POST", body, self.write_headers)

    def test_create_accepts_optional_modes_and_legacy_inherits_project_default(self) -> None:
        status, legacy = self._create("beta", "旧行为：继承项目正式默认")
        self.assertEqual(status, 201, legacy)
        task = legacy["task"]
        self.assertIsNone(task["review_tier"])
        self.assertEqual(task["delivery_mode"], "standard")
        self.assertEqual(task["delivery_label"], "正式")

        status, light = self._create("beta", "轻量小修", review_tier="lightweight")
        self.assertEqual(status, 201, light)
        self.assertEqual(light["task"]["review_tier"], "lightweight")
        self.assertEqual(light["task"]["delivery_mode"], "lightweight")
        self.assertEqual(light["task"]["delivery_label"], "轻量")

        for raw in ("formal", "正式"):
            with self.subTest(mode=raw):
                status, formal = self._create("alpha", "正式交付 " + raw, delivery_mode=raw)
                self.assertEqual(status, 201, formal)
                self.assertEqual(formal["task"]["review_tier"], "standard")
                self.assertEqual(formal["task"]["delivery_mode"], "standard")
                self.assertEqual(formal["task"]["delivery_label"], "正式")

        status, invalid = self._create("alpha", "非法模式", review_tier="复杂工作流")
        self.assertEqual(status, 400, invalid)
        self.assertEqual(invalid["error"]["code"], "invalid_review_tier")

        status, projects = self.json_call("/api/projects")
        self.assertEqual(status, 200)
        by_id = {item["id"]: item for item in projects["projects"]}
        self.assertEqual(by_id["beta"]["review_tier"], "standard")
        self.assertEqual(by_id["alpha"]["review_tier"], "lightweight")

    def test_patch_delivery_mode_keeps_revision_conditional(self) -> None:
        status, created = self._create("alpha", "改交付模式")
        self.assertEqual(status, 201)
        task = created["task"]
        status, patched = self.json_call(
            f"/api/tasks/{task['task_id']}", "PATCH",
            {"delivery_mode": "正式", "expected_revision": task["revision"]}, self.write_headers,
        )
        self.assertEqual(status, 200, patched)
        self.assertEqual(patched["task"]["review_tier"], "standard")
        self.assertEqual(patched["task"]["delivery_mode"], "standard")
        status, stale = self.json_call(
            f"/api/tasks/{task['task_id']}", "PATCH",
            {"delivery_mode": "lightweight", "expected_revision": task["revision"]}, self.write_headers,
        )
        self.assertEqual(status, 409, stale)
        status, latest = self.json_call(f"/api/tasks/{task['task_id']}")
        self.assertEqual(latest["task"]["review_tier"], "standard")

    def test_formal_delivery_enforcement_and_lightweight_override(self) -> None:
        report = os.path.join(self.fx.root, "delivery-report.md")
        _write(report, "# 交付\n")
        formal = self.app.tasks.create(project_id="alpha", title="正式关键逻辑", review_tier="正式")
        claimed, _ = self.app.tasks.claim(formal["task_id"], formal["revision"], "claim-formal")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.report(claimed["task_id"], "rep-formal-0", claimed["revision"], "先写代码", report)
        self.assertEqual(ctx.exception.code, "review_requires_results")
        reported, _ = self.app.tasks.report(
            claimed["task_id"], "rep-formal-1", claimed["revision"], "已实现并测试", report,
            checks=["pytest -q -> 8 passed"], evidence=[],
        )
        self.assertEqual(reported["status"], "待审查")
        self.assertEqual(reported["delivery_mode"], "standard")

        lightweight = self.app.tasks.create(project_id="beta", title="正式项目里的轻量文案", review_tier="轻量")
        claimed, _ = self.app.tasks.claim(lightweight["task_id"], lightweight["revision"], "claim-light")
        reported, _ = self.app.tasks.report(
            claimed["task_id"], "rep-light-1", claimed["revision"], "文案已更新", report,
            project_review_tier="standard",
        )
        self.assertEqual(reported["status"], "待审查")
        self.assertEqual(reported["delivery_mode"], "lightweight")

        legacy = self.app.tasks.create(project_id="beta", title="旧任务仍继承正式")
        self.assertIsNone(legacy["review_tier"])
        self.assertEqual(legacy["delivery_mode"], "standard")
        claimed, _ = self.app.tasks.claim(legacy["task_id"], legacy["revision"], "claim-legacy")
        with self.assertRaises(TaskError) as ctx:
            self.app.tasks.report(
                claimed["task_id"], "rep-legacy-0", claimed["revision"], "旧任务只有摘要", report,
                project_review_tier="standard",
            )
        self.assertEqual(ctx.exception.code, "review_requires_results")

    def test_creation_ui_exposes_two_delivery_modes_and_detail_label(self) -> None:
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as fh:
            app = fh.read()
        for token in ('id="form-delivery"', 'value="lightweight"', 'value="standard"', "轻量", "正式"):
            self.assertIn(token, html)
        for token in ("deliveryLabel", "syncDeliveryDefault", "review_tier: document.getElementById(\"form-delivery\").value", "form-delivery", "交付模式"):
            self.assertIn(token, app)


if __name__ == "__main__":
    unittest.main(verbosity=2)
