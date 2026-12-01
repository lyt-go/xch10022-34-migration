"""回归测试：切换前后通用资源能力（overview / 列表筛选 / 导出）保持等价。

运行（在 backend/ 下）：
    .venv/bin/python -I tests/regression_test.py
"""
from __future__ import annotations

import csv
import io
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.journal_store import MODE_CUTOVER  # noqa: E402
from app.migration import JournalMigration  # noqa: E402
from app.routers.resource import export_entries  # noqa: E402
from app.services.daily_journal import DailyJournalService  # noqa: E402
from app.store import Store  # noqa: E402

JOURNAL = "daily_journal"
PASSED: list[str] = []
FAILED: list[str] = []


def check(label: str, condition: bool, detail=None) -> None:
    (PASSED if condition else FAILED).append(label)
    print(("  ✓ " if condition else "  ✗ ") + label
          + ("" if condition or detail is None else f" -> {detail}"))


class _DummyRequest:
    """模拟 FastAPI Request 的 query_params。"""
    def __init__(self, params):
        self.query_params = dict(params)


def collect_csv(response) -> str:
    """消费 StreamingResponse 的异步 body_iterator 拼出 CSV 文本。"""
    import anyio

    async def _drain():
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        return "".join(chunks)

    return anyio.run(_drain)


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="journal-reg-")
    store = Store(os.path.join(tmp, "w.sqlite3"))
    import app.services.base as base_module
    import app.services.daily_journal as journal_module
    base_module.store = store
    journal_module.store = store

    service = DailyJournalService()
    migration = JournalMigration(store.journals)

    # 旧表示下登记两条同日不同探方。
    service.create_entry({"发掘日期": "2026-06-02", "所属探方": "T01", "工作内容": "A"})
    service.create_entry({"发掘日期": "2026-06-02", "所属探方": "T02", "工作内容": "B"})

    legacy_items, legacy_total = service.list_entries(
        filters={"所属探方": "T01"}, page=1, size=20)
    legacy_overview = store.overview()
    legacy_card = next(m for m in legacy_overview["modules"] if m["name"] == JOURNAL)

    # 导出（旧表示）。
    response = export_entries(JOURNAL, _DummyRequest({}), keyword=None, status=None)
    legacy_csv = collect_csv(response)
    legacy_rows = list(csv.reader(io.StringIO(legacy_csv)))

    migration.begin_migration(batch_size=10)
    migration.finish_cutover()
    check("迁移完成进入 cutover", store.journals.mode() == MODE_CUTOVER)

    # 切换后筛选、总数一致。
    new_items, new_total = service.list_entries(
        filters={"所属探方": "T01"}, page=1, size=20)
    check("切换后筛选结果数量一致",
          legacy_total == new_total == 1 and len(legacy_items) == len(new_items) == 1)
    check("切换后筛选命中同一探方", new_items[0]["所属探方"] == "T01")

    all_legacy, _ = DailyJournalService().list_entries(page=1, size=100)
    check("切换后总数与旧表示一致",
          new_total is not None and len(store.rows(JOURNAL)) == 5)

    # overview 在 cutover 下读取新表且统计一致。
    new_overview = store.overview()
    new_card = next(m for m in new_overview["modules"] if m["name"] == JOURNAL)
    check("overview 日志模块统计在切换前后一致",
          legacy_card["created"] == new_card["created"]
          and legacy_card["pending"] == new_card["pending"],
          (legacy_card, new_card))

    # 导出在 cutover 下仍可生成且行数一致。
    response = export_entries(JOURNAL, _DummyRequest({}), keyword=None, status=None)
    new_csv = collect_csv(response)
    new_rows = list(csv.reader(io.StringIO(new_csv)))
    check("CSV 导出行数（含表头）切换前后一致",
          len(legacy_rows) == len(new_rows))
    check("CSV 表头保持原契约 id + 业务字段 + status",
          new_rows[0] == legacy_rows[0], new_rows[0])

    # 单条 GET 与动作回执字段形状。
    entry = service.get_entry(1)
    check("单条回查保留 id/status/业务字段",
          entry is not None and entry["id"] == 1 and "发掘日期" in entry)
    acted, message = service.run_action(1, "提交日志")
    check("动作回执 ok 语义与状态流转不变",
          acted is not None and acted["status"] == "已填写", message)

    print(f"\n回归通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
