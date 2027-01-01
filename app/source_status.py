"""Is a source's data up to date? No HTTP code here."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi import status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Connection, func, select

from app.errors import ApiError
from app.models import ImportRun, RateObservation, Source

ADDIS_ABABA = ZoneInfo("Africa/Addis_Ababa")
SUCCESSFUL = ("success", "success_with_conflicts")


class SourceStatus(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "source_id": "nbe",
                    "last_attempt_at": "2026-01-07T15:00:00Z",
                    "last_success_at": "2026-01-07T15:00:02Z",
                    "last_status": "success",
                    "latest_effective_date": "2026-01-07",
                    "is_stale": False,
                }
            ]
        }
    )

    source_id: str
    last_attempt_at: datetime | None  # When the newest import started.
    last_success_at: datetime | None  # When the newest successful import ended.
    last_status: str | None  # running, success, success_with_conflicts or failed.
    latest_effective_date: date | None  # The date of the newest saved rate.
    is_stale: bool


def addis_ababa_date(moment: datetime) -> date:
    """The date in Addis Ababa at this moment. Ethiopia is 3 hours ahead of UTC."""
    return moment.astimezone(ADDIS_ABABA).date()


def today_in_addis_ababa() -> date:
    # NBE publishes on Ethiopian working days, so "today" means today there,
    # not in UTC or wherever the server runs.
    return addis_ababa_date(datetime.now(ADDIS_ABABA))


def is_stale(latest_effective_date: date | None, today: date, after_days: int) -> bool:
    """Stale if there are no rates, or the newest is more than after_days old."""
    if latest_effective_date is None:
        return True
    return (today - latest_effective_date).days > after_days


def source_status(
    connection: Connection, source_id: str, today: date, stale_after_days: int
) -> SourceStatus:
    if not connection.scalar(select(Source.id).where(Source.id == source_id)):
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            "SOURCE_NOT_FOUND",
            "No source has this ID.",
        )

    newest_run = connection.execute(
        select(ImportRun.started_at, ImportRun.status)
        .where(ImportRun.source_id == source_id)
        .order_by(ImportRun.started_at.desc(), ImportRun.id.desc())
        .limit(1)
    ).first()
    last_success_at = connection.scalar(
        select(func.max(ImportRun.finished_at)).where(
            ImportRun.source_id == source_id, ImportRun.status.in_(SUCCESSFUL)
        )
    )
    latest_effective_date = connection.scalar(
        select(func.max(RateObservation.effective_date)).where(
            RateObservation.source_id == source_id
        )
    )

    return SourceStatus(
        source_id=source_id,
        last_attempt_at=newest_run.started_at if newest_run else None,
        last_success_at=last_success_at,
        last_status=newest_run.status if newest_run else None,
        latest_effective_date=latest_effective_date,
        is_stale=is_stale(latest_effective_date, today, stale_after_days),
    )
