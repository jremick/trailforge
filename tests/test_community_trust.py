"""Operator-attested community grading, unmapped overlays, reports, and pack trust tests."""

from __future__ import annotations

import json
import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import Response
from fastapi.testclient import TestClient
from geoalchemy2.shape import from_shape
from shapely.geometry import LineString, Point
from sqlalchemy import Engine, create_engine, delete, func, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import trailforge.api.tracks as tracks_api
import trailforge.auth.community_trust as community_trust_module
import trailforge.grading.live as live_grading_module
import trailforge.packs.builder as pack_builder_module
from trailforge.api.main import create_app
from trailforge.api.tracks import get_track_details_batch
from trailforge.api.trips import get_unmapped_candidates_geojson
from trailforge.auth.cli import main as auth_cli
from trailforge.auth.security import create_access_token
from trailforge.config import get_settings
from trailforge.db.models import (
    ConditionReport,
    ConditionReportVote,
    OfflinePack,
    TelemetryObservation,
    Track,
    TrackSegment,
    TrackSegmentGrade,
    Trip,
    UnmappedTrackCandidate,
    User,
)
from trailforge.db.session import get_db
from trailforge.grading.live import LIVE_FORMULA_VERSION
from trailforge.matching.contribution_keys import (
    ContributionKeyUnavailable,
    contribution_key_id,
)
from trailforge.matching.privacy import compute_contribution_hash
from trailforge.mcp.tools import _tool_list_regions_and_packs
from trailforge.packs.builder import (
    STATIC_PACK_TELEMETRY_POLICY,
    _write_region_snapshot_streaming,
)
from trailforge.packs.catalog import get_pack_region, list_pack_regions
from trailforge.reports.queries import _with_vote_assessment, serialize_condition_report


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _SequenceSession:
    """Minimal session stub returning pre-canned execute() batches and capturing SQL."""

    def __init__(self, batches: list[list[Any]]) -> None:
        self._batches = iter(batches)
        self.statements: list[Any] = []

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> _FakeResult:
        self.statements.append(statement)
        return _FakeResult(next(self._batches, []))


def test_serialize_condition_report_handles_mixed_naive_and_aware_timestamps() -> None:
    now_aware = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    naive_created = datetime(2026, 11, 20, 12, 0)
    aware_confirmed = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)

    report_naive = ConditionReport(
        id=uuid4(),
        user_id=uuid4(),
        report_type="locked_gate",
        severity="impassable",
        status="active",
        description="# Padlocked Gate\nMain access gate locked at ridge.",
        confirm_count=1,
        resolve_count=0,
        observed_at=None,
        created_at=naive_created,
        updated_at=naive_created,
    )
    payload_a = serialize_condition_report(
        report_naive,
        lon=148.11,
        lat=-36.58,
        author_display_name="Member A",
        eligible_confirm_count=1,
        last_confirmed_at=aware_confirmed,
        now=now_aware,
    )
    assert payload_a["last_confirmed_at"] == "2026-11-27T12:00:00Z"
    assert payload_a["freshness_score"] > 0.95
    assert payload_a["expires_at"] is not None

    report_aware = ConditionReport(
        id=uuid4(),
        user_id=uuid4(),
        report_type="locked_gate",
        severity="impassable",
        status="active",
        description="Gate padlocked",
        confirm_count=1,
        resolve_count=0,
        observed_at=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
        created_at=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
        updated_at=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
    )
    payload_b = serialize_condition_report(
        report_aware,
        lon=148.11,
        lat=-36.58,
        author_display_name="Member B",
        eligible_confirm_count=1,
        last_confirmed_at=datetime(2026, 11, 27, 12, 0),
        now=now_aware,
    )
    assert payload_b["last_confirmed_at"] == "2026-11-27T12:00:00Z"
    assert payload_b["expires_at"] == payload_a["expires_at"]


def test_vote_assessment_lateral_uses_voter_alias_and_unmapped_gates_before_limit() -> None:
    base_stmt = select(ConditionReport).join(User, ConditionReport.user_id == User.id)
    voted_stmt = _with_vote_assessment(
        base_stmt, include_resolved=False, include_vote_assessment=True
    )
    compiled_votes = str(
        voted_stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": False})
    )
    assert "JOIN users AS voter ON voter.id = condition_report_votes.user_id" in compiled_votes
    assert "voter.is_active IS true" in compiled_votes
    assert "condition_report_votes.created_at >= voter.community_trusted_at" in compiled_votes

    capture_db = _SequenceSession([[]])
    response = Response()
    fc = get_unmapped_candidates_geojson(response=response, limit=50, db=capture_db)  # type: ignore[arg-type]
    assert fc == {"type": "FeatureCollection", "features": []}
    assert response.headers["Cache-Control"] == "no-store"
    assert len(capture_db.statements) == 1

    compiled_unmapped = str(
        capture_db.statements[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": False}
        )
    )
    # Attestation, consent, and active-user checks must happen inside the LIMIT subquery
    # so unattested or revoked uploads cannot crowd out attested contributors before grouping.
    limit_idx = compiled_unmapped.index("LIMIT")
    group_idx = compiled_unmapped.index("GROUP BY")
    assert limit_idx < group_idx
    inner_sql = compiled_unmapped[:limit_idx]
    assert "JOIN trips" in inner_sql
    assert "JOIN users ON users.id = trips.user_id" in inner_sql
    assert "users.is_active IS true" in inner_sql
    assert "trips.created_at >= users.community_trusted_at" in inner_sql
    assert "unmapped_track_candidates.created_at >= users.community_trusted_at" in inner_sql


def test_inline_pack_snapshot_streaming_disables_vote_assessment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    region = get_pack_region("australian-alps")
    snapshot_path = tmp_path / "snapshot.json"
    captured_batch_calls: list[dict[str, Any]] = []

    def _fake_batch(
        session: Any,
        track_ids: list[str],
        *,
        include_community: bool = True,
        include_vote_assessment: bool = True,
    ) -> list[Any]:
        captured_batch_calls.append(
            {
                "track_ids": list(track_ids),
                "include_community": include_community,
                "include_vote_assessment": include_vote_assessment,
            }
        )
        return []

    def _fake_aux(
        session: Any,
        fh: Any,
        *,
        env_geom: Any,
        track_id_set: set[str],
        counts: dict[str, int],
        include_community: bool = True,
    ) -> None:
        fh.write(',"counts":{}}')

    monkeypatch.setattr(tracks_api, "get_track_details_batch", _fake_batch)
    monkeypatch.setattr(pack_builder_module, "_stream_region_auxiliary_sections", _fake_aux)

    _write_region_snapshot_streaming(
        _SequenceSession([]),  # type: ignore[arg-type]
        region,
        snapshot_path,
        version="2026.11.28",
        generated_at="2026-11-28T00:00:00Z",
        include_community=True,
        track_ids=["trk_inline_1"],
    )
    assert captured_batch_calls == [
        {
            "track_ids": ["trk_inline_1"],
            "include_community": True,
            "include_vote_assessment": False,
        }
    ]

    # Also verify get_track_details_batch forwards include_vote_assessment to get_reports_for_tracks
    captured_report_flags: list[bool] = []
    gate_warning = {
        "id": str(uuid4()),
        "report_type": "locked_gate",
        "is_gate_warning": True,
        "effective_status": "active",
    }

    def _spy_reports(
        db: Any,
        track_ids: list[str],
        *,
        include_resolved: bool = False,
        include_vote_assessment: bool = True,
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        captured_report_flags.append(include_vote_assessment)
        warnings = [] if include_vote_assessment else [gate_warning]
        return {
            tid: {"condition_reports": warnings, "community_gate_warnings": warnings}
            for tid in track_ids
        }

    monkeypatch.setattr(tracks_api, "_load_closures_by_track", lambda db, ids: {})
    monkeypatch.setattr(tracks_api, "get_reports_for_tracks", _spy_reports)
    monkeypatch.setattr(
        tracks_api,
        "get_live_summaries_for_tracks",
        lambda db, ids, *, include_community=True: {},
    )

    def _make_track_db() -> _SequenceSession:
        trk = Track(
            track_id="trk_inline_1",
            name="Davies Plain Track",
            alt_names=[],
            state="VIC",
            primary_source="osm",
            has_osm_source=True,
            trail_class="4wd_track",
            is_vehicular=True,
            total_length_m=1200.0,
            elev_min_m=900.0,
            elev_max_m=1100.0,
            elev_gain_m=200.0,
            max_slope_deg=14.0,
            waterway_crossing_count=0,
            is_active=True,
        )
        return _SequenceSession([[(trk, None, 148.1, -36.6, 148.2, -36.5)], [], [], [], []])

    offline_details = get_track_details_batch(
        _make_track_db(),  # type: ignore[arg-type]
        ["trk_inline_1"],
        include_vote_assessment=False,
    )
    live_details = get_track_details_batch(
        _make_track_db(),  # type: ignore[arg-type]
        ["trk_inline_1"],
    )
    assert captured_report_flags == [False, True]
    assert len(offline_details) == 1
    assert offline_details[0].community_gate_warnings == [gate_warning]
    assert live_details[0].community_gate_warnings == []


def test_auth_cli_community_trust_lifecycle_and_missing_key_fallback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE users (
                    id CHAR(32) PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role VARCHAR(16) NOT NULL DEFAULT 'member',
                    is_active BOOLEAN NOT NULL DEFAULT 1,
                    token_version INTEGER NOT NULL DEFAULT 1,
                    disabled_at DATETIME,
                    invited_by_code VARCHAR(64),
                    ui_preferences JSON NOT NULL DEFAULT '{}',
                    community_trusted_at DATETIME,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )

    t1 = datetime(2026, 11, 28, 1, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 28, 2, 0, tzinfo=UTC)
    clock_values = iter([t1, t2])

    class _SqliteClockSession(Session):
        def scalar(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
            if "clock_timestamp" in str(statement):
                return next(clock_values)
            return super().scalar(statement, *args, **kwargs)

    lock_calls: list[Session] = []
    clear_calls: list[Session] = []
    monkeypatch.setattr(
        live_grading_module, "lock_community_grading", lambda sess: lock_calls.append(sess)
    )
    monkeypatch.setattr(
        live_grading_module, "clear_all_community_grades", lambda sess: clear_calls.append(sess)
    )

    def _raise_missing_key(_session: Session) -> None:
        raise ContributionKeyUnavailable

    monkeypatch.setattr(
        community_trust_module, "require_complete_contribution_keyring", _raise_missing_key
    )

    with _SqliteClockSession(engine) as db:
        active_user = User(
            id=uuid4(),
            email="attested-member@example.test",
            display_name="Active Member",
            password_hash="offline-fixture",
            role="member",
            is_active=True,
        )
        inactive_user = User(
            id=uuid4(),
            email="suspended-member@example.test",
            display_name="Suspended Member",
            password_hash="offline-fixture",
            role="member",
            is_active=False,
        )
        db.add_all([active_user, inactive_user])
        db.commit()

        assert auth_cli(["community-trust", "grant", "--email", "not-an-email"], session=db) == 2
        assert (
            auth_cli(["community-trust", "grant", "--email", "missing@example.test"], session=db)
            == 1
        )
        assert (
            auth_cli(["community-trust", "grant", "--email", inactive_user.email], session=db) == 1
        )
        db.refresh(inactive_user)
        assert inactive_user.community_trusted_at is None

        capsys.readouterr()
        assert (
            auth_cli(
                ["community-trust", "grant", "--email", active_user.email, "--json"], session=db
            )
            == 0
        )
        granted_payload = json.loads(capsys.readouterr().out)
        assert granted_payload == {
            "email": active_user.email,
            "role": "member",
            "community_trusted_at": "2026-11-28T01:00:00Z",
        }

        # Re-granting an already-attested account preserves the original cutoff timestamp.
        assert (
            auth_cli(
                ["community-trust", "grant", "--email", active_user.email, "--json"], session=db
            )
            == 0
        )
        repeated_payload = json.loads(capsys.readouterr().out)
        assert repeated_payload["community_trusted_at"] == "2026-11-28T01:00:00Z"

        # Revoking when a retained privacy key is unavailable clears materialized community grades.
        assert (
            auth_cli(
                ["community-trust", "revoke", "--email", active_user.email, "--json"], session=db
            )
            == 0
        )
        revoked_payload = json.loads(capsys.readouterr().out)
        assert revoked_payload["community_trusted_at"] is None
        assert len(lock_calls) == 1
        assert len(clear_calls) == 1

        # Second revoke is a no-op and does not re-lock or re-clear grades.
        assert (
            auth_cli(["community-trust", "revoke", "--email", active_user.email], session=db) == 0
        )
        assert len(lock_calls) == 1
        assert len(clear_calls) == 1


def test_mcp_list_regions_and_packs_hides_stale_and_invalidated_packs() -> None:
    regions = list_pack_regions()[:5]
    assert len(regions) == 5
    rev_match = uuid.uuid4()
    rev_stale = uuid.uuid4()
    rev_current = uuid.uuid4()

    packs = [
        OfflinePack(
            pack_id=regions[0].region_id,
            name=regions[0].name,
            version="2026.11.28",
            vector_pmtiles_path="vector.pmtiles",
            snapshot_json_path="snapshot.json",
            size_bytes=1024,
            status="ready",
            community_telemetry_policy=STATIC_PACK_TELEMETRY_POLICY,
        ),
        OfflinePack(
            pack_id=regions[1].region_id,
            name=regions[1].name,
            version="2026.11.20",
            vector_pmtiles_path="vector.pmtiles",
            snapshot_json_path="snapshot.json",
            size_bytes=2048,
            status="ready",
            community_telemetry_policy="static_v1",
        ),
        OfflinePack(
            pack_id=regions[2].region_id,
            name=regions[2].name,
            version="2026.11.20",
            vector_pmtiles_path="vector.pmtiles",
            snapshot_json_path="snapshot.json",
            size_bytes=4096,
            status="ready",
            community_telemetry_policy="live_v2",
            community_telemetry_revision=rev_match,
        ),
        OfflinePack(
            pack_id=regions[3].region_id,
            name=regions[3].name,
            version="2026.11.28",
            vector_pmtiles_path="vector.pmtiles",
            snapshot_json_path="snapshot.json",
            size_bytes=8192,
            status="ready",
            community_telemetry_policy=LIVE_FORMULA_VERSION,
            community_telemetry_revision=rev_match,
        ),
        OfflinePack(
            pack_id=regions[4].region_id,
            name=regions[4].name,
            version="2026.11.27",
            vector_pmtiles_path="vector.pmtiles",
            snapshot_json_path="snapshot.json",
            size_bytes=16384,
            status="ready",
            community_telemetry_policy=LIVE_FORMULA_VERSION,
            community_telemetry_revision=rev_stale,
        ),
    ]
    revisions = [
        (regions[2].region_id, rev_match),
        (regions[3].region_id, rev_match),
        (regions[4].region_id, rev_current),
    ]
    result = _tool_list_regions_and_packs(_SequenceSession([packs, revisions]), {})  # type: ignore[arg-type]
    assert result.isError is False
    assert result.structuredContent is not None
    by_id = {item["region_id"]: item for item in result.structuredContent["regions"]}

    assert by_id[regions[0].region_id]["pack_status"] == "ready"
    assert by_id[regions[0].region_id]["pack_size_bytes"] == 1024
    assert by_id[regions[1].region_id]["pack_status"] == "not_built"
    assert by_id[regions[1].region_id]["pack_size_bytes"] is None
    assert by_id[regions[2].region_id]["pack_status"] == "not_built"
    assert by_id[regions[2].region_id]["pack_size_bytes"] is None
    assert by_id[regions[3].region_id]["pack_status"] == "ready"
    assert by_id[regions[3].region_id]["pack_size_bytes"] == 8192
    assert by_id[regions[4].region_id]["pack_status"] == "not_built"
    assert by_id[regions[4].region_id]["pack_size_bytes"] is None


@pytest.mark.integration
def test_only_current_attestation_can_influence_persisted_grades(postgis_engine: Engine) -> None:
    track_id = f"trk_trust_{uuid4().hex}"
    segment_id = f"seg_trust_{uuid4().hex}"
    fixture_id = uuid4().hex[:10]
    now = datetime.now(UTC)
    geom = from_shape(LineString([(148.11, -36.58), (148.111, -36.58)]), srid=4326)
    key = get_settings().privacy_secret_key
    owners = [
        User(
            id=uuid4(),
            email=f"community-trust-{fixture_id}-{idx}@example.test",
            display_name=f"Fixture Member {idx}",
            password_hash="offline-fixture",
            role="member",
            is_active=True,
        )
        for idx in range(4)
    ]
    operator = User(
        id=uuid4(),
        email=f"community-trust-operator-{fixture_id}@example.test",
        display_name="Fixture Operator",
        password_hash="offline-fixture",
        role="admin",
        is_active=True,
    )

    with Session(postgis_engine) as db:
        admin_headers = {
            "Authorization": f"Bearer {create_access_token(str(operator.id), operator.email)}"
        }

        def add_observation(owner: User, *, speed_kmh: float) -> None:
            trip_id, nonce = uuid4(), uuid4()
            db.add(Trip(
                id=trip_id,
                user_id=owner.id,
                visibility="community_anonymous",
                contribution_nonce=nonce,
                contribution_key_id=contribution_key_id(key),
                community_consent_confirmed=True,
                vehicle_capability_class="Touring 4WD",
                raw_geom=geom,
            ))
            db.add(TelemetryObservation(
                segment_id=segment_id,
                contribution_hash=compute_contribution_hash(key, trip_id, nonce),
                vehicle_capability_class="Touring 4WD",
                direction="forward",
                observed_at=now,
                observed_date=now.date(),
                traversal_duration_s=20,
                avg_speed_kmh=speed_kmh,
                match_confidence=0.9,
                matched_point_count=5,
            ))

        db.add_all([operator, *owners, Track(
            track_id=track_id,
            name=f"Attested Tour {fixture_id}",
            state="VIC",
            primary_source="osm",
            trail_class="4wd_track",
        )])
        db.flush()
        db.add(TrackSegment(
            segment_id=segment_id,
            track_id=track_id,
            geom=geom,
            geom_fingerprint=uuid4().hex,
            start_node_key=f"attested_start_{fixture_id}",
            end_node_key=f"attested_end_{fixture_id}",
            length_m=90,
            bearing_deg=90,
            state="VIC",
            primary_source="osm",
            trail_class="4wd_track",
            is_active=True,
            is_vehicular=True,
        ))
        db.flush()
        db.add(TrackSegmentGrade(
            segment_id=segment_id,
            baseline_grade="Medium",
            baseline_score=42,
            baseline_breakdown={},
            effective_grade="Medium",
        ))
        db.flush()
        for owner in owners:
            add_observation(owner, speed_kmh=2)
        db.commit()

        app = create_app()

        def override_db() -> Generator[Session, None, None]:
            yield db

        app.dependency_overrides[get_db] = override_db

        try:
            with TestClient(app) as client:
                def recompute() -> TrackSegmentGrade:
                    response = client.post("/api/grading/recompute", headers=admin_headers, json={})
                    assert response.status_code == 200, response.text
                    grade = db.get(TrackSegmentGrade, segment_id)
                    assert grade is not None
                    return grade

                def attest(action: str, owner: User) -> None:
                    assert auth_cli(
                        ["community-trust", action, "--email", owner.email], session=db
                    ) == 0
                    assert owner.role == "member"

                assert recompute().sample_count == 0
                for owner in owners[:3]:
                    attest("grant", owner)
                assert recompute().sample_count == 0

                for owner in owners[:3]:
                    add_observation(owner, speed_kmh=20)
                add_observation(owners[3], speed_kmh=1)
                db.commit()
                grade = recompute()
                assert grade.sample_count == 3
                assert grade.avg_speed_kmh == 20

                attest("revoke", owners[0])
                grade = db.get(TrackSegmentGrade, segment_id)
                assert grade is not None and grade.sample_count == 0
                assert grade.live_breakdown is None and grade.avg_speed_kmh is None
                assert db.scalar(select(func.count()).where(
                    TelemetryObservation.segment_id == segment_id
                )) == 8

                attest("grant", owners[0])
                assert recompute().sample_count == 0
                add_observation(owners[0], speed_kmh=20)
                db.commit()
                assert recompute().sample_count == 3

                suspension = client.patch(
                    f"/api/admin/users/{owners[1].id}",
                    headers=admin_headers,
                    json={"is_active": False},
                )
                assert suspension.status_code == 200, suspension.text
                grade = db.get(TrackSegmentGrade, segment_id)
                assert grade is not None and grade.sample_count == 0
                assert owners[1].community_trusted_at is None
        finally:
            db.rollback()
            db.execute(delete(TelemetryObservation).where(
                TelemetryObservation.segment_id == segment_id
            ))
            db.execute(delete(TrackSegmentGrade).where(TrackSegmentGrade.segment_id == segment_id))
            db.execute(delete(TrackSegment).where(TrackSegment.segment_id == segment_id))
            db.execute(delete(Track).where(Track.track_id == track_id))
            fixture_users = [operator.id, *(owner.id for owner in owners)]
            db.execute(delete(User).where(User.id.in_(fixture_users)))
            db.commit()


@pytest.mark.integration
def test_unmapped_overlay_and_inline_pack_batch_enforce_trust_policy(
    postgis_engine: Engine,
) -> None:
    track_id = f"trk_unm_trust_{uuid4().hex}"
    segment_id = f"seg_unm_trust_{uuid4().hex}"
    fixture_id = uuid4().hex[:10]
    now = datetime.now(UTC)
    spur_geom = from_shape(LineString([(148.21, -36.62), (148.215, -36.62)]), srid=4326)
    gate_geom = from_shape(Point(148.212, -36.62), srid=4326)
    key = get_settings().privacy_secret_key
    owners = [
        User(
            id=uuid4(),
            email=f"unm-trust-{fixture_id}-{idx}@example.test",
            display_name=f"Unmapped Member {idx}",
            password_hash="offline-fixture",
            role="member",
            is_active=True,
        )
        for idx in range(4)
    ]

    with Session(postgis_engine) as db:
        created_trip_ids: list[uuid.UUID] = []
        created_hashes: list[str] = []
        report_id = uuid4()

        def add_unmapped(owner: User, *, at: datetime) -> None:
            trip_id, nonce = uuid4(), uuid4()
            contrib_hash = compute_contribution_hash(key, trip_id, nonce)
            created_trip_ids.append(trip_id)
            created_hashes.append(contrib_hash)
            db.add(
                Trip(
                    id=trip_id,
                    user_id=owner.id,
                    visibility="community_anonymous",
                    contribution_nonce=nonce,
                    contribution_key_id=contribution_key_id(key),
                    community_consent_confirmed=True,
                    vehicle_capability_class="Touring 4WD",
                    raw_geom=spur_geom,
                    created_at=at,
                )
            )
            db.add(
                UnmappedTrackCandidate(
                    contribution_hash=contrib_hash,
                    vehicle_capability_class="Touring 4WD",
                    geom=spur_geom,
                    length_m=450.0,
                    observed_date=at.date(),
                    created_at=at,
                )
            )

        db.add_all(
            [
                *owners,
                Track(
                    track_id=track_id,
                    name=f"Unmapped Trust Spur {fixture_id}",
                    state="VIC",
                    primary_source="osm",
                    trail_class="4wd_track",
                ),
            ]
        )
        db.flush()
        db.add(
            TrackSegment(
                segment_id=segment_id,
                track_id=track_id,
                geom=spur_geom,
                geom_fingerprint=uuid4().hex,
                start_node_key=f"unm_start_{fixture_id}",
                end_node_key=f"unm_end_{fixture_id}",
                length_m=90,
                bearing_deg=90,
                state="VIC",
                primary_source="osm",
                trail_class="4wd_track",
                is_active=True,
                is_vehicular=True,
            )
        )
        db.flush()
        db.add(
            ConditionReport(
                id=report_id,
                user_id=owners[0].id,
                track_id=track_id,
                segment_id=segment_id,
                report_type="locked_gate",
                severity="impassable",
                status="active",
                description="# Locked Ridge Gate\nPadlocked forestry gate.",
                geom=gate_geom,
                confirm_count=0,
                resolve_count=3,
                observed_at=now,
                created_at=now,
            )
        )
        db.flush()

        # Pre-attestation uploads never corroborate the public unmapped overlay.
        db_now = db.scalar(select(func.clock_timestamp()))
        assert db_now is not None
        before_grant = db_now - timedelta(minutes=5)
        for owner in owners:
            add_unmapped(owner, at=before_grant)
        db.commit()

        app = create_app()

        def override_db() -> Generator[Session, None, None]:
            yield db

        app.dependency_overrides[get_db] = override_db

        try:
            with TestClient(app) as client:
                assert client.get("/api/telemetry/unmapped").json()["features"] == []

                for owner in owners[:3]:
                    assert (
                        auth_cli(
                            ["community-trust", "grant", "--email", owner.email], session=db
                        )
                        == 0
                    )
                # Still hidden because existing uploads predate attestation.
                assert client.get("/api/telemetry/unmapped").json()["features"] == []

                after_grant = db.scalar(select(func.clock_timestamp())) + timedelta(seconds=1)
                for owner in owners:
                    add_unmapped(owner, at=after_grant)
                for owner in owners[:3]:
                    db.add(
                        ConditionReportVote(
                            report_id=report_id,
                            user_id=owner.id,
                            vote_type="resolved",
                            created_at=after_grant,
                        )
                    )
                db.commit()

                # Three active attested contributors corroborate the grid cell.
                assert len(client.get("/api/telemetry/unmapped").json()["features"]) == 1

                # Live batch hides vote-resolved gate warning; inline pack batch preserves it.
                live_batch = get_track_details_batch(db, [track_id])
                offline_batch = get_track_details_batch(
                    db, [track_id], include_vote_assessment=False
                )
                assert live_batch[0].community_gate_warnings == []
                assert [w["id"] for w in offline_batch[0].community_gate_warnings] == [
                    str(report_id)
                ]

                # Revoking one contributor immediately removes the unmapped cell.
                assert (
                    auth_cli(
                        ["community-trust", "revoke", "--email", owners[0].email], session=db
                    )
                    == 0
                )
                assert client.get("/api/telemetry/unmapped").json()["features"] == []

                # Re-granting + fresh upload restores it; suspending removes it immediately.
                assert (
                    auth_cli(
                        ["community-trust", "grant", "--email", owners[0].email], session=db
                    )
                    == 0
                )
                regranted_at = db.scalar(select(func.clock_timestamp())) + timedelta(seconds=1)
                add_unmapped(owners[0], at=regranted_at)
                db.commit()
                assert len(client.get("/api/telemetry/unmapped").json()["features"]) == 1

                owners[1].is_active = False
                db.commit()
                assert client.get("/api/telemetry/unmapped").json()["features"] == []
        finally:
            db.rollback()
            db.execute(
                delete(ConditionReportVote).where(ConditionReportVote.report_id == report_id)
            )
            db.execute(delete(ConditionReport).where(ConditionReport.id == report_id))
            if created_hashes:
                db.execute(
                    delete(UnmappedTrackCandidate).where(
                        UnmappedTrackCandidate.contribution_hash.in_(created_hashes)
                    )
                )
            if created_trip_ids:
                db.execute(delete(Trip).where(Trip.id.in_(created_trip_ids)))
            db.execute(delete(TrackSegment).where(TrackSegment.segment_id == segment_id))
            db.execute(delete(Track).where(Track.track_id == track_id))
            db.execute(delete(User).where(User.id.in_([owner.id for owner in owners])))
            db.commit()
