"""Transactional removal of a self-hosted account and its contributed data."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, load_only

from trailforge.db.models import (
    ConditionReport,
    ConditionReportVote,
    PendingReportPhotoPurge,
    Trip,
    User,
)
from trailforge.matching.contribution_keys import (
    ContributionKeyUnavailable,
    trip_contribution_hash,
    withdraw_trip_contributions,
)
from trailforge.packs.builder import invalidate_all_pack_telemetry
from trailforge.reports.photos import (
    PhotoNotFoundError,
    PhotoPathTraversalError,
    resolve_photo_path,
)

logger = logging.getLogger(__name__)
PHOTO_URL_PREFIX = "/api/reports/photos/"


def delete_account_data(db: Session, user: User) -> None:
    """Lock the owner before reading children. FK cascades remove private data and grants."""
    original_version = user.token_version
    # Match the admin role-change endpoint's canonical lock order and lock the owner
    # FOR UPDATE, so a concurrent foreign-key insertion cannot escape cleanup.
    users = db.scalars(
        select(User)
        .where(or_(User.id == user.id, and_(User.role == "admin", User.is_active.is_(True))))
        .order_by(User.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    if user not in users or not user.is_active or user.token_version != original_version:
        raise HTTPException(status_code=409, detail="The signed-in account has changed")
    if user.role == "admin" and len(users) == 1:
        raise HTTPException(
            status_code=409, detail="Assign another active admin before deleting this account"
        )

    trips = db.scalars(
        select(Trip)
        .where(Trip.user_id == user.id)
        .options(load_only(Trip.id, Trip.contribution_key_id, Trip.contribution_nonce))
        .order_by(Trip.id)
        .with_for_update()
    ).all()
    try:
        hashes = [trip_contribution_hash(trip) for trip in trips]
    except ContributionKeyUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    withdraw_trip_contributions(db, hashes)

    voted_reports = select(ConditionReportVote.report_id).where(
        ConditionReportVote.user_id == user.id
    )
    reports = db.execute(
        select(ConditionReport.id, ConditionReport.user_id, ConditionReport.photo_url)
        .where(or_(ConditionReport.user_id == user.id, ConditionReport.id.in_(voted_reports)))
        .order_by(ConditionReport.id)
        .with_for_update()
    ).all()
    for report in reports:
        if (
            report.user_id == user.id
            and report.photo_url
            and report.photo_url.startswith(PHOTO_URL_PREFIX)
        ):
            filename = report.photo_url.removeprefix(PHOTO_URL_PREFIX)
            db.execute(
                insert(PendingReportPhotoPurge).values(filename=filename).on_conflict_do_nothing()
            )

    db.delete(user)
    db.flush()
    if reports:
        # Other users' reports survive. Keep their stored raw vote counts consistent
        # with the remaining votes, just as the voting endpoint does.
        for report in reports:
            if report.user_id == user.id:
                continue
            confirmed, resolved = db.execute(
                select(
                    func.count().filter(ConditionReportVote.vote_type == "confirm"),
                    func.count().filter(ConditionReportVote.vote_type == "resolved"),
                ).where(ConditionReportVote.report_id == report.id)
            ).one()
            db.execute(
                update(ConditionReport)
                .where(ConditionReport.id == report.id)
                .values(confirm_count=confirmed, resolve_count=resolved)
            )
        invalidate_all_pack_telemetry(db)
    db.commit()


def purge_deleted_report_photos(db: Session) -> None:
    """Finish committed file removals. Missing files make retry after a crash idempotent."""
    rows = db.scalars(
        select(PendingReportPhotoPurge)
        .where(PendingReportPhotoPurge.retry_at <= func.now())
        .order_by(PendingReportPhotoPurge.retry_at)
        .limit(100)
        .with_for_update(skip_locked=True)
    ).all()
    for row in rows:
        referenced = db.scalar(
            select(ConditionReport.id)
            .where(ConditionReport.photo_url == PHOTO_URL_PREFIX + row.filename)
            .limit(1)
        )
        if referenced is None:
            try:
                path, _ = resolve_photo_path(row.filename)
                path.unlink(missing_ok=True)
            except PhotoNotFoundError:
                pass
            except (OSError, PhotoPathTraversalError):
                logger.exception("Could not remove a deleted account's report attachment")
                row.retry_at = datetime.now(UTC) + timedelta(minutes=5)
                continue
        db.delete(row)
    db.commit()
