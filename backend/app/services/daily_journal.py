"""发掘日志领域服务。

旧表示（modules.records 整模块 JSON）下完全复用基类骨架；切换到
journal_entries 行表后重写登记与动作，实现单条写入、ID 跨表示连续，
以及“同一天不同探方不得合为一条”的唯一约束保护。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from app.journal_store import MODE_CUTOVER
from app.services.base import BaseModuleService
from app.store import store


class DailyJournalService(BaseModuleService):
    MODULE = "daily_journal"
    ENTITY = "日志档案"
    OPERATION_TERM = "提交日志"
    ACTION_HOLD = None
    LIST_FIELDS = ["发掘日期", "所属探方", "工作内容", "重要发现", "环境条件", "记录人", "到场人员", "备注说明"]
    REQUIRED_FIELDS = ["发掘日期", "所属探方", "工作内容"]
    STATUS_ORDER = ["待填写", "已填写", "已审阅", "需补充"]
    ACTION_RULES = {"提交日志": "已填写", "审阅通过": "已审阅", "退回补充": "需补充"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        if store.journals.mode() != MODE_CUTOVER:
            return super().create_entry(values)
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        try:
            with store.edit(self.MODULE):
                rows = store.rows(self.MODULE)
                entry: dict[str, Any] = {
                    "id": store.journals.next_id(store.active.get()[0]),
                    "status": self.STATUS_ORDER[0],
                    "pending": True,
                    "abnormal": False,
                    "version": 1,
                }
                entry.update({field: values.get(field) for field in self.LIST_FIELDS})
                rows.append(entry)
                # 在事务内提前触发唯一约束，给出业务化报错而非 500。
                self._assert_day_trench_unique(rows, entry)
                return entry, []
        except sqlite3.IntegrityError as exc:
            return None, [f"同一探方在该发掘日期已有日志，不得合并：{exc}"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if store.journals.mode() != MODE_CUTOVER:
            return super().run_action(entry_id, action)
        with store.edit(self.MODULE):
            return self._run_action(entry_id, action)

    @staticmethod
    def _assert_day_trench_unique(
        rows: list[dict[str, Any]], entry: dict[str, Any]
    ) -> None:
        key = (entry.get("发掘日期"), entry.get("所属探方"))
        collisions = [
            row for row in rows
            if row["id"] != entry["id"]
            and (row.get("发掘日期"), row.get("所属探方")) == key
        ]
        if collisions:
            raise sqlite3.IntegrityError(
                f"发掘日期={key[0]} 所属探方={key[1]} 已存在日志 id="
                f"{collisions[0]['id']}"
            )
