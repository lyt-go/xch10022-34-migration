"""发掘日志存量迁移引擎。

迁移是显式、可中断、可回滚的状态机，全部状态落在 SQLite 中，进程退出后
重启仍可从 checkpoint 继续：

    begin_migration  legacy/rolled_back -> migrating（归档旧表示快照）
    resume_migration migrating -> migrating（按 last_id 续扫，幂等）
    finish_cutover   migrating -> cutover（排空补记 + 一致性校验 + 冻结旧表示）
    rollback         migrating -> rolled_back（清空新表，旧表示继续当真源）

切换前的一致性校验逐项比对原 ID 集合与逐条内容哈希；任一不符即拒绝切换，
绝不让不完整结果进入 cutover 被田野报告签为已校定。
"""
from __future__ import annotations

from contextlib import closing
import sqlite3
from typing import Any

from app.journal_store import (
    JOURNAL_FIELDS,
    MODE_CUTOVER,
    MODE_LEGACY,
    MODE_MIGRATING,
    MODE_ROLLED_BACK,
    JournalStore,
    content_hash_of,
    fingerprint_of,
)


class MigrationError(RuntimeError):
    """迁移状态不允许该操作。"""


class MigrationInterrupted(RuntimeError):
    """模拟进程在中途中断：checkpoint 已落盘，可 resume 续跑。"""


class CutoverConflict(RuntimeError):
    """新旧表示不一致，拒绝切换；detail 给出差异明细。"""

    def __init__(self, message: str, detail: dict[str, Any]):
        super().__init__(message)
        self.detail = detail


class JournalMigration:
    def __init__(self, journals: JournalStore):
        self.journals = journals

    # ---- 状态查询 ---------------------------------------------------

    def status(self) -> dict[str, Any]:
        state = self.journals.state()
        with closing(self.journals.connect()) as db:
            journal_count = db.execute(
                "SELECT COUNT(*) FROM journal_entries"
            ).fetchone()[0]
            legacy_count = len(self.journals.read_legacy(db))
            archives = [
                dict(row)
                for row in db.execute(
                    "SELECT archive_id, reason, content_hash, fingerprint, created_at "
                    "FROM journal_legacy_archive ORDER BY archive_id"
                )
            ]
        return {
            **state,
            "legacy_count": legacy_count,
            "journal_count": journal_count,
            "archives": archives,
        }

    # ---- 启动 -------------------------------------------------------

    def begin_migration(
        self, *, batch_size: int = 500, fail_after: int | None = None
    ) -> dict[str, Any]:
        state = self.journals.state()
        if state["mode"] not in (MODE_LEGACY, MODE_ROLLED_BACK):
            raise MigrationError(
                f"当前模式 {state['mode']} 不允许启动迁移"
            )
        with closing(self.journals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            archive = self.journals.snapshot_legacy(db, "migration_start")
            legacy_rows = self.journals.read_legacy(db)
            self.journals._set_state(
                db,
                mode=MODE_MIGRATING,
                phase="scanning",
                last_id=0,
                total_rows=len(legacy_rows),
                migrated_rows=0,
                fingerprint=None,
            )
            self.journals.log_event(db, "migration_begin", {
                "archive_id": archive["archive_id"],
                "total_rows": len(legacy_rows),
                "batch_size": batch_size,
            })
        return self._drive_batches(batch_size=batch_size, fail_after=fail_after)

    def resume_migration(
        self, *, batch_size: int = 500, fail_after: int | None = None
    ) -> dict[str, Any]:
        state = self.journals.state()
        if state["mode"] != MODE_MIGRATING:
            raise MigrationError(
                f"当前模式 {state['mode']} 无法续跑，只有 migrating 可续"
            )
        return self._drive_batches(batch_size=batch_size, fail_after=fail_after)

    # ---- 分批扫描（每批独立事务，checkpoint 随批落盘） --------------

    def _drive_batches(
        self, *, batch_size: int, fail_after: int | None
    ) -> dict[str, Any]:
        if batch_size < 1:
            raise MigrationError("batch_size 必须 >= 1")
        while True:
            with closing(self.journals.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                state = self.journals.state()
                if state["mode"] != MODE_MIGRATING:
                    raise MigrationError(
                        f"模式已变为 {state['mode']}，扫描终止"
                    )
                last_id = state["last_id"]
                legacy_rows = self.journals.read_legacy(db)
                batch = sorted(
                    (row for row in legacy_rows if int(row["id"]) > last_id),
                    key=lambda row: int(row["id"]),
                )[:batch_size]
                if not batch:
                    self.journals._set_state(db, phase="drain_pending")
                    self.journals.log_event(db, "migration_batch_idle", {
                        "last_id": last_id,
                    })
                    break
                for legacy_row in batch:
                    try:
                        self.journals.upsert_migrated(db, legacy_row)
                    except sqlite3.IntegrityError as exc:
                        # 旧表示违反 (日期, 探方) 唯一约束：保留 checkpoint，
                        # 迁移停在 migrating，等待回滚或修复旧数据后续跑。
                        self.journals.log_event(db, "migration_row_rejected", {
                            "id": legacy_row.get("id"),
                            "error": str(exc),
                        })
                        raise MigrationError(
                            f"旧表示日志 id={legacy_row.get('id')} 违反唯一约束"
                            f"（发掘日期/所属探方重复），迁移中止：{exc}"
                        ) from exc
                new_last = max(int(row["id"]) for row in batch)
                migrated = db.execute(
                    "SELECT COUNT(*) FROM journal_entries"
                ).fetchone()[0]
                self.journals._set_state(
                    db,
                    phase="scanning",
                    last_id=new_last,
                    total_rows=len(legacy_rows),
                    migrated_rows=migrated,
                )
                self.journals.log_event(db, "migration_batch", {
                    "last_id": new_last,
                    "batch_rows": len(batch),
                    "migrated_rows": migrated,
                })
                checkpoint_last = new_last
            if fail_after is not None and checkpoint_last >= fail_after:
                raise MigrationInterrupted(
                    f"迁移在 last_id={checkpoint_last} 处模拟中断，"
                    "checkpoint 已落盘，可 resume_migration 续跑"
                )
        return self.status()

    # ---- 排空补记并切换 --------------------------------------------

    def finish_cutover(self) -> dict[str, Any]:
        state = self.journals.state()
        if state["mode"] != MODE_MIGRATING:
            raise MigrationError(
                f"当前模式 {state['mode']} 不允许切换，必须先处于 migrating"
            )
        with closing(self.journals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            legacy_rows = self.journals.read_legacy(db)

            # 预检：旧表示自身若违反 (日期, 探方) 唯一约束，直接拒绝切换。
            day_conflicts = self._duplicate_day_trench(legacy_rows)
            if day_conflicts:
                conflicts = {"duplicated_day_trench": day_conflicts}
                self.journals.log_event(db, "cutover_rejected", conflicts)
                raise CutoverConflict("旧表示存在同日同探方重复记录，拒绝切换", conflicts)

            # 1) 排空：旧库进程在扫描后补记的内容按原 ID 幂等补入新表。
            try:
                for legacy_row in legacy_rows:
                    self.journals.upsert_migrated(db, legacy_row)
            except sqlite3.IntegrityError as exc:
                conflicts = {"sqlite_integrity_error": str(exc)}
                self.journals.log_event(db, "cutover_rejected", conflicts)
                raise CutoverConflict("写入新表触发唯一约束，拒绝切换", conflicts) from exc

            journal_rows = self.journals._fetch_all(db)

            # 2) 一致性校验：ID 集合、逐条哈希、集合指纹、同日同探方唯一性。
            conflicts = self._diff(legacy_rows, journal_rows)
            if conflicts:
                self.journals.log_event(db, "cutover_rejected", conflicts)
                raise CutoverConflict("新旧表示不一致，拒绝切换", conflicts)

            # 3) 冻结旧表示并切换真源。
            archive = self.journals.snapshot_legacy(db, "cutover_freeze")
            fingerprint = fingerprint_of(journal_rows)
            self.journals._set_state(
                db,
                mode=MODE_CUTOVER,
                phase="complete",
                last_id=max((int(row["id"]) for row in journal_rows), default=0),
                total_rows=len(legacy_rows),
                migrated_rows=len(journal_rows),
                fingerprint=fingerprint,
            )
            self.journals.log_event(db, "cutover_complete", {
                "archive_id": archive["archive_id"],
                "rows": len(journal_rows),
                "fingerprint": fingerprint,
            })
        return self.status()

    @staticmethod
    def _diff(
        legacy_rows: list[dict[str, Any]],
        journal_rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        legacy_by_id = {int(row["id"]): row for row in legacy_rows}
        journal_by_id = {int(row["id"]): row for row in journal_rows}
        missing = sorted(set(legacy_by_id) - set(journal_by_id))
        extra = sorted(set(journal_by_id) - set(legacy_by_id))
        changed = []
        for entry_id in sorted(set(legacy_by_id) & set(journal_by_id)):
            old_hash = content_hash_of(legacy_by_id[entry_id])
            new_hash = content_hash_of(journal_by_id[entry_id])
            if old_hash != new_hash:
                changed.append({
                    "id": entry_id,
                    "legacy_hash": old_hash,
                    "journal_hash": new_hash,
                })
        # 同一天不同探方不得合为一条：检查 (日期, 探方) 组合数与行数一致。
        merged = JournalMigration._duplicate_day_trench(journal_rows)
        legacy_fingerprint = fingerprint_of(legacy_rows)
        journal_fingerprint = fingerprint_of(journal_rows)
        conflicts: dict[str, Any] = {}
        if missing:
            conflicts["missing_ids"] = missing
        if extra:
            conflicts["extra_ids"] = extra
        if changed:
            conflicts["changed_rows"] = changed
        if merged:
            conflicts["duplicated_day_trench"] = merged
        if legacy_fingerprint != journal_fingerprint:
            conflicts["fingerprint"] = {
                "legacy": legacy_fingerprint,
                "journal": journal_fingerprint,
            }
        return conflicts

    @staticmethod
    def _duplicate_day_trench(rows: list[dict[str, Any]]) -> list[list[Any]]:
        seen: dict[tuple[Any, Any], list[int]] = {}
        for row in rows:
            key = (row.get("发掘日期"), row.get("所属探方"))
            seen.setdefault(key, []).append(int(row["id"]))
        return [
            [key[0], key[1], ids]
            for key, ids in sorted(seen.items())
            if len(ids) > 1
        ]

    # ---- 回滚 -------------------------------------------------------

    def rollback(self, *, reason: str = "manual_rollback") -> dict[str, Any]:
        state = self.journals.state()
        if state["mode"] not in (MODE_MIGRATING, MODE_CUTOVER):
            raise MigrationError(
                f"当前模式 {state['mode']} 无需回滚"
            )
        with closing(self.journals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            # 回滚瞬间再留一份当前旧表示快照，保证已校核旧记录的原版本可追。
            archive = self.journals.snapshot_legacy(db, f"rollback:{reason}")
            db.execute("DELETE FROM report_verifications WHERE usable=0")
            db.execute("DELETE FROM journal_entries")
            self.journals._set_state(
                db,
                mode=MODE_ROLLED_BACK,
                phase="rolled_back",
                last_id=0,
                migrated_rows=0,
                fingerprint=None,
            )
            self.journals.log_event(db, "rollback_complete", {
                "archive_id": archive["archive_id"],
                "reason": reason,
            })
        return self.status()

    # ---- 回滚后的原版本追溯 ----------------------------------------

    def trace(self, entry_id: int) -> dict[str, Any]:
        return self.journals.trace(entry_id)
