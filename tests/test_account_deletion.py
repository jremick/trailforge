"""Offline native account lifecycle, including withdrawal of personally contributed evidence."""

import io
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from trailforge.api.main import create_app
from trailforge.auth import deletion
from trailforge.auth.tokens import create_personal_access_token
from trailforge.config import get_settings
from trailforge.db.models import (
    ConditionReport,
    PendingReportPhotoPurge,
    PersonalAccessToken,
    Trip,
    UnmappedTrackCandidate,
    User,
    UserPin,
)
from trailforge.matching.contribution_keys import trip_contribution_hash

pytestmark = pytest.mark.integration


def test_native_account_removal_and_isolation(
    postgis_engine: Engine, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("TRAILFORGE_UPLOADS_DIR", str(tmp_path))
    monkeypatch.setenv("TRAILFORGE_REGISTRATION_MODE", "open")
    with TestClient(create_app()) as client:
        assert client.get("/api/auth/config").json()["account_deletion_enabled"]
        pw = "synthetic-test-password"

        def signup():
            response = client.post(
                "/api/auth/register",
                json={
                    "email": f"{uuid.uuid4()}@example.org",
                    "display_name": "Fixture",
                    "password": pw,
                },
            )
            assert response.status_code == 201
            client.cookies.clear()
            data = response.json()
            return {
                "Authorization": "Bearer " + data["access_token"],
                "X-TrailForge-Account": data["user"]["id"],
            }

        owner, other = signup(), signup()
        owner_id = uuid.UUID(owner["X-TrailForge-Account"])

        def remove(headers, password=pw):
            return client.request(
                "DELETE", "/api/auth/me", headers=headers, json={"password": password}
            )

        assert remove({}).status_code == 401
        assert remove({"Authorization": owner["Authorization"]}).status_code == 428
        assert (
            remove({**owner, "X-TrailForge-Account": other["X-TrailForge-Account"]}).status_code
            == 409
        )
        assert remove(owner, "incorrect").status_code == 403
        with Session(postgis_engine) as db:
            user = db.get(User, owner_id)
            assert user is not None
            pat = create_personal_access_token(
                db, user, name="delegated", scopes=["trailforge:read", "trailforge:write"]
            )
            assert (
                remove({**owner, "Authorization": f"Bearer {pat.plaintext_token}"}).status_code
                == 403
            )

        point = {"lon": 148.1, "lat": -36.55}
        for headers in (owner, other):
            assert (
                client.post(
                    "/api/pins", headers=headers, json={**point, "name": "Private pin"}
                ).status_code
                == 201
            )
        image = io.BytesIO()
        Image.new("RGB", (5, 5)).save(image, "PNG")
        report = {**point, "report_type": "fallen_tree", "notes": "Synthetic fixture"}
        own_report = client.post(
            "/api/reports",
            headers=owner,
            data=report,
            files={"photo": ("tree.png", image.getvalue(), "image/png")},
        )
        assert own_report.status_code == 201, own_report.text
        photo_url = own_report.json()["photo_url"]
        photo_path = tmp_path / photo_url.rsplit("/", 1)[-1]
        assert photo_path.is_file()
        other_report = client.post("/api/reports", headers=other, json=report)
        assert other_report.status_code == 201, other_report.text
        report_id = other_report.json()["id"]
        assert (
            client.post(
                f"/api/reports/{report_id}/vote", headers=owner, json={"vote": "confirm"}
            ).status_code
            == 200
        )
        # An off-network fixture must publish one anonymous unmapped candidate
        # for each owner, with both ends trimmed by the server.
        point_list = [
            {"lon": 150.0 + i / 1000, "lat": -36.55, "timestamp": f"2026-01-01T02:00:{i:02}Z"}
            for i in range(25)
        ]
        trip_keys = []
        for headers in (owner, other):
            trip = client.post(
                "/api/trips/mobile-sync",
                headers=headers,
                json={
                    "recording_source": "native_ios",
                    "points": point_list,
                    "visibility": "community_anonymous",
                    "confirm_community": True,
                },
            )
            assert trip.status_code == 201, trip.text
            data = trip.json()
            assert data["recording_source"] == "native_ios"
            assert data["unmapped_candidate_count"] >= 1
            assert data["raw_length_m"] - data["trimmed_length_m"] >= 499
            with Session(postgis_engine) as db:
                trip_keys.append(trip_contribution_hash(db.get(Trip, uuid.UUID(data["trip_id"]))))

        owner_key, other_key = trip_keys
        assert owner_key and other_key and owner_key != other_key
        candidates = select(UnmappedTrackCandidate.contribution_hash).where(
            UnmappedTrackCandidate.contribution_hash.in_(trip_keys)
        )

        # An operator must restore old privacy keys before any ownership or
        # attribution can be erased. Nothing is partially removed on this failure.
        with monkeypatch.context() as missing_key:
            missing_key.setenv("TRAILFORGE_PRIVACY_SECRET", "synthetic-key-replacement")
            missing_key.setenv("TRAILFORGE_PREVIOUS_PRIVACY_SECRETS", "[]")
            get_settings.cache_clear()
            assert remove(owner).status_code == 503
        get_settings.cache_clear()
        photo = client.get(photo_url)
        assert photo.status_code == 200
        assert photo.headers["cache-control"] == "no-store"
        with Session(postgis_engine) as db:
            assert db.get(User, owner_id) is not None
            assert set(db.scalars(candidates)) == {owner_key, other_key}

        # Simulate a temporarily unavailable upload volume across the DB commit.
        def offline_volume(_filename):
            raise OSError("synthetic unavailable volume")

        with monkeypatch.context() as failing_storage:
            failing_storage.setattr(deletion, "resolve_photo_path", offline_volume)
            deleted = remove(owner)
        assert deleted.status_code == 204, deleted.text
        assert not deleted.content
        assert "Max-Age=0" in deleted.headers["set-cookie"]
        assert remove(owner).status_code == 401
        assert client.get("/api/auth/me", headers=owner).json()["authenticated"] is False
        assert client.get("/api/pins", headers=other).json()[0]["name"] == "Private pin"
        assert photo_path.exists()
        assert client.get(photo_url).status_code == 404
        with Session(postgis_engine) as db:
            row = db.get(PendingReportPhotoPurge, photo_path.name)
            assert row is not None
            row.retry_at = datetime(2000, 1, 1, tzinfo=UTC)
            db.commit()
            deletion.purge_deleted_report_photos(db)
            assert db.get(PendingReportPhotoPurge, photo_path.name) is None
        assert not photo_path.exists()
        with Session(postgis_engine) as db:
            assert db.get(User, owner_id) is None
            for model in (Trip, UserPin, ConditionReport, PersonalAccessToken):
                assert db.scalar(select(model.id).where(model.user_id == owner_id)) is None
            assert db.get(ConditionReport, uuid.UUID(report_id)).confirm_count == 0
            assert set(db.scalars(candidates)) == {other_key}
        assert remove(other).status_code == 204


def test_final_active_admin_can_only_leave_after_transfer(postgis_engine: Engine) -> None:
    # The outer transaction isolates this test from other test-admin fixtures,
    # including the service's internal commit on successful deletion.
    with postgis_engine.connect() as conn:
        conn.begin()
        with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
            db.execute(update(User).where(User.role == "admin").values(role="member"))
            admins = [
                User(
                    email=f"{uuid.uuid4()}@example.org",
                    display_name="admin",
                    password_hash="fixture",
                    role="admin",
                    is_active=active,
                )
                for active in (True, False)
            ]
            db.add_all(admins)
            db.flush()
            with pytest.raises(HTTPException) as blocked:
                deletion.delete_account_data(db, admins[0])
            assert blocked.value.status_code == 409
            admins[1].is_active = True
            db.flush()
            original_id = admins[0].id
            deletion.delete_account_data(db, admins[0])
            assert db.get(User, original_id) is None
            assert db.get(User, admins[1].id).is_active
