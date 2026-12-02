"""SQLite 持久化层。

每次操作使用独立连接，避免多线程 HTTP 服务复用连接带来的线程安全问题；
WAL 模式让读写并发更顺滑。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id        TEXT PRIMARY KEY,
    project_id     TEXT NOT NULL,
    title          TEXT NOT NULL,
    description    TEXT NOT NULL DEFAULT '',
    priority       TEXT NOT NULL DEFAULT '中',
    status         TEXT NOT NULL DEFAULT '待执行',
    status_source  TEXT NOT NULL DEFAULT 'manual',
    assigned_agent TEXT NOT NULL DEFAULT '未指派',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    source_handoff TEXT,
    report_path    TEXT,
    notes          TEXT NOT NULL DEFAULT '',
    handoff_id     TEXT,
    deleted_at     TEXT,
    revision       INTEGER NOT NULL DEFAULT 0,
    report_operation_id TEXT,
    report_summary      TEXT,
    report_digest       TEXT,
    claim_operation_id  TEXT,
    delete_operation_id TEXT,
    archived_at         TEXT,
    review_tier         TEXT,
    scope_policy        TEXT NOT NULL DEFAULT 'legacy',
    rework_note         TEXT,
    deleted_by          TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status  ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_source
    ON tasks(source_handoff) WHERE source_handoff IS NOT NULL;

CREATE TABLE IF NOT EXISTS task_seq (
    project_id TEXT PRIMARY KEY,
    last_seq   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id    TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL,
    title         TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'request',
    request_path  TEXT NOT NULL,
    report_path   TEXT,
    status_text   TEXT,
    report_state  TEXT,
    derived_status TEXT NOT NULL DEFAULT '待核实',
    updated_at    TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    identity_key  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_handoffs_request ON handoffs(request_path);
CREATE INDEX IF NOT EXISTS idx_handoffs_project ON handoffs(project_id);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id   TEXT PRIMARY KEY,
    kind          TEXT NOT NULL DEFAULT 'work',
    instance_id   TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    project_id    TEXT NOT NULL,
    workspace     TEXT NOT NULL,
    git_root      TEXT NOT NULL DEFAULT '',
    revision      INTEGER NOT NULL,
    scope_json    TEXT NOT NULL DEFAULT '{}',
    claimed_revision INTEGER,
    created_at    TEXT NOT NULL,
    used_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_task ON approvals(task_id);

CREATE TABLE IF NOT EXISTS handoff_conflicts (
    conflict_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id   TEXT NOT NULL,
    identity_key TEXT NOT NULL,
    handoff_id   TEXT NOT NULL,
    request_path TEXT NOT NULL,
    detected_at  TEXT NOT NULL,
    resolved     INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_handoff_conflicts_unique
    ON handoff_conflicts(project_id, identity_key, handoff_id);

CREATE TABLE IF NOT EXISTS task_scopes (
    scope_id       TEXT PRIMARY KEY,
    task_id        TEXT NOT NULL,
    project_id     TEXT NOT NULL,
    repo_key       TEXT NOT NULL,
    repo_path      TEXT NOT NULL,
    worktree_path  TEXT NOT NULL DEFAULT '',
    rel_path       TEXT NOT NULL,
    kind           TEXT NOT NULL DEFAULT 'file',
    state          TEXT NOT NULL DEFAULT 'active',
    claim_revision INTEGER,
    snapshot_json  TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL,
    released_at    TEXT,
    release_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_scopes_task ON task_scopes(task_id);
CREATE INDEX IF NOT EXISTS idx_task_scopes_active ON task_scopes(project_id, state);
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_scopes_unique
    ON task_scopes(task_id, repo_key, rel_path, kind);

CREATE TABLE IF NOT EXISTS task_claim_snapshots (
    claim_id      TEXT PRIMARY KEY,
    task_id       TEXT NOT NULL,
    revision      INTEGER NOT NULL,
    operation_id  TEXT NOT NULL DEFAULT '',
    workspace     TEXT NOT NULL DEFAULT '',
    instance_id   TEXT NOT NULL DEFAULT '',
    base_commit   TEXT NOT NULL DEFAULT '',
    baseline_json TEXT NOT NULL DEFAULT '{}',
    scopes_json   TEXT NOT NULL DEFAULT '[]',
    captured_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_claim_snapshots_task ON task_claim_snapshots(task_id);

CREATE TABLE IF NOT EXISTS task_comments (
    comment_id      TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL,
    project_id      TEXT NOT NULL,
    author          TEXT NOT NULL,
    kind            TEXT NOT NULL DEFAULT 'question',
    body            TEXT NOT NULL,
    related_task_id TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT,
    version         INTEGER NOT NULL DEFAULT 1,
    deleted_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_comments_task ON task_comments(task_id, created_at);

CREATE TABLE IF NOT EXISTS project_test_commands (
    command_id  TEXT PRIMARY KEY,
    project_id  TEXT NOT NULL,
    name        TEXT NOT NULL,
    command     TEXT NOT NULL,
    cwd         TEXT NOT NULL DEFAULT '',
    owner       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_test_commands_project ON project_test_commands(project_id);

CREATE TABLE IF NOT EXISTS verification_runs (
    run_id          TEXT PRIMARY KEY,
    project_id      TEXT NOT NULL,
    task_id         TEXT NOT NULL,
    command_id      TEXT NOT NULL DEFAULT '',
    command_text    TEXT NOT NULL,
    snapshot_digest TEXT NOT NULL,
    env_digest      TEXT NOT NULL,
    result          TEXT NOT NULL,
    evidence_path   TEXT NOT NULL DEFAULT '',
    evidence_digest TEXT NOT NULL DEFAULT '',
    executed_by     TEXT NOT NULL DEFAULT '',
    executed_at     TEXT NOT NULL,
    notes           TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_verification_runs_project
    ON verification_runs(project_id, executed_at);

CREATE TABLE IF NOT EXISTS project_verification_config (
    project_id        TEXT PRIMARY KEY,
    integration_owner TEXT NOT NULL DEFAULT '',
    updated_at        TEXT NOT NULL
);
"""

SCHEMA_VERSION = 11


def handoff_identity(kind: str, request_path: str) -> str:
    """交接包的稳定身份。

    目录型任务包用包名（yyyyMMdd-...）识别，移动 requests/ -> archive/ 不改变身份；
    单文件简报没有包名，用规范化后的绝对路径识别。项目维度由调用方另行限定。
    """
    normalized = os.path.normcase(os.path.normpath(request_path))
    if kind == "brief":
        return "file:" + normalized
    return "pkg:" + os.path.basename(normalized)


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Database:
    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn
        finally:
            conn.close()

    def init(self) -> None:
        self.migration_conflicts: list[dict[str, Any]] = []
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            self._migrate(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """就地升级旧库；只加列/回填，不删除历史数据。"""
        task_cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
        if "deleted_at" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN deleted_at TEXT")
        if "revision" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        if "report_operation_id" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN report_operation_id TEXT")
        if "claim_operation_id" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN claim_operation_id TEXT")
        if "report_summary" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN report_summary TEXT")
        if "report_digest" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN report_digest TEXT")
        if "delete_operation_id" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN delete_operation_id TEXT")
        if "archived_at" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN archived_at TEXT")
        if "review_tier" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN review_tier TEXT")
        if "scope_policy" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN scope_policy TEXT NOT NULL DEFAULT 'legacy'")
        if "deleted_by" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN deleted_by TEXT")
        if "rework_note" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN rework_note TEXT")
        comment_cols = {row["name"] for row in conn.execute("PRAGMA table_info(task_comments)")}
        if "updated_at" not in comment_cols:
            conn.execute("ALTER TABLE task_comments ADD COLUMN updated_at TEXT")
        if "version" not in comment_cols:
            conn.execute("ALTER TABLE task_comments ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
        handoff_cols = {row["name"] for row in conn.execute("PRAGMA table_info(handoffs)")}
        if "identity_key" not in handoff_cols:
            conn.execute("ALTER TABLE handoffs ADD COLUMN identity_key TEXT")

        rows = conn.execute(
            "SELECT handoff_id, project_id, kind, request_path, identity_key FROM handoffs"
        ).fetchall()
        for row in rows:
            if row["identity_key"]:
                continue
            key = handoff_identity(row["kind"], row["request_path"])
            duplicate = conn.execute(
                "SELECT handoff_id, request_path FROM handoffs "
                "WHERE project_id = ? AND identity_key = ?",
                (row["project_id"], key),
            ).fetchone()
            if duplicate:
                # 历史冲突不猜测归属：保留原记录，identity_key 留空，登记待人工核对。
                conn.execute(
                    "INSERT OR IGNORE INTO handoff_conflicts"
                    "(project_id, identity_key, handoff_id, request_path, detected_at) "
                    "VALUES(?,?,?,?,?)",
                    (row["project_id"], key, row["handoff_id"], row["request_path"], now_text()),
                )
                continue
            conn.execute(
                "UPDATE handoffs SET identity_key = ? WHERE handoff_id = ?",
                (key, row["handoff_id"]),
            )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_handoffs_identity "
            "ON handoffs(project_id, identity_key) WHERE identity_key IS NOT NULL"
        )
        self.migration_conflicts = [
            dict(row) for row in conn.execute(
                "SELECT * FROM handoff_conflicts WHERE resolved = 0 ORDER BY conflict_id"
            )
        ]

    def health(self) -> dict[str, Any]:
        with self.connect() as conn:
            checks = {}
            for table in ("tasks", "task_seq", "handoffs"):
                row = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
                checks[table] = row["n"]
            conflicts = conn.execute(
                "SELECT COUNT(*) AS n FROM handoff_conflicts WHERE resolved = 0"
            ).fetchone()["n"]
        return {
            "path": self.path,
            "exists": os.path.exists(self.path),
            "size_bytes": os.path.getsize(self.path) if os.path.exists(self.path) else 0,
            "counts": checks,
            "migration_conflicts": conflicts,
        }

    def list_conflicts(self, project_id: str | None = None) -> list[dict[str, Any]]:
        """未解决的历史身份冲突。只读取，不猜测归并方式。"""
        sql = (
            "SELECT conflict_id, project_id, identity_key, handoff_id, request_path, "
            "detected_at, resolved FROM handoff_conflicts WHERE resolved = 0"
        )
        params: tuple[Any, ...] = ()
        if project_id:
            sql += " AND project_id = ?"
            params = (project_id,)
        sql += " ORDER BY conflict_id"
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(sql, params)]

    def handoff_records_for_conflict(
        self, project_id: str, identity_key: str, request_path: str
    ) -> list[dict[str, Any]]:
        """列出同一冲突涉及的所有历史 handoff 行，供页面定位与人工核对。"""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT handoff_id, identity_key, request_path, report_path, title "
                "FROM handoffs WHERE project_id = ? AND (identity_key = ? OR request_path = ?) "
                "ORDER BY handoff_id",
                (project_id, identity_key, request_path),
            ).fetchall()
            return [dict(row) for row in rows]


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None
