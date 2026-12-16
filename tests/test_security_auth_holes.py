"""Security regression tests verifying auth hardening, RBAC isolation, and secret hygiene."""
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.auth import _resolve_jwt_secret, create_access_token, hash_password
from backend.database import get_db
from backend.main import app
from backend.services.rate_limit import rate_limiter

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
                if "$regex" in v:
                    import re
                    flags = re.IGNORECASE if "i" in str(v.get("$options", "")) else 0
                    if val is None or not re.search(v["$regex"], str(val), flags):
                        return False
                for op, target in v.items():
                    if op in ("$regex", "$options"):
                        continue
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
        return InMemoryCursor([dict(d) for d in self.docs if self._matches(d, query or {})])

    async def find_one(self, query=None):
        for d in self.docs:
            if self._matches(d, query or {}):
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

    async def delete_one(self, query):
        for idx, d in enumerate(self.docs):
            if self._matches(d, query):
                self.docs.pop(idx)
                return

    async def count_documents(self, query=None):
        return len(await self.find(query).to_list())


class SecurityMockDB:
    def __init__(self):
        self.users = InMemoryCollection()
        self.sessions = InMemoryCollection()
        self.incidents = InMemoryCollection()
        self.verifications = InMemoryCollection()
        self.authorities = InMemoryCollection()
        self.push_subscriptions = InMemoryCollection()


@pytest.fixture
def sec_client(monkeypatch):
    db = SecurityMockDB()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    real_pw = "StrongPass!987"
    officer_pw = "OfficerVault!456"

    db.users.docs.extend([
        {
            "_id": "usr-demo",
            "id": "usr-demo",
            "name": "demo_tester",
            "full_name": "Demo Tester",
            "email": "demo_tester@example.com",
            "password_hash": hash_password(real_pw),
            "role": "citizen",
            "is_authority": False,
            "reliability_score": 3.5,
            "created_at": now,
        },
        {
            "_id": "usr-aayush",
            "id": "usr-aayush",
            "name": "Aayush",
            "full_name": "Aayush",
            "email": "aayush_cit@example.com",
            "password_hash": hash_password(real_pw),
            "role": "citizen",
            "is_authority": False,
            "reliability_score": 4.0,
            "created_at": now,
        },
        {
            "_id": "auth-officer-01",
            "id": "auth-officer-01",
            "user_id": "auth-officer-01",
            "name": "Officer Sharma",
            "full_name": "Officer Sharma",
            "email": "sharma@traffic.gov.in",
            "password_hash": hash_password(officer_pw),
            "role": "official",
            "is_authority": True,
            "reliability_score": 5.0,
            "created_at": now,
        },
    ])
    db.authorities.docs.append({
        "_id": "auth-officer-01",
        "id": "auth-officer-01",
        "user_id": "auth-officer-01",
        "officer_id": "IND-TP-01",
        "badge_number": "IND-TP-01",
        "name": "Officer Sharma",
        "full_name": "Officer Sharma",
        "email": "sharma@traffic.gov.in",
        "password_hash": hash_password(officer_pw),
        "role": "official",
        "is_authority": True,
        "created_at": now,
        "last_active": now,
    })
    db.incidents.docs.append({
        "_id": "inc-sec-1",
        "id": "inc-sec-1",
        "category": "Accident",
        "severity": "High",
        "description": "Vehicle stall on arterial bridge lane",
        "lat": 22.7196,
        "lng": 75.8577,
        "location": "Bridge",
        "status": "Active",
        "is_active": 1,
        "confidence": 65,
        "user_id": "usr-aayush",
        "reporter": "Aayush",
        "reported_at_full": now,
        "last_activity_at": now,
    })

    monkeypatch.delenv("DEMO_MODE", raising=False)
    monkeypatch.delenv("AUTHORITY_PASSKEYS", raising=False)
    rate_limiter.reset()
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as tc:
        yield tc, db, real_pw, officer_pw
    app.dependency_overrides.clear()
    rate_limiter.reset()


def test_login_blocks_demo_substring_and_universal_password_bypasses(sec_client, monkeypatch):
    client, _db, real_pw, _officer_pw = sec_client

    # Substring identifiers & universal backdoor passwords MUST fail with 401
    for ident in ("demo_tester", "aayush", "auth-officer-01"):
        for bad_pw in ("wrong-pass", "password", "password123"):
            res = client.post("/api/auth/login", json={"identifier": ident, "password": bad_pw})
            assert res.status_code == 401, f"{ident} unexpectedly logged in with {bad_pw}"

    # Missing identifier containing admin/official must fail when DEMO_MODE is off
    for spoof_ident in ("fake_admin", "official_tester", "demo_guest"):
        res = client.post("/api/auth/login", json={"identifier": spoof_ident, "password": "anything"})
        assert res.status_code == 401

    # Valid bcrypt password works normally
    ok = client.post("/api/auth/login", json={"identifier": "demo_tester@example.com", "password": real_pw})
    assert ok.status_code == 200
    assert ok.json()["user"]["isAuthority"] is False

    # Explicit DEMO_MODE=true allows ephemeral guest citizen ONLY, never authority
    monkeypatch.setenv("DEMO_MODE", "true")
    demo_res = client.post("/api/auth/login", json={"identifier": "demo_admin_user", "password": "x"})
    assert demo_res.status_code == 200
    assert demo_res.json()["user"]["isAuthority"] is False
    assert demo_res.json()["user"]["role"] == "citizen"


def test_email_and_name_substrings_never_grant_authority_privileges(sec_client):
    client, _db, _real_pw, _officer_pw = sec_client

    # Register with enticing substrings in email/name
    reg = client.post(
        "/api/auth/register",
        json={
            "name": "admin",
            "email": "super.official.its-admin@police.gov.in",
            "password": "CitizenStrongPassword!1",
        },
    )
    assert reg.status_code == 201, reg.text
    reg_data = reg.json()
    assert reg_data["user"]["isAuthority"] is False
    assert reg_data["user"]["role"] == "citizen"

    headers = {"Authorization": f"Bearer {reg_data['access_token']}"}
    assert client.get("/api/users/me", headers=headers).json()["role"] == "citizen"
    assert client.get("/api/incidents/authority/all", headers=headers).status_code == 403
    assert client.patch(
        "/api/incidents/inc-sec-1/resolution",
        headers=headers,
        json={"status": "Resolved", "is_active": False},
    ).status_code == 403
    assert client.get("/api/auth/authority-personnel", headers=headers).status_code == 403

    # Missing DB record fallback token also stays strictly citizen
    ghost_tok = create_access_token({"sub": "nonexistent-uid", "name": "official", "email": "admin@gov.in"})
    ghost_headers = {"Authorization": f"Bearer {ghost_tok}"}
    assert client.get("/api/incidents/authority/all", headers=ghost_headers).status_code == 403


def test_verify_incident_ignores_client_user_id_spoofing(sec_client):
    client, db, _real_pw, _officer_pw = sec_client

    # 1. Unauthenticated resolve spoof attempting to pass officer's user_id MUST fail 401
    spoof_resolve = client.post(
        "/api/incidents/inc-sec-1/verify",
        json={"verdict": "resolve", "user_id": "auth-officer-01"},
    )
    assert spoof_resolve.status_code == 401
    inc = next(i for i in db.incidents.docs if i["id"] == "inc-sec-1")
    assert inc["status"] == "Active"

    # 2. Unauthenticated confirm carrying payload.user_id MUST ignore payload.user_id
    anon_confirm = client.post(
        "/api/incidents/inc-sec-1/verify",
        json={"verdict": "confirm", "user_id": "auth-officer-01"},
    )
    assert anon_confirm.status_code == 201
    last_verif = db.verifications.docs[-1]
    assert last_verif["user_id"] is None
    reporter = next(u for u in db.users.docs if u["_id"] == "usr-aayush")
    assert reporter["reliability_score"] == 4.0


def test_passkey_validation_console_unlock_and_personnel_rbac(sec_client, monkeypatch):
    client, _db, real_pw, officer_pw = sec_client

    # Legacy hardcoded client/server passkeys MUST fail when AUTHORITY_PASSKEYS is unset
    cit_tok = create_access_token({"sub": "usr-demo", "email": "demo_tester@example.com"})
    cit_headers = {"Authorization": f"Bearer {cit_tok}"}
    for legacy_key in ("ITS-OFFICIAL-2025", "ADMIN2025", "OFFICIAL123"):
        r = client.post("/api/auth/verify-authority", headers=cit_headers, json={"passkey": legacy_key})
        assert r.status_code == 403

    # Configure real server passkey
    monkeypatch.setenv("AUTHORITY_PASSKEYS", "SERVER-SECRET-PASS-2026")
    rate_limiter.reset()

    # Old default password "Official@2025" CANNOT hijack existing officer even with valid passkey
    hijack_attempt = client.post(
        "/api/auth/authority-login",
        json={
            "identifier": "sharma@traffic.gov.in",
            "password": "Official@2025",
            "passkey": "SERVER-SECRET-PASS-2026",
        },
    )
    assert hijack_attempt.status_code == 401

    # Citizen cannot call unlock-console even with valid passkey
    assert client.post(
        "/api/auth/unlock-console",
        headers=cit_headers,
        json={"passkey": "SERVER-SECRET-PASS-2026"},
    ).status_code == 403

    # Officer logs in with real password + server passkey
    off_login = client.post(
        "/api/auth/authority-login",
        json={
            "identifier": "sharma@traffic.gov.in",
            "password": officer_pw,
            "passkey": "SERVER-SECRET-PASS-2026",
        },
    )
    assert off_login.status_code == 200, off_login.text
    off_headers = {"Authorization": f"Bearer {off_login.json()['access_token']}"}

    # Wrong passkey fails console unlock; valid server passkey succeeds
    assert client.post("/api/auth/unlock-console", headers=off_headers, json={"passkey": "WRONG"}).status_code == 403
    assert client.post(
        "/api/auth/unlock-console",
        headers=off_headers,
        json={"passkey": "SERVER-SECRET-PASS-2026"},
    ).status_code == 200

    # Officer CAN read /auth/authority-personnel
    pers = client.get("/api/auth/authority-personnel", headers=off_headers)
    assert pers.status_code == 200
    assert any(p["email"] == "sharma@traffic.gov.in" for p in pers.json())

    # Citizen attempting to hijack existing citizen account via authority-login with wrong pw fails
    assert real_pw != "bad"
    rate_limiter.reset()
    bad_link = client.post(
        "/api/auth/authority-login",
        json={
            "identifier": "demo_tester@example.com",
            "password": "WrongPassword!",
            "passkey": "SERVER-SECRET-PASS-2026",
        },
    )
    assert bad_link.status_code == 401


def test_no_hardcoded_secrets_or_passkeys_in_source_and_prod_jwt_guard(monkeypatch):
    # Production must fail fast without a strong JWT_SECRET
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("JWT_SECRET", raising=False)
    with pytest.raises(RuntimeError):
        _resolve_jwt_secret()

    monkeypatch.setenv("JWT_SECRET", "its-super-secret-key-change-in-production")
    with pytest.raises(RuntimeError):
        _resolve_jwt_secret()

    monkeypatch.setenv("JWT_SECRET", "prod-64-char-random-secret-key-verified")
    assert _resolve_jwt_secret() == "prod-64-char-random-secret-key-verified"

    # Ensure frontend bundle and source contain zero hardcoded passkeys or default officer passwords
    portal_src = (ROOT_DIR / "src" / "pages" / "AuthorityPortalPage.jsx").read_text(encoding="utf-8")
    for leaked in ("VALID_PASSKEYS", "ITS-OFFICIAL-2025", "ADMIN2025", "OFFICIAL123", "MP-TRAFFIC-2025", "INDORE-GOV", "Official@2025"):
        assert leaked not in portal_src
    assert "Official@2025" not in (ROOT_DIR / "src" / "api" / "users.js").read_text(encoding="utf-8")
    assert "Official@2025" not in (ROOT_DIR / "src" / "context" / "AuthContext.jsx").read_text(encoding="utf-8")

    # Verify .env.example documents required secrets
    env_example = (ROOT_DIR / ".env.example").read_text(encoding="utf-8")
    assert "JWT_SECRET=" in env_example
    assert "AUTHORITY_PASSKEYS=" in env_example
    assert "DEMO_MODE=" in env_example
