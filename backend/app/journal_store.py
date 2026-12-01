"""发掘日志的双表示仓储。

历史上日志与其他模块一样以整模块 JSON 存在 ``modules.records`` 中，
只能整读整写。本仓储在不动旧表示的前提下，为 ``daily_journal`` 增加可单条
写入/回查的规范化行表 ``journal_entries``，并维护一次显式的迁移状态机：

    legacy      旧表示为真源，新表未建数据
    migrating   旧表示仍为真源，迁移分批进行；工作台补记继续写旧表示
    cutover     新表为真源，旧表示冻结归档
    rolled_back 迁移失败回滚；旧表示恢复为真源，新表/快照保留供追溯

同一条日志在两个表示间永远 1:1 映射（原 ID 保留），绝不按日期合并；
``(发掘日期, 所属探方)`` 上的唯一索引保证不同探方的同一天记录各占一行。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from typing import Any, Iterable

JOURNAL_MODULE = "daily_journal"

# 迁移状态机允许的四个模式。
MODE_LEGACY = "legacy"
MODE_MIGRATING = "migrating"
MODE_CUTOVER = "cutover"
MODE_ROLLED_BACK = "rolled_back"
READONLY_MODES = (MODE_CUTOVER,)

# 日志业务字段（与 DailyJournalService.LIST_FIELDS 保持一致）。
JOURNAL_FIELDS = [
    "发掘日期", "所属探方", "工作内容", "重要发现",
    "环境条件", "记录人", "到场人员", "备注说明",
]

# 新表在旧业务字段之外附加的审计/版本列。
META_COLUMNS = ["version", "content_hash", "legacy_id", "created_at", "updated_at"]


def canonical_json(value: Any) -> str:
    """键序稳定的 JSON 文本，作为哈希输入，保证两端可重复计算。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def content_hash_of(row: dict[str, Any]) -> str:
    """单条日志业务内容（含状态，不含版本/哈希元数据）的内容指纹。"""
    payload = {key: row.get(key) for key in ("id", "status", *JOURNAL_FIELDS)}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def fingerprint_of(rows: Iterable[dict[str, Any]]) -> str:
    """整模块日志的集合指纹：按 ID 排序后逐条取内容哈希再聚合。"""
    digest = hashlib.sha256()
    for row in sorted(rows, key=lambda item: int(item["id"])):
        digest.update(content_hash_of(row).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _bool01(value: Any) -> int:
    """把布尔/01/None 统一成 SQLite 存储的 0/1。"""
    return 1 if bool(value) else 0


class JournalStore:
    """daily_journal 专用仓储，持有与主 Store 相同的 SQLite 文件。"""

    def __init__(self, db_path):
        self.db_path = str(db_path)
        self._ensure_schema()

    # ---- 连接与建表 -------------------------------------------------

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def _ensure_schema(self) -> None:
        with closing(self.connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS journal_entries (
                    id INTEGER PRIMARY KEY,
                    status TEXT NOT NULL,
                    "发掘日期" TEXT,
                    "所属探方" TEXT,
                    "工作内容" TEXT,
                    "重要发现" TEXT,
                    "环境条件" TEXT,
                    "记录人" TEXT,
                    "到场人员" TEXT,
                    "备注说明" TEXT,
                    pending INTEGER NOT NULL DEFAULT 1,
                    abnormal INTEGER NOT NULL DEFAULT 0,
                    version INTEGER NOT NULL DEFAULT 1,
                    content_hash TEXT NOT NULL,
                    legacy_id INTEGER,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                -- 不同探方的同一天必须各自成行，禁止合并。
                CREATE UNIQUE INDEX IF NOT EXISTS journal_day_trench_ux
                    ON journal_entries ("发掘日期", "所属探方");
                -- 迁移映射 1:1：一个旧 ID 至多对应一条新行。
                CREATE UNIQUE INDEX IF NOT EXISTS journal_legacy_id_ux
                    ON journal_entries (legacy_id) WHERE legacy_id IS NOT NULL;
                CREATE INDEX IF NOT EXISTS journal_date_ix
                    ON journal_entries ("发掘日期");

                CREATE TABLE IF NOT EXISTS journal_migration_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    mode TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    last_id INTEGER NOT NULL DEFAULT 0,
                    total_rows INTEGER NOT NULL DEFAULT 0,
                    migrated_rows INTEGER NOT NULL DEFAULT 0,
                    fingerprint TEXT,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS journal_legacy_archive (
                    archive_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reason TEXT NOT NULL,
                    blob TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS journal_migration_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event TEXT NOT NULL,
                    detail TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS report_verifications (
                    verification_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    report_id INTEGER NOT NULL,
                    journal_id INTEGER NOT NULL,
                    journal_version INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    journal_fingerprint TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    usable INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                """
            )
            db.execute(
                "INSERT OR IGNORE INTO journal_migration_state "
                "(id, mode, phase) VALUES (1, ?, ?)",
                (MODE_LEGACY, "idle"),
            )
            # 对早期建表的库补齐保真列（IF NOT EXISTS 语义需手工判断 pragma）。
            existing = {
                col[1]
                for col in db.execute("PRAGMA table_info(journal_entries)")
            }
            if "pending" not in existing:
                db.execute(
                    "ALTER TABLE journal_entries ADD COLUMN pending "
                    "INTEGER NOT NULL DEFAULT 1"
                )
            if "abnormal" not in existing:
                db.execute(
                    "ALTER TABLE journal_entries ADD COLUMN abnormal "
                    "INTEGER NOT NULL DEFAULT 0"
                )

    # ---- 迁移状态 ---------------------------------------------------

    def state(self) -> dict[str, Any]:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM journal_migration_state WHERE id=1"
            ).fetchone()
            return dict(row)

    def mode(self) -> str:
        return self.state()["mode"]

    def _set_state(self, db: sqlite3.Connection, **fields: Any) -> None:
        assignments = ", ".join(f"{key}=?" for key in fields)
        db.execute(
            f"UPDATE journal_migration_state SET {assignments}, "
            "updated_at=datetime('now') WHERE id=1",
            list(fields.values()),
        )

    def log_event(self, db: sqlite3.Connection, event: str, detail: Any = None) -> None:
        db.execute(
            "INSERT INTO journal_migration_events (event, detail) VALUES (?,?)",
            (event, canonical_json(detail) if detail is not None else None),
        )

    def events(self) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM journal_migration_events ORDER BY event_id"
                )
            ]

    # ---- 旧表示访问（由 Store 委托） --------------------------------

    def read_legacy(self, db: sqlite3.Connection) -> list[dict[str, Any]]:
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (JOURNAL_MODULE,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def write_legacy(self, db: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
        db.execute(
            "UPDATE modules SET records=? WHERE name=?",
            (json.dumps(rows, ensure_ascii=False), JOURNAL_MODULE),
        )

    def snapshot_legacy(
        self, db: sqlite3.Connection, reason: str
    ) -> dict[str, Any]:
        """把当前旧表示原样归档，返回快照元数据。回滚/追溯均依赖它。"""
        rows = self.read_legacy(db)
        blob = json.dumps(rows, ensure_ascii=False)
        record = {
            "reason": reason,
            "blob": blob,
            "content_hash": hashlib.sha256(blob.encode("utf-8")).hexdigest(),
            "fingerprint": fingerprint_of(rows),
        }
        cur = db.execute(
            "INSERT INTO journal_legacy_archive "
            "(reason, blob, content_hash, fingerprint) VALUES (?,?,?,?)",
            (record["reason"], record["blob"],
             record["content_hash"], record["fingerprint"]),
        )
        record["archive_id"] = cur.lastrowid
        return record

    def latest_archive(self, reason: str | None = None) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            if reason is None:
                row = db.execute(
                    "SELECT * FROM journal_legacy_archive "
                    "ORDER BY archive_id DESC LIMIT 1"
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM journal_legacy_archive WHERE reason=? "
                    "ORDER BY archive_id DESC LIMIT 1",
                    (reason,),
                ).fetchone()
            return dict(row) if row else None

    # ---- 新表行序列化 ----------------------------------------------

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> dict[str, Any]:
        entry = {"id": row["id"], "status": row["status"]}
        for field in JOURNAL_FIELDS:
            entry[field] = row[field]
        # 保真迁移：pending/abnormal 取旧表示原值，而非按状态重新推导。
        entry["pending"] = bool(row["pending"])
        entry["abnormal"] = bool(row["abnormal"])
        entry["version"] = row["version"]
        entry["content_hash"] = row["content_hash"]
        entry["legacy_id"] = row["legacy_id"]
        return entry

    def _fetch_all(self, db: sqlite3.Connection) -> list[dict[str, Any]]:
        return [
            self._row_to_entry(row)
            for row in db.execute(
                "SELECT * FROM journal_entries ORDER BY id"
            ).fetchall()
        ]

    # ---- 模式感知的读 ----------------------------------------------

    def list_entries(self) -> list[dict[str, Any]]:
        mode = self.mode()
        if mode == MODE_CUTOVER:
            with closing(self.connect()) as db:
                return self._fetch_all(db)
        with closing(self.connect()) as db:
            return self.read_legacy(db)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return next(
            (row for row in self.list_entries() if int(row["id"]) == int(entry_id)),
            None,
        )

    def versioned_view(self, entry_id: int) -> dict[str, Any] | None:
        """供报告校核引用：无论当前模式如何，都补齐版本与内容哈希。"""
        mode = self.mode()
        with closing(self.connect()) as db:
            if mode == MODE_CUTOVER:
                row = db.execute(
                    "SELECT * FROM journal_entries WHERE id=?", (entry_id,)
                ).fetchone()
                if row is None:
                    return None
                entry = self._row_to_entry(row)
                fingerprint = fingerprint_of(self._fetch_all(db))
                entry["_fingerprint"] = fingerprint
                entry["_source"] = "journal_entries"
                return entry
            row = next(
                (item for item in self.read_legacy(db)
                 if int(item["id"]) == int(entry_id)),
                None,
            )
            if row is None:
                return None
            entry = dict(row)
            entry["version"] = 1
            entry["content_hash"] = content_hash_of(row)
            entry["legacy_id"] = row["id"]
            entry["_fingerprint"] = fingerprint_of(self.read_legacy(db))
            entry["_source"] = "modules.records"
            return entry

    # ---- 模式感知的写 ----------------------------------------------

    def next_id(self, db: sqlite3.Connection) -> int:
        """ID 序列跨表示连续，旧工作台持有的 ID 与新 ID 不冲突。"""
        legacy_max = max(
            (int(row["id"]) for row in self.read_legacy(db)), default=0
        )
        journal_max = db.execute(
            "SELECT COALESCE(MAX(id),0) FROM journal_entries"
        ).fetchone()[0]
        return max(legacy_max, journal_max) + 1

    def insert_cutover(self, db: sqlite3.Connection, entry: dict[str, Any]) -> None:
        entry = dict(entry)
        entry["content_hash"] = content_hash_of(entry)
        columns = ["id", "status", *JOURNAL_FIELDS, "pending", "abnormal",
                   "version", "content_hash"]
        placeholders = ", ".join("?" for _ in columns)
        quoted = ", ".join(
            f'"{col}"' if col in JOURNAL_FIELDS else col for col in columns
        )
        db.execute(
            f"INSERT INTO journal_entries ({quoted}) VALUES ({placeholders})",
            [_bool01(entry.get(col)) if col in ("pending", "abnormal")
             else entry.get(col) for col in columns],
        )

    def update_cutover(self, db: sqlite3.Connection, entry: dict[str, Any]) -> None:
        entry = dict(entry)
        entry["content_hash"] = content_hash_of(entry)
        fields = ("status", *JOURNAL_FIELDS, "pending", "abnormal",
                  "version", "content_hash")
        assignments = ", ".join(
            f'"{field}"=?' if field in JOURNAL_FIELDS else f"{field}=?"
            for field in fields
        )
        params = [
            _bool01(entry.get(field)) if field in ("pending", "abnormal")
            else entry.get(field)
            for field in fields
        ]
        db.execute(
            f"UPDATE journal_entries SET {assignments}, "
            "updated_at=datetime('now') WHERE id=?",
            (*params, entry["id"]),
        )

    def upsert_migrated(
        self, db: sqlite3.Connection, legacy_row: dict[str, Any]
    ) -> None:
        """迁移专用：按原 ID 1:1 写入，legacy_id 记录出处，绝不合并。"""
        entry = dict(legacy_row)
        entry["version"] = 1
        entry["content_hash"] = content_hash_of(legacy_row)
        entry["legacy_id"] = legacy_row["id"]
        columns = ["id", "status", *JOURNAL_FIELDS, "pending", "abnormal",
                   "version", "content_hash", "legacy_id"]
        placeholders = ", ".join("?" for _ in columns)
        quoted = ", ".join(
            f'"{col}"' if col in JOURNAL_FIELDS else col for col in columns
        )
        updates = ", ".join(
            f'"{col}"=excluded."{col}"' if col in JOURNAL_FIELDS
            else f"{col}=excluded.{col}"
            for col in columns
            if col != "id"
        )
        db.execute(
            f"INSERT INTO journal_entries ({quoted}) VALUES ({placeholders}) "
            f"ON CONFLICT(id) DO UPDATE SET {updates}",
            [_bool01(entry.get(col)) if col in ("pending", "abnormal")
             else entry.get(col) for col in columns],
        )

    # ---- 报告校核记录 ----------------------------------------------

    def record_verification(
        self,
        db: sqlite3.Connection,
        *,
        report_id: int,
        journal_id: int,
        version: int,
        digest: str,
        fingerprint: str,
        mode: str,
        usable: bool,
    ) -> int:
        cur = db.execute(
            "INSERT INTO report_verifications "
            "(report_id, journal_id, journal_version, content_hash, "
            "journal_fingerprint, mode, usable) VALUES (?,?,?,?,?,?,?)",
            (report_id, journal_id, version, digest, fingerprint,
             mode, 1 if usable else 0),
        )
        return cur.lastrowid

    def verifications(self, report_id: int | None = None) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            if report_id is None:
                rows = db.execute(
                    "SELECT * FROM report_verifications ORDER BY verification_id"
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM report_verifications WHERE report_id=? "
                    "ORDER BY verification_id",
                    (report_id,),
                ).fetchall()
            return [dict(row) for row in rows]

    def trace(self, entry_id: int) -> dict[str, Any]:
        """追溯视图：新表行、旧表示当前行、归档快照中的原始版本一并给出。"""
        with closing(self.connect()) as db:
            journal_row = db.execute(
                "SELECT * FROM journal_entries WHERE id=? OR legacy_id=?",
                (entry_id, entry_id),
            ).fetchone()
            legacy_rows = self.read_legacy(db)
            legacy_row = next(
                (item for item in legacy_rows if int(item["id"]) == int(entry_id)),
                None,
            )
            archives = [
                dict(row)
                for row in db.execute(
                    "SELECT archive_id, reason, content_hash, fingerprint, created_at "
                    "FROM journal_legacy_archive ORDER BY archive_id"
                )
            ]
            # 在每个归档快照里定位该 ID 的原始版本。
            archived_versions = []
            for archive in archives:
                full = db.execute(
                    "SELECT blob FROM journal_legacy_archive WHERE archive_id=?",
                    (archive["archive_id"],),
                ).fetchone()
                snapshot_rows = json.loads(full["blob"])
                hit = next(
                    (item for item in snapshot_rows
                     if int(item["id"]) == int(entry_id)),
                    None,
                )
                if hit is not None:
                    archived_versions.append({
                        "archive_id": archive["archive_id"],
                        "reason": archive["reason"],
                        "created_at": archive["created_at"],
                        "original_id": hit["id"],
                        "content_hash": content_hash_of(hit),
                        "row": hit,
                    })
            return {
                "entry_id": entry_id,
                "mode": self.mode(),
                "journal_entry": self._row_to_entry(journal_row)
                if journal_row else None,
                "legacy_entry": legacy_row,
                "archived_versions": archived_versions,
            }
