"""Architecture, performance (N+1 elimination, indexes, async I/O), and cleanup tests."""
import asyncio
import inspect
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.auth import create_access_token, hash_password
from backend.database import ensure_indexes, get_db
from backend.main import app
from backend.routers import location as location_router
from backend.services import confidence as confidence_service
from backend.services.rate_limit import rate_limiter

ROOT_DIR = Path(__file__).resolve().parent.parent


class TrackingCursor:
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


class TrackingCollection:
    def __init__(self):
        self.docs = []
        self.find_calls = 0
        self.count_calls = 0
        self.created_indexes = []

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
        self.find_calls += 1
        query = query or {}
        return TrackingCursor([dict(d) for d in self.docs if self._matches(d, query)])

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
        return None

    async def count_documents(self, query=None):
        self.count_calls += 1
        query = query or {}
        return sum(1 for d in self.docs if self._matches(d, query))

    async def create_index(self, keys, **kwargs):
        self.created_indexes.append((keys, kwargs))


class TrackingDB:
    def __init__(self):
        self.users = TrackingCollection()
        self.sessions = TrackingCollection()
        self.incidents = TrackingCollection()
        self.verifications = TrackingCollection()
        self.authorities = TrackingCollection()
        self.push_subscriptions = TrackingCollection()


def test_no_n_plus_one_verification_queries_across_incident_endpoints():
    db = TrackingDB()
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    db.users.docs.extend([
        {
            "_id": "cit-1",
            "id": "cit-1",
            "name": "Reporter One",
            "email": "r1@example.com",
            "password_hash": hash_password("Secret123!"),
            "role": "citizen",
            "reliability_score": 3.5,
            "created_at": now,
        },
        {
            "_id": "off-1",
            "id": "off-1",
            "name": "Officer One",
            "email": "off@traffic.gov.in",
            "password_hash": hash_password("Officer123!"),
            "role": "official",
            "is_authority": True,
            "reliability_score": 5.0,
            "created_at": now,
        },
    ])

    # Seed 6 incidents and verifications
    for idx in range(6):
        inc_id = f"inc-batch-{idx}"
        db.incidents.docs.append({
            "_id": inc_id,
            "id": inc_id,
            "category": "Congestion",
            "severity": "Medium",
            "description": f"Heavy congestion #{idx} near junction",
            "lat": 22.72 + idx * 0.002,
            "lng": 75.86 + idx * 0.002,
            "location": f"Stop {idx}",
            "status": "Active",
            "is_active": 1,
            "user_id": "cit-1",
            "reporter": "Reporter One",
            "reported_at_full": now,
            "last_activity_at": now,
            "confidence": 65,
        })
        db.verifications.docs.append({
            "_id": f"ver-{idx}",
            "incident_id": inc_id,
            "user_id": f"voter-{idx}",
            "verdict": "confirm",
            "created_at": now,
        })

    rate_limiter.reset()
    app.dependency_overrides[get_db] = lambda: db
    cit_headers = {"Authorization": f"Bearer {create_access_token({'sub': 'cit-1', 'role': 'citizen'})}"}
    off_headers = {"Authorization": f"Bearer {create_access_token({'sub': 'off-1', 'role': 'official'})}"}

    try:
        with TestClient(app) as client:
            for label, method, path, headers in [
                ("list", "GET", "/api/incidents", None),
                ("stats", "GET", "/api/incidents/stats/summary", None),
                ("nearby", "GET", "/api/incidents/nearby?lat=22.72&lng=75.86&radius=10", None),
                ("my_inc", "GET", "/api/incidents/my", cit_headers),
                ("authority", "GET", "/api/incidents/authority/all", off_headers),
                ("my_users", "GET", "/api/users/me/reports", cit_headers),
            ]:
                db.verifications.find_calls = 0
                db.verifications.count_calls = 0
                res = client.request(method, path, headers=headers)
                assert res.status_code == 200, f"{label}: {res.text}"
                assert db.verifications.find_calls == 1, f"{label} ran {db.verifications.find_calls} queries"
                assert db.verifications.count_calls == 0, f"{label} ran {db.verifications.count_calls} count calls"
                if label == "stats":
                    assert res.json()["verifiedToday"] == 6
                else:
                    assert len(res.json()) == 6
                    assert all(item["nearbyVerifications"] == 1 for item in res.json())
    finally:
        app.dependency_overrides.clear()
        rate_limiter.reset()


def test_startup_indexes_created_for_hot_collections():
    db = TrackingDB()
    asyncio.run(ensure_indexes(db))

    inc_keys = [keys for keys, _ in db.incidents.created_indexes]
    assert "id" in inc_keys
    assert [("is_active", 1), ("category", 1), ("lat", 1), ("lng", 1)] in inc_keys
    assert any(keys == "incident_id" for keys, _ in db.verifications.created_indexes)
    assert any(keys == "session_id" for keys, _ in db.sessions.created_indexes)
    assert any(keys == "endpoint" for keys, _ in db.push_subscriptions.created_indexes)
    assert any(keys == "email" for keys, _ in db.users.created_indexes)


def test_async_non_blocking_location_and_media_services():
    assert inspect.iscoroutinefunction(location_router._query_nominatim)
    assert inspect.iscoroutinefunction(location_router.search_location)
    assert inspect.iscoroutinefunction(location_router.reverse_geocode)
    assert "urllib.request" not in inspect.getsource(location_router)
    assert "requests" not in inspect.getsource(confidence_service)

    incidents_src = (ROOT_DIR / "backend" / "routers" / "incidents.py").read_text(encoding="utf-8")
    assert "run_in_threadpool" in incidents_src

    async def fake_query(url):
        return [
            {
                "display_name": "Async Test Junction, Metro City",
                "lat": "22.7250",
                "lon": "75.8800",
                "type": "junction",
                "importance": "0.9",
            }
        ]

    location_router._GEOCODE_CACHE.clear()
    with patch.object(location_router, "_query_nominatim", side_effect=fake_query):
        app.dependency_overrides[get_db] = lambda: TrackingDB()
        try:
            with TestClient(app) as client:
                res = client.get("/api/location/search?q=AsyncTestJunctionQuery")
                assert res.status_code == 200
                body = res.json()
                assert len(body) == 1
                assert body[0]["displayName"] == "Async Test Junction, Metro City"
        finally:
            app.dependency_overrides.clear()


def test_clutter_removed_docs_updated_and_ci_configured():
    assert not (ROOT_DIR / "its.db").exists()
    assert not (ROOT_DIR / "requirements.txt").exists()
    assert not (ROOT_DIR / "scratch" / "test_merged_functionality.py").exists()
    assert not (ROOT_DIR / "src" / "pages" / "AuthorityDashboardPage.jsx").exists()
    assert not (ROOT_DIR / "src" / "pages" / "AuthorityDashboardPage.css").exists()

    reqs = (ROOT_DIR / "backend" / "requirements.txt").read_text(encoding="utf-8")
    assert "google-generativeai" not in reqs
    assert "httpx" in reqs

    backend_md = (ROOT_DIR / "BACKEND.md").read_text(encoding="utf-8")
    assert "Motor" in backend_md and "MongoDB" in backend_md
    assert "SQLAlchemy" not in backend_md

    ci_yml = (ROOT_DIR / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "npm run lint" in ci_yml
    assert "npm run build" in ci_yml
    assert "pytest tests/" in ci_yml
