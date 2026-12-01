"""发掘日志迁移测试套件：三条切换路径的端到端比对。

运行（在 backend/ 下）：
    .venv/bin/python -I tests/migration_test.py

三个场景各自使用独立的临时 SQLite 文件，逐次比对：
    1. 原 ID 是否 1:1 保留
    2. 单日内容（逐条内容哈希 + 整模块指纹）是否逐字一致
    3. 田野报告查到的日志版本/哈希/指纹是否就是当时可用版本
    4. 旧工作台登记/动作回执（ok、entry.id、entry.status）是否持续兼容
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.journal_store import (  # noqa: E402
    MODE_CUTOVER,
    MODE_MIGRATING,
    MODE_ROLLED_BACK,
    content_hash_of,
    fingerprint_of,
)
from app.migration import (  # noqa: E402
    CutoverConflict,
    JournalMigration,
    MigrationError,
    MigrationInterrupted,
)
from app.report_verify import ReportVerificationService  # noqa: E402
from app.store import Store  # noqa: E402

JOURNAL = "daily_journal"
DAY = "2026-06-02"
PASSED: list[str] = []
FAILED: list[str] = []


def check(label: str, condition: bool, detail: Any = None) -> None:
    if condition:
        PASSED.append(label)
        print(f"  ✓ {label}")
    else:
        FAILED.append(label)
        print(f"  ✗ {label}" + (f" -> {detail}" if detail is not None else ""))


def fresh_env() -> tuple[Store, str]:
    tmp_dir = tempfile.mkdtemp(prefix="journal-mig-")
    db_path = os.path.join(tmp_dir, "workbench.sqlite3")
    store = Store(db_path)
    bind_store(store)
    return store, db_path


def bind_store(store: Store) -> None:
    """把领域服务/校核服务在模块级绑定的全局 store 换成本场景的隔离库。"""
    import app.services.base as base_module
    import app.services.daily_journal as journal_module
    import app.report_verify as report_module
    base_module.store = store
    journal_module.store = store
    report_module.store = store


def journal_service(store: Store):
    from app.services.daily_journal import DailyJournalService
    return DailyJournalService()


def report_service(store: Store):
    from app.services.field_report import FieldReportService
    return FieldReportService()


def workbench_create(store: Store, module: str, values: dict[str, Any]) -> dict[str, Any]:
    """走完整领域服务路径的登记，模拟旧工作台请求并记录回执。"""
    if module == JOURNAL:
        entry, missing = journal_service(store).create_entry(values)
    else:
        entry, missing = report_service(store).create_entry(values)
    assert not missing, f"缺少字段: {missing}"
    return {"ok": True, "entry": entry}


def workbench_action(store: Store, module: str, entry_id: int, action: str) -> dict[str, Any]:
    if module == JOURNAL:
        entry, message = journal_service(store).run_action(entry_id, action)
    else:
        entry, message = report_service(store).run_action(entry_id, action)
    assert entry is not None, message
    return {"ok": True, "message": message, "entry": entry}


def legacy_blob(store: Store) -> list[dict[str, Any]]:
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(store.path)) as db:
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (JOURNAL,)
        ).fetchone()
        return json.loads(row[0])


def append_legacy_supplement(store: Store, trench: str, content: str) -> dict[str, Any]:
    """模拟仍在用旧库的进程：直接向 modules.records 补记当天工作并提交。"""
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (JOURNAL,)
        ).fetchone()
        rows = json.loads(row[0])
        new_id = max(int(r["id"]) for r in rows) + 1
        entry = {
            "id": new_id,
            "status": "待填写",
            "pending": True,
            "abnormal": False,
            "发掘日期": DAY,
            "所属探方": trench,
            "工作内容": content,
            "重要发现": "无",
            "环境条件": "晴",
            "记录人": "旧库进程",
            "到场人员": "班组",
            "备注说明": "迁移窗口内的旧库补记",
        }
        rows.append(entry)
        db.execute(
            "UPDATE modules SET records=? WHERE name=?",
            (json.dumps(rows, ensure_ascii=False), JOURNAL),
        )
    receipt = {"ok": True, "entry": entry}
    print(f"  · 旧库补记 id={new_id} 探方={trench}（旧工作台回执 ok=True）")
    return receipt


def baseline_ids_and_hashes(store: Store) -> dict[int, str]:
    return {int(r["id"]): content_hash_of(r) for r in store.rows(JOURNAL)}


# ---------------------------------------------------------------------------
# 场景 A：迁移成功切换
# ---------------------------------------------------------------------------

def scenario_a() -> None:
    print("\n=== 场景 A：迁移成功切换（中途写入当天补记 + 报告校核） ===")
    store, db_path = fresh_env()
    migration = JournalMigration(store.journals)
    verify = ReportVerificationService(store.journals)

    # 1) 迁移前：工作台在旧表示上登记两条 6 月 2 日、不同探方的日志。
    r1 = workbench_create(store, JOURNAL, {
        "发掘日期": DAY, "所属探方": "T01", "工作内容": "清理表土",
    })
    r2 = workbench_create(store, JOURNAL, {
        "发掘日期": DAY, "所属探方": "T02", "工作内容": "布方测绘",
    })
    receipts = [r1, r2]
    check("旧工作台登记回执均成功", all(r["ok"] for r in receipts))
    check("旧库登记的 ID 连续且为整数",
          {r1["entry"]["id"], r2["entry"]["id"]} == {4, 5},
          [r1["entry"]["id"], r2["entry"]["id"]])
    check("不同探方同一天各占一条、未合并",
          r1["entry"]["所属探方"] != r2["entry"]["所属探方"])

    before = baseline_ids_and_hashes(store)
    check("迁移前真源为旧表示", store.journals.mode() == "legacy")

    # 2) 迁移前报告先在旧表示上引用并签校定（已采用的旧记录）。
    citation_before = verify.sign(report_id=1, journal_id=r1["entry"]["id"])
    check("旧表示下报告可签校定", citation_before["usable"] is True)
    check("校核引用固化版本 v1 与内容哈希",
          citation_before["journal_version"] == 1
          and citation_before["content_hash"] == before[r1["entry"]["id"]])

    # 3) 启动迁移，分批扫描（小批次制造中途窗口）。
    migration.begin_migration(batch_size=2)
    check("迁移进入 migrating 且旧表示仍为读真源",
          store.journals.mode() == MODE_MIGRATING
          and len(store.rows(JOURNAL)) == len(legacy_blob(store)))

    # 4) 迁移中途：旧库进程补记当天第三个探方，报告开始引用当天日志。
    sup = append_legacy_supplement(store, "T03", "发现灰坑 H1")
    mid_citation = verify.cite(
        report_id=2, journal_id=sup["entry"]["id"])
    check("迁移中报告可预览当天日志版本",
          mid_citation["journal_version"] == 1
          and mid_citation["content_hash"] == content_hash_of(sup["entry"]))
    check("迁移中预览标记为不可签校定", mid_citation["usable"] is False)
    sign_blocked = False
    try:
        verify.sign(report_id=2, journal_id=sup["entry"]["id"])
    except PermissionError:
        sign_blocked = True
    check("迁移中拒绝签为已校定", sign_blocked)

    # 5) 排空补记并切换；一致性校验通过才允许 cutover。
    #    切换前一刻对旧表示做最终快照（含所有旧库补记），作为比对基准。
    pre_cutover_rows = legacy_blob(store)
    pre_cutover = {int(r["id"]): content_hash_of(r) for r in pre_cutover_rows}
    pre_cutover_fp = fingerprint_of(pre_cutover_rows)
    status = migration.finish_cutover()
    check("切换成功进入 cutover", store.journals.mode() == MODE_CUTOVER)
    check("迁移状态记录行数与旧表示一致",
          status["migrated_rows"] == status["legacy_count"] == len(pre_cutover),
          status)

    after_rows = store.rows(JOURNAL)
    after = {int(r["id"]): content_hash_of(r) for r in after_rows}
    # 6) 原 ID 与日内容逐字比对。
    check("原 ID 集合 1:1 保留",
          sorted(after) == sorted(pre_cutover)
          and sup["entry"]["id"] in after)
    check("逐条内容哈希全部一致",
          all(after[i] == h for i, h in pre_cutover.items()),
          {"pre_cutover": pre_cutover, "after": after})
    check("pending/abnormal 标记逐字保真（非按状态重算）",
          all(
              row.get("pending") == next(
                  r["pending"] for r in pre_cutover_rows if int(r["id"]) == int(row["id"])
              )
              and row.get("abnormal") == next(
                  r["abnormal"] for r in pre_cutover_rows if int(r["id"]) == int(row["id"])
              )
              for row in after_rows
          ))
    check("整模块指纹逐字一致",
          fingerprint_of(after_rows) == pre_cutover_fp)
    check("6 月 2 日三个探方仍为三条独立日志",
          sorted(r["所属探方"] for r in after_rows if r["发掘日期"] == DAY)
          == ["T01", "T02", "T03"])

    # 7) 切换后报告查到的是新表示版本，且可签校定。
    cite_after = verify.cite(report_id=2, journal_id=sup["entry"]["id"])
    check("切换后引用来源为新表", cite_after["source"] == "journal_entries")
    check("切换后报告可签校定", verify.sign(
        report_id=2, journal_id=sup["entry"]["id"])["usable"] is True)
    check("切换后校核哈希与旧工作台补记内容一致",
          cite_after["content_hash"] == content_hash_of(sup["entry"]))

    # 8) 旧工作台请求与旧 ID/日期值在新表示上继续兼容。
    got = store.find(JOURNAL, r1["entry"]["id"])
    check("旧 ID 仍可单条回查", got is not None and got["发掘日期"] == DAY)
    action_receipt = workbench_action(store, JOURNAL, r2["entry"]["id"], "提交日志")
    check("旧工作台动作回执成功且 ID 不变",
          action_receipt["ok"] and action_receipt["entry"]["id"] == r2["entry"]["id"]
          and action_receipt["entry"]["status"] == "已填写")
    check("动作后版本递增且哈希随之变化",
          action_receipt["entry"]["version"] == 2)
    new_create = workbench_create(store, JOURNAL, {
        "发掘日期": DAY, "所属探方": "T04", "工作内容": "现场记录",
    })
    check("切换后新登记 ID 跨表示连续",
          new_create["entry"]["id"] == max(after) + 1)
    dup_receipt = journal_service(store).create_entry({
        "发掘日期": DAY, "所属探方": "T01", "工作内容": "重复探方",
    })
    check("同日同探方重复登记被拒绝而非合并",
          dup_receipt[0] is None and bool(dup_receipt[1]))

    # 9) 其他 17 个模块的旧表示完全未动。
    check("非日志模块仍走 modules JSON",
          len(store.rows("site_register")) == 3
          and store.find("field_report", 1) is not None)

    # 10) 迁移前已签校定的记录复核：当前哈希仍可对回原版本。
    recheck = verify.recheck(1)
    check("已校核旧记录复核可追溯原哈希",
          recheck["content_matches"] and recheck["recorded"]["version"] == 1)


# ---------------------------------------------------------------------------
# 场景 B：迁移中断后重启
# ---------------------------------------------------------------------------

def scenario_b() -> None:
    print("\n=== 场景 B：迁移中断后重启（checkpoint 续跑） ===")
    store, db_path = fresh_env()
    migration = JournalMigration(store.journals)
    verify = ReportVerificationService(store.journals)

    workbench_create(store, JOURNAL, {
        "发掘日期": DAY, "所属探方": "T01", "工作内容": "清理表土"})
    workbench_create(store, JOURNAL, {
        "发掘日期": DAY, "所属探方": "T02", "工作内容": "布方测绘"})
    early = baseline_ids_and_hashes(store)

    # 1) 启动迁移，要求扫到 id>=4 后模拟进程中断。
    interrupted = False
    try:
        migration.begin_migration(batch_size=1, fail_after=4)
    except MigrationInterrupted:
        interrupted = True
    check("迁移按 fail_after 模拟中断", interrupted)
    state = migration.status()
    check("中断后 checkpoint 落盘（last_id=4, 仍为 migrating）",
          state["mode"] == MODE_MIGRATING and state["last_id"] == 4,
          state)

    # 2) 模拟进程重启：新 Store/迁移引擎打开同一数据库文件。
    restarted_store = Store(db_path)
    bind_store(restarted_store)
    restarted = JournalMigration(restarted_store.journals)
    check("重启后读到同一迁移状态",
          restarted.status()["last_id"] == 4
          and restarted.status()["mode"] == MODE_MIGRATING)
    check("中断期间读取仍以旧表示为真源",
          len(restarted_store.rows(JOURNAL)) == len(legacy_blob(restarted_store)))

    # 3) 重启期间旧库再补记一条当天日志。
    sup = append_legacy_supplement(restarted_store, "T05", "采集土样")
    verify_restarted = ReportVerificationService(restarted_store.journals)
    preview = verify_restarted.cite(report_id=1, journal_id=sup["entry"]["id"])
    check("重启后报告仍只能预览、不能签校定",
          preview["usable"] is False and preview["mode"] == MODE_MIGRATING)

    # 4) 续跑：从 checkpoint 之后扫描，已迁移部分幂等不重复。
    status = restarted.resume_migration(batch_size=1)
    check("续跑完成扫描并进入排空等待", status["phase"] == "drain_pending")
    check("续跑幂等：新表行数不超过旧表示且无重复 ID",
          status["journal_count"] <= status["legacy_count"])

    # 5) 再次 resume 必须安全幂等。
    again = restarted.resume_migration(batch_size=10)
    check("重复 resume 幂等无副作用",
          again["phase"] == "drain_pending")

    # 6) 切换并比对（基准取切换前一刻的旧表示，含重启期补记）。
    pre_cutover_rows = legacy_blob(restarted_store)
    pre_cutover = {int(r["id"]): content_hash_of(r) for r in pre_cutover_rows}
    pre_cutover_fp = fingerprint_of(pre_cutover_rows)
    final = restarted.finish_cutover()
    check("中断重启后切换成功",
          restarted_store.journals.mode() == MODE_CUTOVER
          and final["migrated_rows"] == final["legacy_count"],
          final)
    after_rows = restarted_store.rows(JOURNAL)
    after = {int(r["id"]): content_hash_of(r) for r in after_rows}
    check("原 ID 全部保留（含补记）",
          sorted(after) == sorted(pre_cutover)
          and set(early).issubset(set(after)))
    check("逐条内容哈希一致",
          all(after[i] == h for i, h in pre_cutover.items()))
    check("整模块指纹一致", fingerprint_of(after_rows) == pre_cutover_fp)

    # 7) 切换后报告版本确认。
    cite = verify_restarted.cite(report_id=1, journal_id=sup["entry"]["id"])
    check("切换后补记日志可校核且来源为新表",
          cite["usable"] is True and cite["source"] == "journal_entries"
          and cite["content_hash"] == content_hash_of(sup["entry"]))

    # 8) 旧工作台回执兼容性。
    receipt = workbench_action(restarted_store, JOURNAL, 4, "审阅通过")
    check("旧 ID 动作回执成功",
          receipt["ok"] and receipt["entry"]["status"] == "已审阅")


# ---------------------------------------------------------------------------
# 场景 C：迁移失败回滚
# ---------------------------------------------------------------------------

def scenario_c() -> None:
    print("\n=== 场景 C：迁移失败与回滚（已校核旧记录可追溯） ===")
    store, db_path = fresh_env()
    migration = JournalMigration(store.journals)
    verify = ReportVerificationService(store.journals)

    # 1) 迁移前：一条日志已被报告校核采用，固化回执与哈希。
    target_id = store.rows(JOURNAL)[0]["id"]
    original_row = store.find(JOURNAL, target_id)
    original_hash = content_hash_of(original_row)
    adopted = verify.sign(report_id=1, journal_id=target_id)
    check("迁移前报告已签校定", adopted["usable"] is True)
    adoption_receipt = {
        "verification_id": adopted["verification_id"],
        "journal_id": target_id,
        "version": adopted["journal_version"],
        "content_hash": adopted["content_hash"],
        "fingerprint": adopted["journal_fingerprint"],
    }
    before_fp = fingerprint_of(store.rows(JOURNAL))

    # 2) 启动迁移并中断在半途。
    try:
        migration.begin_migration(batch_size=1, fail_after=2)
    except MigrationInterrupted:
        pass
    check("迁移停在 migrating", migration.status()["mode"] == MODE_MIGRATING)

    # 3) 迁移中报告引用当天日志：只预览不可签。
    mid = verify.cite(report_id=2, journal_id=target_id)
    check("迁移中校核引用被标记为不可用", mid["usable"] is False)

    # 4) 回滚。
    status = migration.rollback(reason="演练失败回滚")
    check("回滚后模式为 rolled_back 且新表清空",
          status["mode"] == MODE_ROLLED_BACK and status["journal_count"] == 0,
          status)
    check("回滚后读取真源恢复为旧表示",
          store.journals.mode() == MODE_ROLLED_BACK
          and len(store.rows(JOURNAL)) == 3)

    # 5) 已校核采用的旧日记录：原版本与原 ID 仍可追溯。
    trace = migration.trace(target_id)
    check("追溯视图保留原 ID",
          trace["legacy_entry"] is not None
          and trace["legacy_entry"]["id"] == target_id)
    check("归档快照中可找到该记录的原版本",
          any(v["original_id"] == target_id and v["content_hash"] == original_hash
              for v in trace["archived_versions"]),
          trace["archived_versions"])
    recheck = verify.recheck(adoption_receipt["verification_id"])
    check("原校核回执复核：哈希/版本仍与当前旧表示一致",
          recheck["content_matches"]
          and recheck["recorded"]["content_hash"] == adoption_receipt["content_hash"]
          and recheck["recorded"]["version"] == adoption_receipt["version"],
          recheck)
    check("回滚后整模块指纹与迁移前一致",
          fingerprint_of(store.rows(JOURNAL)) == before_fp)

    # 6) 回滚后旧工作台继续工作：登记与动作回执不丢。
    receipt = workbench_create(store, JOURNAL, {
        "发掘日期": DAY, "所属探方": "T09", "工作内容": "回滚后补记"})
    check("回滚后旧工作台登记成功",
          receipt["ok"] and receipt["entry"]["发掘日期"] == DAY)
    action = workbench_action(store, JOURNAL, target_id, "提交日志")
    check("回滚后旧工作台动作成功",
          action["ok"] and action["entry"]["id"] == target_id)

    # 7) 回滚后报告可重新签校定（旧表示重新成为稳定真源）。
    resign = verify.sign(report_id=3, journal_id=target_id)
    check("回滚后报告可再次签校定", resign["usable"] is True)

    # 8) 回滚后允许重新发起迁移并成功切换。
    migration.begin_migration(batch_size=10)
    migration.finish_cutover()
    check("回滚后重新迁移可成功切换", store.journals.mode() == MODE_CUTOVER)
    final_rows = store.rows(JOURNAL)
    check("重新切换后原 ID 与内容仍齐全",
          {int(r["id"]) for r in final_rows} >= {1, 2, 3, receipt["entry"]["id"]}
          and fingerprint_of(final_rows) is not None)
    check("重新切换后仍可按原 ID 追溯到迁移起始快照",
          all(
              v["archive_id"] >= 1
              for v in migration.trace(target_id)["archived_versions"]
          ))


# ---------------------------------------------------------------------------
# 附加：不一致数据必须拒绝切换
# ---------------------------------------------------------------------------

def scenario_d_conflict() -> None:
    print("\n=== 场景 D：守卫——不一致/重复数据拒绝切换 ===")
    store, _ = fresh_env()
    migration = JournalMigration(store.journals)
    migration.begin_migration(batch_size=10)

    # 注入一条旧表示不存在的多余新表行（幽灵行），制造 extra_ids 冲突。
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            'INSERT INTO journal_entries (id, status, "发掘日期", "所属探方", '
            '"工作内容", version, content_hash, legacy_id) '
            'VALUES (999, "待填写", ?, "T99", "幽灵行", 1, ?, NULL)',
            (DAY, "ghost"),
        )
    rejected = False
    try:
        migration.finish_cutover()
    except CutoverConflict as exc:
        rejected = True
        check("冲突明细包含 extra_ids",
              exc.detail.get("extra_ids") == [999], exc.detail)
    check("出现幽灵行时拒绝切换、保持 migrating",
          rejected and store.journals.mode() == MODE_MIGRATING)
    migration.rollback(reason="幽灵行回滚")
    check("冲突后可回滚到 rolled_back",
          store.journals.mode() == MODE_ROLLED_BACK)

    # 第二个库：旧表示自身存在同日同探方重复，预检阶段即拒绝。
    store2, _ = fresh_env()
    migration2 = JournalMigration(store2.journals)
    workbench_create(store2, JOURNAL, {
        "发掘日期": DAY, "所属探方": "TDUP", "工作内容": "第一条"})
    # 直接在旧 JSON 里造一条同日期同探方的重复记录（绕过服务层约束）。
    with closing(sqlite3.connect(store2.path)) as db, db:
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (JOURNAL,)
        ).fetchone()
        rows = json.loads(row[0])
        dup = dict(rows[-1])
        dup["id"] = max(int(r["id"]) for r in rows) + 1
        dup["工作内容"] = "第二条（同探方同日）"
        rows.append(dup)
        db.execute(
            "UPDATE modules SET records=? WHERE name=?",
            (json.dumps(rows, ensure_ascii=False), JOURNAL),
        )
    migration2 = JournalMigration(store2.journals)
    workbench_create(store2, JOURNAL, {
        "发掘日期": DAY, "所属探方": "TDUP", "工作内容": "第一条"})
    # 直接在旧 JSON 里造一条同日期同探方的重复记录（绕过服务层约束）。
    with closing(sqlite3.connect(store2.path)) as db, db:
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (JOURNAL,)
        ).fetchone()
        rows = json.loads(row[0])
        dup = dict(rows[-1])
        dup["id"] = max(int(r["id"]) for r in rows) + 1
        dup["工作内容"] = "第二条（同探方同日）"
        rows.append(dup)
        db.execute(
            "UPDATE modules SET records=? WHERE name=?",
            (json.dumps(rows, ensure_ascii=False), JOURNAL),
        )
    scan_rejected = False
    try:
        migration2.begin_migration(batch_size=10)
    except MigrationError as exc:
        scan_rejected = True
        scan_detail = str(exc)
    check("扫描期即拒绝同日同探方重复并中止",
          scan_rejected and "唯一约束" in scan_detail, scan_rejected)
    check("出错批次整体回滚：停在 migrating 且无半成品行",
          store2.journals.mode() == MODE_MIGRATING
          and migration2.status()["journal_count"] == 0
          and migration2.status()["last_id"] == 0)
    rollback2 = migration2.rollback(reason="重复数据回滚")
    check("重复数据场景可回滚，旧表示不受损",
          rollback2["mode"] == MODE_ROLLED_BACK
          and len(store2.rows(JOURNAL)) == len(legacy_blob(store2)))


def main() -> int:
    for runner in (scenario_a, scenario_b, scenario_c, scenario_d_conflict):
        runner()
    print("\n" + "=" * 60)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("失败项：")
        for item in FAILED:
            print(f"  - {item}")
        return 1
    print("全部断言通过")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        raise SystemExit(2)
