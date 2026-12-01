"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.journal_store import (
    JOURNAL_FIELDS,
    JOURNAL_MODULE,
    MODE_CUTOVER,
    JournalStore,
    content_hash_of,
)
from app.seed import SEED_ROWS


class Store:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else Path(
            os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3")
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )
        # 发掘日志的双表示仓储（新表与迁移状态机均在同一 SQLite 文件内）。
        self.journals = JournalStore(self.path)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def edit(self, module):
        if module == JOURNAL_MODULE and self.journals.mode() == MODE_CUTOVER:
            with self._edit_journal_cutover():
                yield
            return
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            token = self.active.set((db, module, records))
            try:
                yield
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(records, ensure_ascii=False), module),
                )
            finally:
                self.active.reset(token)

    @contextmanager
    def _edit_journal_cutover(self):
        """切换后日志直接按行写入 journal_entries，不再整模块重写 JSON。"""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.journals._fetch_all(db)
            original = {row["id"]: content_hash_of(row) for row in records}
            token = self.active.set((db, JOURNAL_MODULE, records))
            try:
                yield
                for row in records:
                    if row["id"] not in original:
                        self.journals.insert_cutover(db, row)
                    elif content_hash_of(row) != original[row["id"]]:
                        row["version"] = int(row.get("version", 1)) + 1
                        self.journals.update_cutover(db, row)
            finally:
                self.active.reset(token)

    def read(self, db, module):
        if module == JOURNAL_MODULE and self.journals.mode() == MODE_CUTOVER:
            return self.journals._fetch_all(db)
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        if module == JOURNAL_MODULE:
            active = self.active.get()
            if active:
                db, current, records = active
                if current == module:
                    return records
                # 其他模块事务内也要看到已提交的日志真源。
                return self.read(db, module)
            return self.journals.list_entries()
        active = self.active.get()
        if active:
            db, current, records = active
            return records if module == current else self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                if key == JOURNAL_MODULE and self.journals.mode() == MODE_CUTOVER:
                    rows = self.journals._fetch_all(db)
                else:
                    rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
