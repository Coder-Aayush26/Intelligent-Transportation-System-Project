"""Comprehensive verification tests for all 6 Essential ITS features."""
import base64
import io
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.auth import create_access_token, hash_password
from backend.database import get_db
from backend.main import app
from backend.services.confidence import sanitize_image_bytes, sanitize_uploaded_media_urls
from backend.services.rate_limit import rate_limiter
from tests.test_category_reporting import _make_realistic_scene_b64

ROOT_DIR = Path(__file__).resolve().parent.parent


class InMemoryCursor:
    def __init__(self, items):
        self._items = list(items)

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
                if "$inc" in update:
                    for fk, fv in update["$inc"].items():
                        self.docs[idx][fk] = self.docs[idx].get(fk, 0) + fv
                return self.docs[idx]
        if upsert:
            new_doc = dict(query)
            if "$set" in update:
                new_doc.update(update["$set"])
            self.docs.append(new_doc)
            return new_doc
        return None

    async def delete_many(self, query=None):
        query = query or {}
        self.docs = [d for d in self.docs if not self._matches(d, query)]

    async def count_documents(self, query=None):
        items = await self.find(query).to_list()
        return len(items)


class EssentialMockDB:
    def __init__(self):
        self.users = InMemoryCollection()
        self.sessions = InMemoryCollection()
        self.incidents = InMemoryCollection()
        self.verifications = InMemoryCollection()
        self.authorities = InMemoryCollection()
        self.push_subscriptions = InMemoryCollection()


@pytest.fixture
def mock_db():
    db = EssentialMockDB()
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    db.users.docs.extend([
        {
            "_id": "cit-1",
            "id": "cit-1",
            "name": "Reporter One",
            "email": "rep1@example.com",
            "password_hash": hash_password("Secret123!"),
            "role": "citizen",
            "reliability_score": 3.0,
            "created_at": now,
        },
        {
            "_id": "cit-2",
            "id": "cit-2",
            "name": "Reporter Two",
            "email": "rep2@example.com",
            "password_hash": hash_password("Secret123!"),
            "role": "citizen",
            "reliability_score": 3.4,
            "created_at": now,
        },
        {
            "_id": "off-1",
            "id": "off-1",
            "name": "Officer One",
            "email": "off1@traffic.gov.in",
            "password_hash": hash_password("Officer123!"),
            "role": "official",
            "is_authority": True,
            "reliability_score": 5.0,
            "created_at": now,
        },
    ])
    return db


@pytest.fixture
def client(mock_db):
    rate_limiter.reset()
    app.dependency_overrides[get_db] = lambda: mock_db
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.clear()
    rate_limiter.reset()


def _auth_header(uid: str, role: str = "citizen"):
    tok = create_access_token({"sub": uid, "role": role})
    return {"Authorization": f"Bearer {tok}"}


def _make_exif_jpeg_b64(width: int = 1920, height: int = 1080) -> str:
    """Create a realistic JPEG containing EXIF Make/Model/GPS metadata at oversized resolution."""
    base_b64 = _make_realistic_scene_b64()
    raw = base64.b64decode(base_b64.split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as src:
        resized = src.convert("RGB").resize((width, height))
        exif = Image.Exif()
        exif[0x010F] = "SecretPhoneCorp"   # Make
        exif[0x0110] = "TrackerCam X9"     # Model
        exif[0x8298] = "Private User GPS"  # Copyright
        buf = io.BytesIO()
        resized.save(buf, format="JPEG", quality=85, exif=exif.tobytes())
        encoded = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"


def test_exif_stripping_and_resizing_on_sanitize_and_incident_upload(client, mock_db):
    exif_data_uri = _make_exif_jpeg_b64(1920, 1080)

    # Verify original test payload actually carries EXIF + >1280px before sanitization
    orig_bytes = base64.b64decode(exif_data_uri.split(",", 1)[1])
    with Image.open(io.BytesIO(orig_bytes)) as orig_img:
        assert orig_img.size == (1920, 1080)
        assert len(orig_img.getexif()) >= 2

    # Direct sanitizer check
    sanitized_bytes, mime = sanitize_image_bytes(orig_bytes, max_dimension=1280)
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(sanitized_bytes)) as clean_img:
        assert max(clean_img.size) == 1280
        assert clean_img.size == (1280, 720)
        assert len(clean_img.getexif()) == 0

    # End-to-end POST /incidents strips EXIF and resizes before MongoDB insert
    with patch(
        "backend.routers.incidents.evaluate_media_alignment",
        return_value=(
            0.85,
            "Verified road scene",
            {
                "score": 0.85,
                "assessment": "Verified road scene",
                "detected_scene": "Highway collision",
                "evidence_quality": "strong",
                "description_consistency": "verified_match",
                "is_real_world_scene": True,
                "is_traffic_road_context": True,
                "reasoning": "Verified road scene",
            },
        ),
    ), patch("backend.services.push.dispatch_incident_push_notifications"):
        res = client.post(
            "/api/incidents",
            headers=_auth_header("cit-1"),
            json={
                "category": "Accident",
                "severity": "High",
                "description": "Two cars blocking left lane near junction",
                "lat": 35.6812,
                "lng": 139.7671,
                "location": "Tokyo Station",
                "media_urls": [exif_data_uri],
            },
        )
    assert res.status_code == 201, res.text
    stored_doc = mock_db.incidents.docs[0]
    stored_uri = stored_doc["media_urls"][0]
    assert stored_uri.startswith("data:image/jpeg;base64,")
    persisted_bytes = base64.b64decode(stored_uri.split(",", 1)[1])
    with Image.open(io.BytesIO(persisted_bytes)) as persisted_img:
        assert persisted_img.size == (1280, 720)
        assert len(persisted_img.getexif()) == 0


def test_rate_limiting_across_auth_incidents_and_verify(client, mock_db):
    # 1. /auth/verify-authority limit is 10 per 60s
    for i in range(10):
        res = client.post(
            "/api/auth/verify-authority",
            json={"passkey": "WRONG-KEY", "department": "Traffic", "badge_id": f"B-{i}"},
        )
        assert res.status_code in (401, 403)
    blocked = client.post(
        "/api/auth/verify-authority",
        json={"passkey": "WRONG-KEY", "department": "Traffic", "badge_id": "B-11"},
    )
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers

    # 2. /auth/login limit is 20 per 60s
    rate_limiter.reset()
    for _ in range(20):
        res = client.post(
            "/api/auth/login",
            json={"email": "rep1@example.com", "password": "WrongPassword!"},
        )
        assert res.status_code == 401
    login_blocked = client.post(
        "/api/auth/login",
        json={"email": "rep1@example.com", "password": "WrongPassword!"},
    )
    assert login_blocked.status_code == 429

    # 3. POST /incidents limit is 30 per 60s
    rate_limiter.reset()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for _ in range(30):
        rate_limiter.check("create_incident:testclient", 30, 60)
    inc_blocked = client.post(
        "/api/incidents",
        headers=_auth_header("cit-1"),
        json={
            "category": "Congestion",
            "severity": "Medium",
            "description": "Heavy jam approaching toll plaza",
            "lat": 37.7749,
            "lng": -122.4194,
            "location": "Civic Center",
            "media_urls": [_make_realistic_scene_b64()],
        },
    )
    assert inc_blocked.status_code == 429

    # 4. POST /incidents/{id}/verify limit is 40 per 60s
    rate_limiter.reset()
    mock_db.incidents.docs.append({
        "_id": "inc-rate-1",
        "id": "inc-rate-1",
        "category": "Congestion",
        "severity": "Medium",
        "description": "Traffic backup",
        "lat": 37.7749,
        "lng": -122.4194,
        "location": "Market St",
        "status": "Active",
        "is_active": 1,
        "confidence": 65,
        "reported_at": now,
        "last_activity_at": now,
    })
    for _ in range(40):
        rate_limiter.check("verify_incident:testclient", 40, 60)
    verify_blocked = client.post(
        "/api/incidents/inc-rate-1/verify",
        headers=_auth_header("cit-2"),
        json={"verdict": "confirm"},
    )
    assert verify_blocked.status_code == 429


def test_city_agnostic_corridor_analytics(client, mock_db):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # Seed clusters in Tokyo and San Francisco (zero Indore incidents)
    mock_db.incidents.docs.extend([
        {
            "_id": "tok-1",
            "id": "tok-1",
            "category": "Accident",
            "severity": "Critical",
            "description": "Multi-car crash near Marunouchi exit",
            "lat": 35.6812,
            "lng": 139.7671,
            "location": "Tokyo Marunouchi Corridor",
            "status": "Active",
            "is_active": 1,
            "confidence": 88,
            "reported_at": now,
        },
        {
            "_id": "tok-2",
            "id": "tok-2",
            "category": "Congestion",
            "severity": "High",
            "description": "Gridlock at Yaesu north ramp",
            "lat": 35.6835,
            "lng": 139.7702,
            "location": "Tokyo Marunouchi Corridor",
            "status": "Active",
            "is_active": 1,
            "confidence": 79,
            "reported_at": now,
        },
        {
            "_id": "sf-1",
            "id": "sf-1",
            "category": "Waterlogging",
            "severity": "High",
            "description": "Flooded underpass on Market St",
            "lat": 37.7749,
            "lng": -122.4194,
            "location": "Market St Civic Center",
            "status": "Active",
            "is_active": 1,
            "confidence": 84,
            "reported_at": now,
        },
    ])

    res = client.get("/api/incidents/analytics/hotspots?hours=24&city_filter=false")
    assert res.status_code == 200, res.text
    data = res.json()
    corridors = data["corridors"]
    assert len(corridors) == 2

    names = [c["name"] for c in corridors]
    assert any("Tokyo" in n or "Marunouchi" in n for n in names)
    assert any("Market St" in n for n in names)
    # No hardcoded Indore fallback corridors injected
    assert not any("Indore" in n or "Vijay Nagar" in n or "Rajwada" in n for n in names)

    tokyo_corridor = next(c for c in corridors if "Tokyo" in c["name"] or "Marunouchi" in c["name"])
    assert tokyo_corridor["incident_count"] == 2
    assert len(tokyo_corridor["coordinates"]) >= 2
    assert tokyo_corridor["danger_score"] >= 60
    assert tokyo_corridor["recommendation"]


def test_incident_audit_log_and_clearance_proof_photo(client, mock_db):
    scene_b64 = _make_realistic_scene_b64()
    exif_clearance_uri = _make_exif_jpeg_b64(1600, 900)

    with patch(
        "backend.routers.incidents.evaluate_media_alignment",
        return_value=(
            0.85,
            "Clear road photo",
            {
                "score": 0.85,
                "assessment": "Clear road photo",
                "detected_scene": "Blocked urban street",
                "evidence_quality": "strong",
                "description_consistency": "verified_match",
                "is_real_world_scene": True,
                "is_traffic_road_context": True,
                "reasoning": "Clear road photo",
            },
        ),
    ), patch("backend.services.push.dispatch_incident_push_notifications"):
        create_res = client.post(
            "/api/incidents",
            headers=_auth_header("cit-1"),
            json={
                "category": "Road Blockage",
                "severity": "High",
                "description": "Fallen tree blocking eastbound lane",
                "lat": 19.0760,
                "lng": 72.8777,
                "location": "Bandra Link Rd",
                "media_urls": [scene_b64],
            },
        )
        assert create_res.status_code == 201
        inc = create_res.json()
        inc_id = inc["id"]
        assert len(inc["auditLog"]) == 1
        assert inc["auditLog"][0]["action"] == "Reported"
        assert inc["auditLog"][0]["status"] == "Active"

        # Second citizen submits corroborating report within 100m
        corrob_res = client.post(
            "/api/incidents",
            headers=_auth_header("cit-2"),
            json={
                "category": "Road Blockage",
                "severity": "High",
                "description": "Tree trunk blocking traffic near BKC signal",
                "lat": 19.0763,
                "lng": 72.8779,
                "location": "Bandra Link Rd",
                "media_urls": [scene_b64],
            },
        )
        assert corrob_res.status_code == 201
        corrob = corrob_res.json()
        assert corrob["id"] == inc_id
        assert len(corrob["auditLog"]) == 2
        assert corrob["auditLog"][-1]["action"].startswith("Corroborated")

    # Officer dispatches and resolves with EXIF-tagged clearance proof photo
    patch_res = client.patch(
        f"/api/incidents/{inc_id}/resolution",
        headers=_auth_header("off-1", role="official"),
        json={
            "status": "Resolved",
            "action_taken": "Municipal tree cutting crew cleared lane",
            "assigned_unit": "UNIT-MUM-04",
            "resolution_notes": "Both lanes reopened to traffic.",
            "clearance_photo_url": exif_clearance_uri,
            "is_active": False,
        },
    )
    assert patch_res.status_code == 200, patch_res.text
    resolved = patch_res.json()
    assert resolved["status"] == "Resolved"
    assert len(resolved["resolutionMediaUrls"]) == 1
    proof_uri = resolved["resolutionMediaUrls"][0]
    proof_bytes = base64.b64decode(proof_uri.split(",", 1)[1])
    with Image.open(io.BytesIO(proof_bytes)) as proof_img:
        assert max(proof_img.size) == 1280
        assert len(proof_img.getexif()) == 0

    assert len(resolved["auditLog"]) == 3
    last_entry = resolved["auditLog"][-1]
    assert last_entry["actor"] == "Officer One"
    assert last_entry["actorRole"] == "authority"
    assert last_entry["status"] == "Resolved"
    assert len(last_entry["mediaUrls"]) == 1

    # Also test verify endpoint attaches sanitized clearance proof photo and appends audit log
    with patch(
        "backend.routers.incidents.evaluate_media_alignment",
        return_value=(
            0.88,
            "Clear road photo",
            {"score": 0.88, "assessment": "Clear road photo", "evidence_quality": "strong"},
        ),
    ), patch("backend.services.push.dispatch_incident_push_notifications"):
        sec_res = client.post(
            "/api/incidents",
            headers=_auth_header("cit-1"),
            json={
                "category": "Congestion",
                "severity": "Medium",
                "description": "Heavy signal congestion along link road",
                "lat": 19.1200,
                "lng": 72.9000,
                "location": "Eastern Express",
                "media_urls": [scene_b64],
            },
        )
        assert sec_res.status_code == 201
        sec_id = sec_res.json()["id"]

    ver_res = client.post(
        f"/api/incidents/{sec_id}/verify",
        headers=_auth_header("off-1", role="official"),
        json={
            "verdict": "resolve",
            "comment": "Junction cleared by patrol unit",
            "proof_photo_url": exif_clearance_uri,
        },
    )
    assert ver_res.status_code == 201, ver_res.text
    detail_after = client.get(f"/api/incidents/{sec_id}")
    assert detail_after.status_code == 200
    detail_json = detail_after.json()
    assert detail_json["status"] == "Resolved"
    assert len(detail_json["resolutionMediaUrls"]) == 1
    assert any("Resolved" in (entry.get("action", "") + entry.get("status", "")) for entry in detail_json["auditLog"])


def test_route_polyline_hazard_matching_in_node():
    script = """
import assert from 'node:assert/strict';
import {
  distancePointToSegmentMeters,
  distancePointToPolylineMeters,
  checkRouteIncidents,
  evaluateMonitoredRoutes,
} from './src/services/favoritesStorage.js';

// Straight ~10km corridor from west (22.70, 75.80) to east (22.70, 75.90)
const polyline = [
  [22.70, 75.80],
  [22.70, 75.85],
  [22.70, 75.90],
];

// Hazard at corridor midpoint + ~200m north (0.0018 deg lat ≈ 200m), ~5km from both endpoints!
const nearPolylineDist = distancePointToPolylineMeters(22.7018, 75.85, polyline);
assert.ok(nearPolylineDist > 180 && nearPolylineDist < 220, `Expected ~200m, got ${nearPolylineDist}`);

// Hazard 900m north of corridor
const farPolylineDist = distancePointToPolylineMeters(22.7081, 75.85, polyline);
assert.ok(farPolylineDist > 850 && farPolylineDist < 950, `Expected ~900m, got ${farPolylineDist}`);

const route = {
  id: 'r-home-work',
  name: 'Home -> Work',
  from: 'West Hub',
  to: 'East Park',
  fromCoords: { lat: 22.70, lng: 75.80 },
  toCoords: { lat: 22.70, lng: 75.90 },
  notify: true,
};

const mutedRoute = { ...route, id: 'r-muted', name: 'Muted Route', notify: false };

const incidents = [
  { id: 'inc-hit', status: 'Active', coords: { lat: 22.7018, lng: 75.85 } },
  { id: 'inc-far', status: 'Active', coords: { lat: 22.7081, lng: 75.85 } },
  { id: 'inc-resolved', status: 'Resolved', coords: { lat: 22.7005, lng: 75.85 } },
];

const hits = checkRouteIncidents(route, incidents, 450, polyline);
assert.deepEqual(hits.map((h) => h.id), ['inc-hit']);

const evaluations = await evaluateMonitoredRoutes(
  incidents,
  450,
  [
    { ...route, polyline },
    { ...mutedRoute, polyline },
  ]
);
assert.equal(evaluations.length, 1);
assert.equal(evaluations[0].route.id, 'r-home-work');
assert.equal(evaluations[0].count, 1);
console.log(JSON.stringify({ nearPolylineDist: Math.round(nearPolylineDist), matched: hits.length }));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout.strip())
    assert out["matched"] == 1
    assert 180 <= out["nearPolylineDist"] <= 220


def test_offline_queue_and_service_worker_caching_and_flush():
    script = """
import assert from 'node:assert/strict';
import {
  clearOfflineReports,
  enqueueOfflineReport,
  getPendingOfflineReports,
  flushOfflineReports,
  isRetryableOfflineError,
} from './src/services/offlineQueue.js';

await clearOfflineReports();

assert.equal(isRetryableOfflineError({ isNetworkError: true }), true);
assert.equal(isRetryableOfflineError({ status: 400 }), false);
assert.equal(isRetryableOfflineError({ status: 503 }), true);

await enqueueOfflineReport({ category: 'Accident', description: 'First offline report' });
await enqueueOfflineReport({ category: 'Waterlogging', description: 'Invalid payload test' });
let pending = await getPendingOfflineReports();
assert.equal(pending.length, 2);

// Simulate transient network failure: item #1 stays queued
const transientRes = await flushOfflineReports(async () => {
  const err = new Error('Failed to fetch');
  err.name = 'TypeError';
  throw err;
});
assert.equal(transientRes.synced, 0);
assert.equal(transientRes.remaining, 2);

// Simulate recovery where #1 succeeds and #2 permanently fails HTTP 400 validation
let callIdx = 0;
const recoveredRes = await flushOfflineReports(async () => {
  callIdx += 1;
  if (callIdx === 2) {
    const err = new Error('Rejected');
    err.status = 400;
    throw err;
  }
  return { id: 'ok' };
});
assert.equal(recoveredRes.synced, 1);
assert.equal(recoveredRes.dropped, 1);
assert.equal(recoveredRes.remaining, 0);
console.log('offline-queue-ok');
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "offline-queue-ok" in proc.stdout

    sw_content = (ROOT_DIR / "public" / "sw.js").read_text(encoding="utf-8")
    for token in [
        "its-shell-v1",
        "its-tiles-v1",
        "tile.openstreetmap.org",
        "fetch",
        "sync",
        "its-sync-reports",
        "ITS_FLUSH_OFFLINE_QUEUE",
        "push",
        "notificationclick",
        "requireInteraction: true",
    ]:
        assert token in sw_content
