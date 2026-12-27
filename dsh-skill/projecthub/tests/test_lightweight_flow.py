"""start / finish 轻量交付客户端测试（隔离假 Hub，不触碰真实数据）。"""

from __future__ import annotations

import os
import socket
import unittest

from test_projecthub_client import ClientTestBase, pc


class LightFlowTests(ClientTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.make_repo("alpha")
        self.hub.projects.clear()
        self.hub.projects.append({
            "id": "alpha", "root": self.tmp, "repos": [{"id": "main", "path": self.repo}],
            "review_tier": "lightweight",
        })
        self.task = self.add_task()

    def start(self, *extra: str, task_id: str = "AL-0001", cwd: str | None = None):
        return self.run_cli("start", task_id, "--cwd", cwd or self.repo, *extra)

    def finish(self, *extra: str, task_id: str = "AL-0001", cwd: str | None = None):
        return self.run_cli("finish", task_id, "--cwd", cwd or self.repo, *extra)

    def test_lightweight_start_then_finish_is_two_calls_and_never_done(self) -> None:
        code, out, err = self.start()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.hub.claims, 1)
        self.assertEqual(self.hub.tasks["AL-0001"]["status"], "进行中")
        self.assertEqual(self.hub.tasks["AL-0001"]["assigned_agent"], "DSH")
        for token in ("AL-0001", "进行中", "轻量", "实现条件写入", "并发不覆盖", self.repo, "报告目录"):
            self.assertIn(token, out)
        self.assertNotIn("refresh", out.lower())

        code, out, err = self.finish(
            "--summary", "修正并发保护",
            "--changed-file", "src/a.py",
            "--check", "python -m unittest -> 2 passed",
            "--unverified", "未做 Windows 实机",
        )
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.hub.reports, 1)
        task = self.hub.tasks["AL-0001"]
        self.assertEqual(task["status"], "待审查")
        self.assertEqual(task["revision"], 2)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("AL-0001", lines[0])
        self.assertIn("待审查", lines[0])
        self.assertEqual(lines[1], "报告：" + task["report_path"])
        self.assertEqual(self.hub.last_report_body["checks"], ["python -m unittest -> 2 passed"])
        with open(task["report_path"], encoding="utf-8") as handle:
            report = handle.read()
        for token in ("交付摘要", "轻量", "修正并发保护", "src/a.py", "2 passed", "未做 Windows 实机"):
            self.assertIn(token, report)
        self.assertNotIn("已完成", out)

    def test_finish_before_start_is_refused(self) -> None:
        code, out, err = self.finish("--summary", "未开始")
        self.assertEqual(code, 3)
        self.assertIn("尚未", err)
        self.assertEqual(self.hub.reports, 0)
        self.assertEqual(self.hub.tasks["AL-0001"]["status"], "待执行")

    def test_no_project_task_claim_and_finish(self) -> None:
        self.add_task("NP-0001", project="", title="无项目小修")
        code, out, err = self.start(task_id="NP-0001")
        self.assertEqual(code, 0, out + err)
        self.assertIn("无项目", out)
        self.assertEqual(self.hub.tasks["NP-0001"]["assigned_agent"], "DSH")
        code, out, err = self.finish("--summary", "无项目文案已改", task_id="NP-0001")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.hub.tasks["NP-0001"]["status"], "待审查")
        self.assertEqual(self.hub.reports, 1)

    def test_unassigned_can_be_claimed_but_assigned_executor_must_match(self) -> None:
        self.hub.tasks["AL-0001"].update(assigned_agent="MiniMax")
        code, _, err = self.start()
        self.assertEqual(code, 3)
        self.assertIn("MiniMax", err)
        self.assertEqual(self.hub.claims, 0)
        code, out, err = self.start("--agent", "MiniMax")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.hub.tasks["AL-0001"]["assigned_agent"], "MiniMax")
        self.assertEqual(self.hub.tasks["AL-0001"]["claim_operation_id"][:6], "claim-")
        self.assertEqual(self.hub.claims, 1)

    def test_repeated_start_and_finish_are_idempotent_without_new_writes(self) -> None:
        code, first, err = self.start()
        self.assertEqual(code, 0, first + err)
        first_op = self.hub.tasks["AL-0001"]["claim_operation_id"]
        code, second, err = self.start()
        self.assertEqual(code, 0, second + err)
        self.assertEqual(self.hub.claims, 1)
        self.assertEqual(self.hub.tasks["AL-0001"]["revision"], 1)
        self.assertEqual(self.hub.tasks["AL-0001"]["claim_operation_id"], first_op)
        args = ("--summary", "完成初版", "--check", "pytest -q -> 3 passed")
        code, first, err = self.finish(*args)
        self.assertEqual(code, 0, first + err)
        code, second, err = self.finish(*args)
        self.assertEqual(code, 0, second + err)
        self.assertEqual(first, second)
        self.assertEqual(self.hub.reports, 1)
        self.assertEqual(self.hub.tasks["AL-0001"]["revision"], 2)
        code, _, err = self.finish("--summary", "改写摘要")
        self.assertEqual(code, 3)
        self.assertIn("待审查", err)
        self.assertEqual(self.hub.reports, 1)

    def test_dropped_claim_and_report_responses_are_read_back_without_duplicate_writes(self) -> None:
        self.hub.drop_claim_response = True
        code, out, err = self.start()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.hub.claims, 1)
        self.assertEqual(self.hub.tasks["AL-0001"]["status"], "进行中")
        self.hub.drop_report_response = True
        args = ("--summary", "响应丢失后读回", "--check", "pytest -q -> 1 passed")
        code, out, err = self.finish(*args)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.hub.reports, 1)
        self.assertEqual(self.hub.tasks["AL-0001"]["status"], "待审查")
        self.assertEqual(self.hub.tasks["AL-0001"]["revision"], 2)
        code, again, err = self.finish(*args)
        self.assertEqual(code, 0, again + err)
        self.assertEqual(self.hub.reports, 1)
        self.assertEqual(self.hub.tasks["AL-0001"]["revision"], 2)

    def test_unreachable_service_is_reported_concisely(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            dead_port = probe.getsockname()[1]
        code, _, err = self.run_cli(
            "--endpoint", f"http://127.0.0.1:{dead_port}", "start", "AL-0001", "--cwd", self.repo,
        )
        self.assertEqual(code, 4)
        self.assertIn("无法连接", err)
        self.assertIn("提示", err)
        self.assertEqual(self.hub.claims, 0)

    def test_unconfirmed_writes_retry_with_same_id_and_do_not_duplicate(self) -> None:
        self.hub.abort_claim_before_write = True
        code, _, err = self.start()
        self.assertEqual(code, 4)
        self.assertIn("未确认", err)
        self.assertEqual(self.hub.claims, 0)
        self.assertEqual(self.hub.tasks["AL-0001"]["status"], "待执行")
        code, out, err = self.start()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.hub.claims, 1)
        self.assertEqual(self.hub.tasks["AL-0001"]["revision"], 1)
        args = ("--summary", "确认后重试", "--check", "pytest -q -> 2 passed")
        self.hub.abort_report_before_write = True
        code, _, err = self.finish(*args)
        self.assertEqual(code, 4)
        self.assertIn("未确认", err)
        self.assertEqual(self.hub.reports, 0)
        self.assertEqual(self.hub.tasks["AL-0001"]["status"], "进行中")
        self.assertEqual(self.hub.tasks["AL-0001"]["revision"], 1)
        code, _, err = self.finish("--summary", "改摘要")
        self.assertEqual(code, 1)
        self.assertIn("不能更改", err)
        self.assertEqual(self.hub.reports, 0)
        code, out, err = self.finish(*args)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.hub.reports, 1)
        self.assertEqual(self.hub.tasks["AL-0001"]["status"], "待审查")
        self.assertEqual(self.hub.tasks["AL-0001"]["revision"], 2)
        self.assertEqual(len(self.hub.report_bodies), 1)
        code, again, err = self.finish(*args)
        self.assertEqual(code, 0, again + err)
        self.assertEqual(self.hub.reports, 1)

    def test_other_client_claim_and_revision_conflict_do_not_take_over(self) -> None:
        code, out, err = self.start()
        self.assertEqual(code, 0, out + err)
        other = os.path.join(self.tmp, "other-session")
        os.makedirs(other)
        code, _, err = self.start(cwd=other)
        self.assertEqual(code, 3)
        self.assertIn("已由 DSH 领取", err)
        self.assertEqual(self.hub.claims, 1)
        self.add_task("AL-0002", title="版本竞争")
        self.hub.force_conflict = True
        code, _, err = self.run_cli("start", "AL-0002", "--cwd", self.repo)
        self.assertEqual(code, 3)
        self.assertIn("revision 已变化", err)
        self.assertEqual(self.hub.tasks["AL-0002"]["status"], "待执行")
        self.hub.force_conflict = False
        code, out, err = self.run_cli("start", "AL-0002", "--cwd", self.repo)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.hub.tasks["AL-0002"]["status"], "进行中")

    def test_formal_delivery_requires_real_check_results_and_detailed_report(self) -> None:
        self.hub.tasks["AL-0001"]["review_tier"] = "standard"
        evidence = os.path.join(self.tmp, "evidence.txt")
        with open(evidence, "w", encoding="utf-8") as handle:
            handle.write("capture ok\n")
        code, out, err = self.start()
        self.assertEqual(code, 0, out + err)
        self.assertIn("正式", out)
        code, _, err = self.finish("--summary", "正式交付")
        self.assertEqual(code, 1)
        self.assertIn("正式交付", err)
        self.assertEqual(self.hub.reports, 0)
        for bad in ("python -m unittest", "pytest -> 跳过", "pytest -> 未执行"):
            with self.subTest(check=bad):
                code, _, err = self.finish("--summary", "正式交付", "--check", bad)
                self.assertEqual(code, 1)
                self.assertIn("实际执行结果", err)
                self.assertEqual(self.hub.reports, 0)
        code, out, err = self.finish(
            "--summary", "正式交付", "--changed-file", "src/a.py",
            "--check", "python -m unittest -> 12 passed",
            "--unverified", "未做性能压测",
            "--evidence", evidence, "--risk", "仅本机验证",
        )
        self.assertEqual(code, 0, out + err)
        task = self.hub.tasks["AL-0001"]
        self.assertEqual(task["status"], "待审查")
        with open(task["report_path"], encoding="utf-8") as handle:
            report = handle.read()
        for token in ("交付报告", "正式", "摘要", "改动文件", "检查结果", "未验证项", "证据", "剩余风险", "12 passed", "未做性能压测", "仅本机验证"):
            self.assertIn(token, report)

    def test_legacy_task_inherits_project_default_and_explicit_lightweight_overrides(self) -> None:
        self.hub.projects[0]["review_tier"] = "standard"
        code, out, err = self.start()
        self.assertEqual(code, 0, out + err)
        self.assertIn("正式", out)
        code, _, err = self.finish("--summary", "继承正式")
        self.assertEqual(code, 1)
        self.assertIn("正式交付", err)
        self.assertEqual(self.hub.reports, 0)

        self.add_task("AL-0002", title="文案小修", review_tier="lightweight")
        code, out, err = self.start(task_id="AL-0002")
        self.assertEqual(code, 0, out + err)
        self.assertIn("轻量", out)
        code, out, err = self.finish("--summary", "文案已改", task_id="AL-0002")
        self.assertEqual(code, 0, out + err)
        with open(self.hub.tasks["AL-0002"]["report_path"], encoding="utf-8") as handle:
            report = handle.read()
        self.assertIn("交付摘要", report)
        self.assertNotIn("剩余风险", report)

    def test_unrun_checks_are_unverified_not_passed(self) -> None:
        code, out, err = self.start()
        self.assertEqual(code, 0, out + err)
        for bad in ("pytest -q", "pytest -q -> 跳过", "未验证（等待人工）"):
            with self.subTest(check=bad):
                code, _, err = self.finish("--summary", "仅写文案", "--check", bad)
                self.assertEqual(code, 1)
                self.assertIn("未运行", err)
                self.assertEqual(self.hub.reports, 0)
        code, out, err = self.finish(
            "--summary", "仅写文案", "--unverified", "pytest -q 未运行",
        )
        self.assertEqual(code, 0, out + err)
        with open(self.hub.tasks["AL-0001"]["report_path"], encoding="utf-8") as handle:
            report = handle.read()
        self.assertIn("## 未验证项", report)
        self.assertIn("pytest -q 未运行", report)
        self.assertNotIn("## 验证", report)

    def test_rework_reclaims_with_new_operation_and_resubmits_same_card_preserving_history(self) -> None:
        code, out, err = self.start()
        self.assertEqual(code, 0, out + err)
        first_op = self.hub.tasks["AL-0001"]["claim_operation_id"]
        code, out, err = self.finish("--summary", "第一轮完成")
        self.assertEqual(code, 0, out + err)
        first_report = self.hub.tasks["AL-0001"]["report_path"]
        self.hub.tasks["AL-0001"].update(status="需返工", rework_note="补边界测试", revision=3)
        code, out, err = self.start()
        self.assertEqual(code, 0, out + err)
        self.assertIn("补边界测试", out)
        second_op = self.hub.tasks["AL-0001"]["claim_operation_id"]
        self.assertNotEqual(first_op, second_op)
        self.assertEqual(self.hub.tasks["AL-0001"]["status"], "进行中")
        self.assertEqual(self.hub.tasks["AL-0001"]["revision"], 4)
        self.assertEqual(self.hub.claims, 2)
        code, out, err = self.finish(
            "--summary", "第二轮补测试", "--check", "pytest -q -> 4 passed",
        )
        self.assertEqual(code, 0, out + err)
        task = self.hub.tasks["AL-0001"]
        self.assertEqual(task["status"], "待审查")
        self.assertEqual(task["revision"], 5)
        self.assertNotEqual(task["report_path"], first_report)
        self.assertTrue(os.path.exists(first_report))
        self.assertEqual(task["report_operation_id"][:7], "finish-")
        self.assertNotEqual(task["report_operation_id"], first_op)
        self.assertIn("第一轮完成", task["notes"])
        self.assertIn("第二轮补测试", task["notes"])
        with open(task["report_path"], encoding="utf-8") as handle:
            self.assertIn("第二轮补测试", handle.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)
