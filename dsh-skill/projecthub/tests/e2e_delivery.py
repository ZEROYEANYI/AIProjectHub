"""隔离真实 Hub 的轻量交付验收：start -> 实际工作 -> finish。

用法（仓库根目录）：
    python dsh-skill/projecthub/tests/e2e_delivery.py

临时目录内复制当前 src/web、启动自定义端口的真实 Hub，客户端幂等记录也落在
临时 LOCALAPPDATA；不读写正式数据库，不连接 8765，退出时终止临时服务。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve()
HUB_ROOT = HERE.parents[3]
CLIENT = HERE.parents[1] / "scripts" / "projecthub_client.py"
PASSED: list[str] = []


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def check(name: str, condition: bool, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} 失败：{detail}")
    PASSED.append(name)
    print(f"PASS  {name}")


def run_cli(*argv: str, cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
    proc = subprocess.run(
        [sys.executable, str(CLIENT), *argv],
        cwd=str(cwd), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="projecthub-delivery-e2e-"))
    hub = tmp / "hub"
    proj = tmp / "proj"
    data = tmp / "data"
    endpoint_record = tmp / "endpoint.json"
    server = None
    port = _free_port()
    base = f"http://127.0.0.1:{port}"

    def http(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if raw is not None:
            headers.update({"Content-Type": "application/json; charset=utf-8", "X-ProjectHub": "1"})
        request = urllib.request.Request(base + path, data=raw, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8") or "{}")
            finally:
                exc.close()

    def task_now(task_id: str) -> dict:
        status, body = http("GET", f"/api/tasks/{task_id}")
        if status != 200:
            raise AssertionError(f"读取 {task_id} 失败：{status} {body}")
        return body["task"]

    def create(title: str, **extra) -> tuple[int, dict]:
        payload = {"project_id": "demo", "title": title, "description": "目标：交付验收\n\n验收：\n- 结果真实\n- 不越权"}
        payload.update(extra)
        return http("POST", "/api/tasks", payload)

    try:
        shutil.copytree(HUB_ROOT / "src", hub / "src")
        shutil.copytree(HUB_ROOT / "web", hub / "web")
        proj.mkdir(parents=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=proj, check=True, capture_output=True)
        subprocess.run(["git", "-C", str(proj), "config", "user.email", "test@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(proj), "config", "user.name", "ProjectHub Test"], check=True, capture_output=True)
        (proj / "README.md").write_text("# demo\n", encoding="utf-8")
        (proj / "build.log").write_text("build ok\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(proj), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)
        data.mkdir(parents=True)
        config = {
            "server": {"host": "127.0.0.1", "port": port, "allow_remote": False},
            "database": str(data / "hub.db"),
            "log_dir": str(tmp / "logs"),
            "projects": [{
                "id": "demo", "name": "Demo", "code_prefix": "DEMO", "root": str(proj),
                "repos": [], "review_tier": "standard",
            }],
        }
        config_path = tmp / "config.json"
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        env_server = dict(os.environ)
        env_server["PROJECTHUB_ENDPOINT"] = str(endpoint_record)
        env_server["LOCALAPPDATA"] = str(tmp / "localappdata")
        log = open(tmp / "hub.log", "w", encoding="utf-8")
        server = subprocess.Popen(
            [sys.executable, str(hub / "src" / "server.py"), "--config", str(config_path), "--port", str(port)],
            cwd=str(hub), env=env_server, stdout=log, stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 20
        health = None
        while time.time() < deadline:
            try:
                status, payload = http("GET", "/api/health")
                if status == 200 and payload.get("ok"):
                    health = payload
                    break
            except OSError:
                pass
            time.sleep(0.15)
        check("隔离 Hub 就绪且项目默认正式", bool(health) and health.get("version") == "1.6.0", str(health))

        env = dict(os.environ)
        env["PROJECTHUB_ENDPOINT"] = base
        env["LOCALAPPDATA"] = str(tmp / "localappdata")
        env["HOME"] = str(tmp / "home")
        env.pop("PROJECTHUB_PORT", None)

        # 1. 普通轻量任务：两次主要 CLI 调用，重复操作不再写入。
        status, created = create("普通轻量任务", review_tier="lightweight")
        check("创建轻量任务", status == 201 and created["task"]["delivery_mode"] == "lightweight", str(created))
        ordinary = created["task"]["task_id"]
        started_at = time.perf_counter()
        code, out, err = run_cli("start", ordinary, "--cwd", str(proj), cwd=proj, env=env)
        started_done = time.perf_counter()
        check("start 一次完成认领并返回简报", code == 0 and "轻量交付" in out and "验收" in out and "结果真实" in out and str(proj) in out, out + err)
        current = task_now(ordinary)
        first_claim_op = current["claim_operation_id"]
        check("认领后为进行中且自动生成 operation id", current["status"] == "进行中" and current["assigned_agent"] == "DSH" and current["revision"] == 1 and first_claim_op.startswith("claim-"), str(current))
        code, again, err = run_cli("start", ordinary, "--cwd", str(proj), cwd=proj, env=env)
        current = task_now(ordinary)
        check("重复 start 幂等且不重复认领", code == 0 and current["revision"] == 1 and current["claim_operation_id"] == first_claim_op and again == out, again + err)
        (proj / "edited.txt").write_text("done\n", encoding="utf-8")
        finish_args = (
            "--summary", "修复普通问题", "--changed-file", "edited.txt",
            "--check", "python -m unittest -> 5 passed", "--unverified", "未做跨平台实测",
        )
        code, out, err = run_cli("finish", ordinary, "--cwd", str(proj), *finish_args, cwd=proj, env=env)
        finished_at = time.perf_counter()
        check("finish 一次完成报告、回交与复读", code == 0 and len(out.strip().splitlines()) == 2 and ordinary in out and "待审查" in out and "报告：" in out, out + err)
        current = task_now(ordinary)
        first_report = current["report_path"]
        first_report_bytes = Path(first_report).read_bytes()
        check("回交后待审查、未自动完成、报告落盘", current["status"] == "待审查" and current["revision"] == 2 and Path(first_report).exists() and Path(first_report).is_relative_to(tmp), str(current))
        report_text = Path(first_report).read_text(encoding="utf-8")
        check("轻量报告简短且含摘要、验证、未验证项", all(x in report_text for x in ("交付摘要", "轻量", "修复普通问题", "edited.txt", "5 passed", "未做跨平台实测")) and "剩余风险" not in report_text, report_text)
        check("finish 输出只含任务号/状态/报告位置", out.strip() == f"任务：{ordinary} · 状态：待审查\n报告：{first_report}", out)
        code, again, err = run_cli("finish", ordinary, "--cwd", str(proj), *finish_args, cwd=proj, env=env)
        current = task_now(ordinary)
        check("重复 finish 幂等且不改 revision/报告", code == 0 and again == out and current["revision"] == 2 and current["report_path"] == first_report and current["report_operation_id"].startswith("finish-"), again + err)
        code, _, err = run_cli("finish", ordinary, "--cwd", str(proj), "--summary", "改写已受理内容", cwd=proj, env=env)
        check("已待审查不接受不同 finish 内容", code == 3 and task_now(ordinary)["revision"] == 2, err)
        print(f"INFO  普通流程墙钟：start {started_done - started_at:.3f}s，finish {finished_at - started_done:.3f}s")

        # 2. 服务不可达。
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            dead_port = probe.getsockname()[1]
        dead = f"http://127.0.0.1:{dead_port}"
        for cmd in ("start", "finish"):
            extra = (("--summary", "x") if cmd == "finish" else ())
            code, _, err = run_cli("--endpoint", dead, cmd, ordinary, "--cwd", str(proj), *extra, cwd=proj, env=env)
            check(f"{cmd} 对不可达服务返回退出码 4 与可处理提示", code == 4 and "无法连接" in err and "提示" in err, err)

        # 3. 无项目任务与指派执行者校验。
        status, policy = http("PATCH", "/api/settings", {"task_policy": {"allow_unregistered_projects": True}})
        check("开启临时无项目策略", status == 200, str(policy))
        status, created = http("POST", "/api/tasks", {"project_id": "", "title": "无项目小修", "description": "改文案", "code_prefix": "NP"})
        check("创建临时无项目任务", status == 201 and created["task"]["project_id"] == "", str(created))
        no_project = created["task"]["task_id"]
        code, out, err = run_cli("start", no_project, "--cwd", str(proj), cwd=proj, env=env)
        check("无项目任务可 start 且不要求 --project", code == 0 and "无项目" in out and task_now(no_project)["assigned_agent"] == "DSH", out + err)
        code, out, err = run_cli("finish", no_project, "--cwd", str(proj), "--summary", "无项目文案已改", cwd=proj, env=env)
        check("无项目任务可 finish", code == 0 and task_now(no_project)["status"] == "待审查", out + err)
        status, created = create("指派 MiniMax", assigned_agent="MiniMax", review_tier="lightweight")
        mm = created["task"]["task_id"]
        code, _, err = run_cli("start", mm, "--cwd", str(proj), cwd=proj, env=env)
        check("指派任务拒绝不匹配的默认执行者", code == 3 and "MiniMax" in err and task_now(mm)["status"] == "待执行", err)
        code, out, err = run_cli("start", mm, "--cwd", str(proj), "--agent", "MiniMax", cwd=proj, env=env)
        check("匹配的指派执行者可 start", code == 0 and task_now(mm)["assigned_agent"] == "MiniMax", out + err)
        code, out, err = run_cli("finish", mm, "--cwd", str(proj), "--agent", "MiniMax", "--summary", "分工完成", cwd=proj, env=env)
        check("匹配的指派执行者可 finish", code == 0 and task_now(mm)["status"] == "待审查", out + err)

        # 4. 并发 start：两个不同执行者抢同一张未指派任务，只能一个成功。
        status, created = create("并发争抢", review_tier="lightweight")
        raced = created["task"]["task_id"]
        results: list[tuple[str, int, str, str]] = []
        lock = threading.Lock()

        def race(agent: str) -> None:
            result = run_cli("start", raced, "--cwd", str(proj), "--agent", agent, cwd=proj, env=env)
            with lock:
                results.append((agent, *result))

        threads = [threading.Thread(target=race, args=(name,)) for name in ("DSH", "Codex")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        codes = sorted(item[1] for item in results)
        winner = next((item for item in results if item[1] == 0), None)
        loser = next((item for item in results if item[1] != 0), None)
        current = task_now(raced)
        check("并发 start 仅一个成功且失败为冲突码", codes == [0, 3] and winner is not None and loser is not None, str(results))
        check("并发后任务只有一个进行中领取", current["status"] == "进行中" and current["revision"] == 1 and current["assigned_agent"] == winner[0], str(current))
        code, out, err = run_cli("finish", raced, "--cwd", str(proj), "--agent", winner[0], "--summary", "并发胜出者完成", cwd=proj, env=env)
        check("仅胜出执行者可 finish", code == 0 and task_now(raced)["status"] == "待审查", out + err)

        # 5. 旧任务继承项目正式要求；轻量可显式覆盖；正式必须实际检查结果和详细报告。
        status, created = create("旧任务继承正式")
        legacy = created["task"]["task_id"]
        check("未选模式的新旧式卡继承项目正式默认", created["task"]["review_tier"] is None and created["task"]["delivery_mode"] == "standard" and created["task"]["delivery_label"] == "正式", str(created["task"]))
        code, out, err = run_cli("start", legacy, "--cwd", str(proj), cwd=proj, env=env)
        check("正式任务 start 返回正式交付", code == 0 and "正式交付" in out, out + err)
        code, _, err = run_cli("finish", legacy, "--cwd", str(proj), "--summary", "只写摘要", cwd=proj, env=env)
        check("正式交付无实际检查结果被拒绝且不写入", code == 1 and task_now(legacy)["status"] == "进行中" and task_now(legacy)["revision"] == 1 and "实际执行的检查结果" in err, err)
        for bad in ("pytest -q", "pytest -q -> 跳过", "pytest -q -> 未执行"):
            code, _, err = run_cli("finish", legacy, "--cwd", str(proj), "--summary", "计划不算结果", "--check", bad, cwd=proj, env=env)
            check(f"未运行检查不当作通过：{bad}", code == 1 and task_now(legacy)["revision"] == 1 and "实际执行结果" in err, err)
        code, out, err = run_cli(
            "finish", legacy, "--cwd", str(proj), "--summary", "关键逻辑完成",
            "--changed-file", "src/core.py", "--check", "pytest -q -> 8 passed",
            "--unverified", "未做真机压力测试", "--evidence", str(proj / "build.log"),
            "--risk", "仅本机隔离环境验证", cwd=proj, env=env,
        )
        current = task_now(legacy)
        check("正式交付提交实际结果后受理", code == 0 and current["status"] == "待审查" and current["delivery_mode"] == "standard", out + err)
        formal_report = Path(current["report_path"]).read_text(encoding="utf-8")
        required = ("交付报告", "正式", "任务 revision：1", "改动文件", "检查结果", "8 passed", "未验证项", "未做真机压力测试", "证据", "build.log", "剩余风险", "仅本机隔离环境验证")
        check("正式报告包含详细章节、证据与未验证项", all(token in formal_report for token in required), formal_report)

        # 6. 授权机制保留：start 带 approval，finish 自动沿用并接受服务端版本链校验。
        status, created = create("授权正式任务", review_tier="standard")
        approved = created["task"]["task_id"]
        status, apr = http("POST", f"/api/tasks/{approved}/approve", {
            "project_id": "demo", "workspace": str(proj), "git_root": str(proj), "expected_revision": 0,
            "scope": {"summary": "实现并验证", "tests": ["pytest -q"]},
        })
        approval_id = (apr.get("approval") or {}).get("approval_id")
        check("显式授权记录建立", status == 201 and bool(approval_id), str(apr))
        code, out, err = run_cli("start", approved, "--cwd", str(proj), "--approval", approval_id, "--workspace", str(proj), cwd=proj, env=env)
        check("start 保留并提交 --approval 绑定", code == 0 and task_now(approved)["status"] == "进行中", out + err)
        code, out, err = run_cli("finish", approved, "--cwd", str(proj), "--summary", "授权任务完成", "--check", "pytest -q -> 2 passed", cwd=proj, env=env)
        check("finish 自动沿用授权与工作区", code == 0 and task_now(approved)["status"] == "待审查", out + err)
        with sqlite3.connect(str(data / "hub.db")) as conn:
            row = conn.execute("SELECT claimed_revision, used_at FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        check("授权已绑定领取 revision 并标记使用", row is not None and row[0] == 1 and bool(row[1]), str(row))

        # 7. 范围要求保留：required 任务先提示声明；声明内修改成功回交。
        status, created = create("范围必填任务", review_tier="lightweight", scope_policy="required")
        scoped = created["task"]["task_id"]
        code, _, err = run_cli("start", scoped, "--cwd", str(proj), cwd=proj, env=env)
        check("缺修改范围时 start 给具体错误与最短处理", code == 3 and "修改范围" in err and f"scopes {scoped}" in err and task_now(scoped)["revision"] == 0, err)
        status, registered = http("POST", f"/api/tasks/{scoped}/scopes/register", {"scopes": [{"path": "src", "kind": "dir"}]})
        check("临时任务登记修改范围", status == 201, str(registered))
        code, out, err = run_cli("start", scoped, "--cwd", str(proj), cwd=proj, env=env)
        check("范围登记后 start 成功", code == 0 and task_now(scoped)["status"] == "进行中", out + err)
        (proj / "src").mkdir()
        (proj / "src" / "scoped.txt").write_text("in scope\n", encoding="utf-8")
        code, out, err = run_cli("finish", scoped, "--cwd", str(proj), "--summary", "范围内修改", "--changed-file", "src/scoped.txt", cwd=proj, env=env)
        check("范围内改动 finish 成功", code == 0 and task_now(scoped)["status"] == "待审查", out + err)

        # 8. 同卡返工：新 operation id 重领，新报告回交，旧报告与历史保留。
        status, reworked = http("POST", f"/api/tasks/{ordinary}/rework", {"note": "补齐边界测试", "expected_revision": 2})
        check("用户退回返工仍在同卡", status == 200 and reworked["task"]["status"] == "需返工" and reworked["task"]["revision"] == 3, str(reworked))
        code, out, err = run_cli("start", ordinary, "--cwd", str(proj), cwd=proj, env=env)
        current = task_now(ordinary)
        check("返工重领返回本轮要求并换新领取标识", code == 0 and "补齐边界测试" in out and current["status"] == "进行中" and current["revision"] == 4 and current["claim_operation_id"] != first_claim_op, out + err)
        code, out, err = run_cli("finish", ordinary, "--cwd", str(proj), "--summary", "返工补齐边界", "--check", "pytest -q -> 7 passed", cwd=proj, env=env)
        current = task_now(ordinary)
        check("返工后同卡重新回交待审查", code == 0 and current["status"] == "待审查" and current["revision"] == 5 and current["report_path"] != first_report, out + err)
        check("旧报告保留且未被改写", Path(first_report).exists() and Path(first_report).read_bytes() == first_report_bytes, first_report)
        second_report = Path(current["report_path"]).read_text(encoding="utf-8")
        notes = current["notes"] or ""
        check("返工历史与两轮摘要保留", "修复普通问题" in notes and "返工补齐边界" in notes and "返工内容（本轮已处理）：补齐边界测试" in notes and "返工补齐边界" in second_report and current["report_operation_id"].startswith("finish-"), notes)

        print("\n隔离轻量交付验收全部通过：")
        for name in PASSED:
            print(" -", name)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"\n隔离轻量交付验收失败：{exc}", file=sys.stderr)
        log_path = tmp / "hub.log"
        if log_path.exists():
            print("--- hub.log ---", file=sys.stderr)
            print(log_path.read_text(encoding="utf-8", errors="replace")[-4000:], file=sys.stderr)
        return 1
    finally:
        if server is not None:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
