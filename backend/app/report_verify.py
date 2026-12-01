"""田野报告对发掘日志的校核引用。

报告校核看到的不只是日志内容，还必须确认“当前看到的版本确实是可用于校核的
真源版本”。每条校核引用固化日志 ID、版本号、逐条内容哈希和整模块指纹，
并显式给出 ``usable``：

- legacy / rolled_back：旧表示是稳定真源，可签校定
- cutover：新表示是稳定真源，可签校定
- migrating：迁移进行中、真源尚未交接，只允许预览，禁止签校定
"""
from __future__ import annotations

from typing import Any

from app.journal_store import (
    MODE_CUTOVER,
    MODE_LEGACY,
    MODE_MIGRATING,
    MODE_ROLLED_BACK,
    JournalStore,
    content_hash_of,
)
from app.store import store

# 可签校定的稳定模式；迁移中任何不完整结果都不允许签。
SIGNABLE_MODES = (MODE_LEGACY, MODE_CUTOVER, MODE_ROLLED_BACK)

MODE_REASONS = {
    MODE_LEGACY: "旧表示 modules.records 为稳定真源，可用于校核",
    MODE_MIGRATING: "日志迁移进行中，真源尚未交接，仅可预览，禁止签校定",
    MODE_CUTOVER: "新表示 journal_entries 为稳定真源，可用于校核",
    MODE_ROLLED_BACK: "迁移已回滚，旧表示恢复为稳定真源，可用于校核",
}


class ReportVerificationService:
    def __init__(self, journals: JournalStore):
        self.journals = journals

    def cite(self, *, report_id: int, journal_id: int) -> dict[str, Any]:
        """报告引用一条日志，返回带版本指纹的校核视图并落校核记录。"""
        report = store.find("field_report", report_id)
        if report is None:
            raise LookupError(f"报告 {report_id} 不存在")
        view = self.journals.versioned_view(journal_id)
        if view is None:
            raise LookupError(f"日志 {journal_id} 不存在")
        mode = self.journals.mode()
        usable = mode in SIGNABLE_MODES
        with _journal_db(self.journals) as db:
            verification_id = self.journals.record_verification(
                db,
                report_id=report_id,
                journal_id=journal_id,
                version=view["version"],
                digest=view["content_hash"],
                fingerprint=view["_fingerprint"],
                mode=mode,
                usable=usable,
            )
        return {
            "verification_id": verification_id,
            "report_id": report_id,
            "journal_id": journal_id,
            "journal_version": view["version"],
            "content_hash": view["content_hash"],
            "journal_fingerprint": view["_fingerprint"],
            "source": view["_source"],
            "mode": mode,
            "usable": usable,
            "signable": usable,
            "reason": MODE_REASONS[mode],
            "journal": {
                key: value
                for key, value in view.items()
                if not key.startswith("_")
            },
        }

    def sign(self, *, report_id: int, journal_id: int) -> dict[str, Any]:
        """签校定：迁移中的不完整结果一律拒绝。"""
        citation = self.cite(report_id=report_id, journal_id=journal_id)
        if not citation["usable"]:
            raise PermissionError(
                f"当前模式 {citation['mode']} 下日志版本不可用于校核，"
                "不能签为已校定"
            )
        with _journal_db(self.journals) as db:
            db.execute(
                "UPDATE report_verifications SET usable=1 "
                "WHERE verification_id=?",
                (citation["verification_id"],),
            )
        citation["signed"] = True
        return citation

    def recheck(self, verification_id: int) -> dict[str, Any]:
        """对已落的校核记录复核：当前真源里该日志版本/哈希是否仍一致。"""
        with _journal_db(self.journals) as db:
            row = db.execute(
                "SELECT * FROM report_verifications WHERE verification_id=?",
                (verification_id,),
            ).fetchone()
            if row is None:
                raise LookupError(f"校核记录 {verification_id} 不存在")
            recorded = dict(row)
        view = self.journals.versioned_view(recorded["journal_id"])
        mode = self.journals.mode()
        if view is None:
            current_hash = None
            current_version = None
            matches = False
        else:
            current_hash = view["content_hash"]
            current_version = view["version"]
            matches = (
                current_hash == recorded["content_hash"]
                and current_version == recorded["journal_version"]
            )
        return {
            "verification_id": verification_id,
            "recorded": {
                "journal_id": recorded["journal_id"],
                "version": recorded["journal_version"],
                "content_hash": recorded["content_hash"],
                "fingerprint": recorded["journal_fingerprint"],
                "mode": recorded["mode"],
                "usable": bool(recorded["usable"]),
            },
            "current_mode": mode,
            "current_version": current_version,
            "current_hash": current_hash,
            "content_matches": matches,
            "fingerprint_matches": (
                view is not None
                and view["_fingerprint"] == recorded["journal_fingerprint"]
            ),
        }


class _journal_db:
    """小上下文管理器：给复用同一文件的 JournalStore 开一个提交事务。"""

    def __init__(self, journals: JournalStore):
        self.journals = journals

    def __enter__(self):
        self.db = self.journals.connect()
        self.db.execute("BEGIN IMMEDIATE")
        return self.db

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.db.commit()
        else:
            self.db.rollback()
        self.db.close()
        return False
