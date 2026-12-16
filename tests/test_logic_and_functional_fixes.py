"""Regression tests for logic and functional fixes across categories, reliability, analytics, media, and push."""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.auth import create_access_token, hash_password
from backend.database import get_db
from backend.main import app
from backend.routers.incidents import EXPIRY_HOURS_PER_CATEGORY
from backend.services.confidence import (
    _resolve_video_preview_url,
    calculate_temporal_decay,
    evaluate_media_alignment,
)
from backend.services.push import (
    dispatch_incident_push_notifications,
    format_incident_push_payload,
)
from tests.test_category_reporting import _make_realistic_scene_b64


class InMemoryCursor:
    def __init__(self, items):
        self._items = items

    def sort(self, key, direction=1):
        reverse = direction == -1
        self._items = sorted(
            self._items,
            key=lambda x: x.get(key, datetime.min) if x.get(key) is not None else datetime.min,
            reverse=reverse,
        )
        return self

    def limit(self, n):
        self._items = self._items[:n]
        return self

    async def to_list(self, length=None):
        return list(self._items[:length] if length is not None else self._items)


class InMemoryCollection:
    def __init__(self):
        self.docs = []

    def _matches(self, doc, query):
        if not query:
            return True
        for k, v in query.items():
            if k == "$or":
                if not any(self._matches(doc, cond) for cond in v):
                    return False
            elif isinstance(v, dict):
                val = doc.get(k)
                for op, target in v.items():
                    if op == "$in" and val not in target:
                        return False
                    elif op == "$ne" and val == target:
                        return False
                    elif op == "$gte" and (val is None or val < target):
                        return False
                    elif op == "$lte" and (val is None or val > target):
                        return False
            elif doc.get(k) != v:
                return False
        return True

    def find(self, query=None):
        query = query or {}
        return InMemoryCursor([dict(d) for d in self.docs if self._matches(d, query)])

    async def find_one(self, query=None):
        query = query or {}
        for d in self.docs:
            if self._matches(d, query):
                return dict(d)
        return None

    async def insert_one(self, doc):
        self.docs.append(dict(doc))

    async def update_one(self, query, update, upsert=False):
        for idx, d in enumerate(self.docs):
            if self._matches(d, query):
                if "$set" in update:
                    self.docs[idx].update(update["$set"])
                return self.docs[idx]
        if upsert:
            new_doc = dict(query)
            if "$set" in update:
                new_doc.update(update["$set"])
            self.docs.append(new_doc)
            return new_doc
        return None

    async def count_documents(self, query=None):
        items = await self.find(query).to_list()
        return len(items)


class UnifiedMockDB:
    def __init__(self):
        self.users = InMemoryCollection()
        self.sessions = InMemoryCollection()
        self.incidents = InMemoryCollection()
        self.verifications = InMemoryCollection()
        self.authorities = InMemoryCollection()
        self.push_subscriptions = InMemoryCollection()


@pytest.fixture
def mock_db():
    db = UnifiedMockDB()
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    db.users.docs.append({
        "_id": "reporter-1",
        "id": "reporter-1",
        "name": "Reporter One",
        "email": "reporter1@example.com",
        "password_hash": hash_password("Secret123!"),
        "role": "citizen",
        "reliability_score": 3.0,
        "reliability_label": "New Member",
        "created_at": now,
    })
    db.users.docs.append({
        "_id": "voter-1",
        "id": "voter-1",
        "name": "Voter One",
        "email": "voter1@example.com",
        "password_hash": hash_password("Secret123!"),
        "role": "citizen",
        "reliability_score": 3.5,
        "reliability_label": "Active Contributor",
        "created_at": now,
    })
    db.users.docs.append({
        "_id": "officer-1",
        "id": "officer-1",
        "name": "Officer One",
        "email": "officer1@traffic.gov.in",
        "password_hash": hash_password("Officer123!"),
        "role": "official",
        "is_authority": True,
        "reliability_score": 5.0,
        "created_at": now,
    })
    return db


@pytest.fixture
def client(mock_db):
    app.dependency_overrides[get_db] = lambda: mock_db
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_frontend_categories_have_half_lives_expiry_and_heuristic():
    """Frontend categories (Congestion, Pothole / Road Damage, Fire, Local Event) must map properly."""
    now = datetime(2026, 12, 1, 12, 0, 0)

    # Half-lives: Congestion=90m, Fire=120m, Pothole / Road Damage=1440m (none default to 240m)
    assert calculate_temporal_decay("Congestion", now - timedelta(minutes=90), current_time=now) == pytest.approx(0.5, rel=0.01)
    assert calculate_temporal_decay("Fire", now - timedelta(minutes=120), current_time=now) == pytest.approx(0.5, rel=0.01)
    assert calculate_temporal_decay("Pothole / Road Damage", now - timedelta(minutes=1440), current_time=now) == pytest.approx(0.5, rel=0.01)

    for cat in ("Congestion", "Pothole / Road Damage", "Fire", "Local Event", "Pothole"):
        assert cat in EXPIRY_HOURS_PER_CATEGORY

    photo_b64 = _make_realistic_scene_b64()
    with patch("backend.services.confidence.get_gemini_api_key", return_value=""):
        for cat, desc in [
            ("Congestion", "Heavy peak hour congestion stretching down MG road"),
            ("Pothole / Road Damage", "Deep pothole damaging cars on main road"),
            ("Fire", "Vehicle fire and thick smoke on highway lane"),
            ("Local Event", "Large marathon crowd procession blocking avenue"),
        ]:
            score, _, details = evaluate_media_alignment(desc, [photo_b64], return_details=True, category=cat)
            assert score >= 0.80, f"Category {cat} scored too low: {details}"
            assert details["description_consistency"] == "verified_match"


def test_user_reliability_updates_on_verify_corroborate_and_false_alarm(client, mock_db):
    """Reporter and voter reliability scores must evolve dynamically without vote-flip farming."""
    rep_token = create_access_token({"sub": "reporter-1", "email": "reporter1@example.com"})
    voter_token = create_access_token({"sub": "voter-1", "email": "voter1@example.com"})
    officer_token = create_access_token({"sub": "officer-1", "email": "officer1@traffic.gov.in"})

    # 1. Reporter creates incident
    res_create = client.post(
        "/api/incidents",
        json={
            "category": "Congestion",
            "severity": "High",
            "description": "Severe congestion blocking two lanes near square",
            "location": "Palasia Square",
            "lat": 22.7244,
            "lng": 75.8839,
            "media_urls": [],
        },
        headers={"Authorization": f"Bearer {rep_token}"},
    )
    assert res_create.status_code == 201
    inc_id = res_create.json()["id"]

    # 2. Voter confirms -> reporter +0.08 (3.08), voter +0.02 (3.52)
    res_v1 = client.post(
        f"/api/incidents/{inc_id}/verify",
        json={"verdict": "confirm", "user_lat": 22.7244, "user_lng": 75.8839},
        headers={"Authorization": f"Bearer {voter_token}"},
    )
    assert res_v1.status_code == 201
    reporter = next(u for u in mock_db.users.docs if u["_id"] == "reporter-1")
    voter = next(u for u in mock_db.users.docs if u["_id"] == "voter-1")
    assert reporter["reliability_score"] == pytest.approx(3.08, abs=0.01)
    assert voter["reliability_score"] == pytest.approx(3.52, abs=0.01)

    # 3. Same voter repeats 'confirm' -> no farming change
    client.post(
        f"/api/incidents/{inc_id}/verify",
        json={"verdict": "confirm", "user_lat": 22.7244, "user_lng": 75.8839},
        headers={"Authorization": f"Bearer {voter_token}"},
    )
    reporter = next(u for u in mock_db.users.docs if u["_id"] == "reporter-1")
    assert reporter["reliability_score"] == pytest.approx(3.08, abs=0.01)

    # 4. Voter switches 'confirm' -> 'contradict' -> net delta -0.20 (2.88)
    client.post(
        f"/api/incidents/{inc_id}/verify",
        json={"verdict": "contradict", "user_lat": 22.7244, "user_lng": 75.8839},
        headers={"Authorization": f"Bearer {voter_token}"},
    )
    reporter = next(u for u in mock_db.users.docs if u["_id"] == "reporter-1")
    assert reporter["reliability_score"] == pytest.approx(2.88, abs=0.01)

    # 5. Another user corroborates within 100m -> reporter +0.10 (2.98)
    res_dup = client.post(
        "/api/incidents",
        json={
            "category": "Congestion",
            "severity": "High",
            "description": "Confirmed gridlock near Palasia junction",
            "location": "Palasia",
            "lat": 22.7245,
            "lng": 75.8840,
            "media_urls": [],
        },
        headers={"Authorization": f"Bearer {voter_token}"},
    )
    assert res_dup.status_code == 201
    assert res_dup.json()["id"] == inc_id
    assert res_dup.json()["isConsolidated"] is True
    reporter = next(u for u in mock_db.users.docs if u["_id"] == "reporter-1")
    assert reporter["reliability_score"] == pytest.approx(2.98, abs=0.01)

    # 6. Authority marks False Alarm -> reporter -0.35 (2.63)
    res_fa = client.patch(
        f"/api/incidents/{inc_id}/resolution",
        json={"status": "False Alarm", "resolution_notes": "Cleared by patrol"},
        headers={"Authorization": f"Bearer {officer_token}"},
    )
    assert res_fa.status_code == 200
    reporter = next(u for u in mock_db.users.docs if u["_id"] == "reporter-1")
    assert reporter["reliability_score"] == pytest.approx(2.63, abs=0.01)
    assert reporter["reliability_label"] == "Developing Trust"


def test_authority_endpoints_use_6_factor_confidence(client, mock_db):
    """Authority listing and resolution endpoints must match the 6-factor confidence engine."""
    officer_token = create_access_token({"sub": "officer-1", "email": "officer1@traffic.gov.in"})
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    mock_db.incidents.docs.append({
        "_id": "inc-auth-conf",
        "id": "inc-auth-conf",
        "category": "Accident",
        "severity": "High",
        "location": "Ring Road",
        "lat": 22.72,
        "lng": 75.86,
        "media_urls": ["https://example.com/crash.jpg"],
        "media_score": 0.90,
        "ai_authenticity_score": 90,
        "ai_verified": True,
        "report_count": 1,
        "reporter_reliability": 3.0,
        "is_active": 1,
        "status": "Active",
        "reported_at_full": now,
        "last_activity_at": now,
    })

    pub_res = client.get("/api/incidents/inc-auth-conf")
    auth_res = client.get("/api/incidents/authority/all", headers={"Authorization": f"Bearer {officer_token}"})
    assert pub_res.status_code == 200
    assert auth_res.status_code == 200

    pub_conf = pub_res.json()["confidence"]
    auth_conf = auth_res.json()[0]["confidence"]
    assert auth_conf == pub_conf
    assert auth_conf > 50  # 0.90 media score lifts confidence above legacy 50

    patch_res = client.patch(
        "/api/incidents/inc-auth-conf/resolution",
        json={"status": "Dispatched"},
        headers={"Authorization": f"Bearer {officer_token}"},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["confidence"] == pub_conf


def test_analytics_hotspots_and_trends_respect_days_filter(client, mock_db):
    """Hotspot and trend analytics must filter incidents according to the days query parameter."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    mock_db.incidents.docs.extend([
        {
            "_id": "inc-recent",
            "id": "inc-recent",
            "category": "Accident",
            "severity": "High",
            "location": "Ring Road",
            "lat": 22.72,
            "lng": 75.86,
            "confidence": 85,
            "is_active": 1,
            "status": "Active",
            "reported_at_full": now - timedelta(days=2),
        },
        {
            "_id": "inc-old",
            "id": "inc-old",
            "category": "Waterlogging",
            "severity": "Medium",
            "location": "MG Road",
            "lat": 22.725,
            "lng": 75.87,
            "confidence": 75,
            "is_active": 0,
            "status": "Resolved",
            "reported_at_full": now - timedelta(days=45),
        },
    ])

    h7 = client.get("/api/incidents/analytics/hotspots?days=7")
    h60 = client.get("/api/incidents/analytics/hotspots?days=60")
    assert h7.status_code == 200 and h60.status_code == 200
    assert h7.json()["total_analyzed"] == 1
    assert h60.json()["total_analyzed"] == 2

    t7 = client.get("/api/incidents/analytics/trends?days=7")
    t60 = client.get("/api/incidents/analytics/trends?days=60")
    assert t7.status_code == 200 and t60.status_code == 200
    assert t7.json()["total_incidents"] == 1
    assert t60.json()["total_incidents"] == 2


def test_video_media_verification_handles_data_uri_and_cloudinary_keyframe():
    """Video payloads must not crash Pillow image parsing and Cloudinary videos resolve to JPEG keyframes."""
    assert _resolve_video_preview_url(
        "https://res.cloudinary.com/demo/video/upload/v123/incident_clip.mp4"
    ) == "https://res.cloudinary.com/demo/video/upload/so_1/v123/incident_clip.jpg"

    valid_video_b64 = "data:video/mp4;base64," + base64.b64encode(b"ftypmp42" * 20).decode()
    score, _, details = evaluate_media_alignment(
        "Two cars collided on the highway blocking traffic",
        [valid_video_b64],
        return_details=True,
        category="Accident",
    )
    assert score >= 0.70
    assert details["description_consistency"] == "verified_match"

    tiny_video_b64 = "data:video/mp4;base64," + base64.b64encode(b"tiny").decode()
    bad_score, _, bad_details = evaluate_media_alignment(
        "Two cars collided on the highway",
        [tiny_video_b64],
        return_details=True,
        category="Accident",
    )
    assert bad_score == 0.0
    assert bad_details["evidence_quality"] == "synthetic_or_dummy"


def test_spatial_dispatcher_embeds_subscriber_coords_in_push_payload():
    """Push payloads sent to nearby subscribers must include subscriber lat/lng for lockscreen verify."""
    payload_direct = format_incident_push_payload(
        {"id": "inc-1", "category": "Accident", "location": "MG Road", "severity": "High"},
        distance_meters=150,
        subscriber_lat=22.7196,
        subscriber_lng=75.8577,
    )
    assert payload_direct["data"]["lat"] == pytest.approx(22.7196)
    assert payload_direct["data"]["lng"] == pytest.approx(75.8577)

    db = UnifiedMockDB()
    db.push_subscriptions.docs.append({
        "endpoint": "https://fcm.googleapis.com/fcm/send/sub-coords",
        "keys": {"p256dh": "k1", "auth": "a1"},
        "lat": 22.3048,
        "lng": 73.2061,
        "radius": 2.0,
        "user_id": "usr-sub",
    })
    incident = {
        "id": "inc-push-coords",
        "category": "Accident",
        "lat": 22.3026,
        "lng": 73.2061,
        "location": "Alkapuri Rd",
        "severity": "High",
    }
    with patch("backend.services.push.send_web_push") as mock_send:
        mock_send.return_value = {"success": True, "status_code": 201}
        sent = asyncio.run(dispatch_incident_push_notifications(db, incident))
        assert sent == 1
        _, sent_payload = mock_send.call_args[0]
        assert sent_payload["data"]["lat"] == pytest.approx(22.3048)
        assert sent_payload["data"]["lng"] == pytest.approx(73.2061)
