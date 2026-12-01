"""发掘日志迁移与田野报告校核接口。

资源路由 /api/{module} 完全保持原样；本路由只承载迁移状态机、报告校核引用
和原版本追溯。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.journal_store import fingerprint_of
from app.migration import (
    CutoverConflict,
    JournalMigration,
    MigrationError,
    MigrationInterrupted,
)
from app.report_verify import ReportVerificationService
from app.store import store

router = APIRouter(prefix="/api/journal-migration", tags=["发掘日志迁移"])

migration = JournalMigration(store.journals)
verification = ReportVerificationService(store.journals)


class BeginPayload(BaseModel):
    batch_size: int = Field(default=500, ge=1)
    fail_after: int | None = Field(default=None, ge=1)


class RollbackPayload(BaseModel):
    reason: str = "manual_rollback"


class CitationPayload(BaseModel):
    report_id: int
    journal_id: int


def _guard(call):
    try:
        return call()
    except MigrationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CutoverConflict as exc:
        raise HTTPException(
            status_code=409, detail={"message": str(exc), "conflicts": exc.detail}
        ) from exc
    except MigrationInterrupted as exc:
        # 中断是测试/演练的预期结果：checkpoint 已落盘，返回 202 而非 5xx。
        raise HTTPException(
            status_code=202,
            detail={"message": str(exc), "state": migration.status()},
        ) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/status")
def get_status() -> dict[str, Any]:
    return migration.status()


@router.post("/begin")
def begin(payload: BeginPayload) -> dict[str, Any]:
    return _guard(lambda: migration.begin_migration(
        batch_size=payload.batch_size, fail_after=payload.fail_after))


@router.post("/resume")
def resume(payload: BeginPayload) -> dict[str, Any]:
    return _guard(lambda: migration.resume_migration(
        batch_size=payload.batch_size, fail_after=payload.fail_after))


@router.post("/cutover")
def cutover() -> dict[str, Any]:
    return _guard(migration.finish_cutover)


@router.post("/rollback")
def rollback(payload: RollbackPayload) -> dict[str, Any]:
    return _guard(lambda: migration.rollback(reason=payload.reason))


@router.get("/fingerprint")
def fingerprint() -> dict[str, Any]:
    """当前真源表示的整模块指纹，供外部确认看到的是同一份数据。"""
    return {
        "mode": store.journals.mode(),
        "fingerprint": fingerprint_of(store.rows("daily_journal")),
        "rows": len(store.rows("daily_journal")),
    }


@router.get("/trace/{entry_id}")
def trace(entry_id: int) -> dict[str, Any]:
    return migration.trace(entry_id)


@router.post("/verifications")
def create_verification(payload: CitationPayload) -> dict[str, Any]:
    return _guard(lambda: verification.cite(
        report_id=payload.report_id, journal_id=payload.journal_id))


@router.post("/verifications/sign")
def sign_verification(payload: CitationPayload) -> dict[str, Any]:
    return _guard(lambda: verification.sign(
        report_id=payload.report_id, journal_id=payload.journal_id))


@router.get("/verifications")
def list_verifications(report_id: int | None = None) -> dict[str, Any]:
    return {"items": store.journals.verifications(report_id)}


@router.get("/verifications/{verification_id}/recheck")
def recheck_verification(verification_id: int) -> dict[str, Any]:
    return _guard(lambda: verification.recheck(verification_id))
