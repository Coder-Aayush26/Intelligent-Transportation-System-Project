"""Auth router — register, login, session validation, and logout endpoints with MongoDB session storage."""
import hmac
import os
import re
import uuid
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from ..database import get_db
from ..auth import (
    hash_password,
    verify_password,
    create_access_token,
    decode_token,
    get_current_user,
    get_current_authority_user,
)
from ..services.rate_limit import rate_limit

AUTHORITY_ROLES = {"official", "admin", "authority", "traffic_police", "police", "operator"}


def _is_demo_mode() -> bool:
    """Only allow demo login convenience when explicitly enabled via DEMO_MODE=true."""
    return os.getenv("DEMO_MODE", "").strip().lower() in ("1", "true", "yes")


def _get_authority_passkeys() -> List[str]:
    """Load configured server-side authority passkeys from AUTHORITY_PASSKEYS."""
    raw = os.getenv("AUTHORITY_PASSKEYS", "")
    return [p.strip() for p in raw.split(",") if p.strip()]


def _verify_authority_passkey(entered: str) -> None:
    """Verify passkey in constant time against server-configured AUTHORITY_PASSKEYS."""
    passkeys = _get_authority_passkeys()
    candidate = (entered or "").strip()
    if not passkeys or not candidate or not any(hmac.compare_digest(candidate, valid) for valid in passkeys):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid security passkey. Official authority credentials required.",
        )

router = APIRouter(prefix="/auth", tags=["auth"])
bearer = HTTPBearer()


# ---------- request schemas ----------

class RegisterRequest(BaseModel):
    name: str
    email: str
    password: str
    lat: Optional[float] = None
    lng: Optional[float] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None


class LoginRequest(BaseModel):
    email: Optional[str] = None
    login_id: Optional[str] = None
    username: Optional[str] = None
    identifier: Optional[str] = None
    password: str
    lat: Optional[float] = None
    lng: Optional[float] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None


# ---------- response schemas ----------

class TokenResponse(BaseModel):
    access_token: str
    session_id: str
    token_type: str = "bearer"
    user: dict


# ---------- helpers ----------

def _safe_user(user: dict) -> dict:
    """Strip password hash before returning user to client."""
    user_lat = user.get("latitude") if user.get("latitude") is not None else user.get("lat")
    user_lng = user.get("longitude") if user.get("longitude") is not None else user.get("lng")
    role_val = str(user.get("role", "citizen")).lower()
    is_auth = bool(user.get("is_authority") is True or role_val in AUTHORITY_ROLES)
    return {
        "id": str(user.get("_id", "")),
        "name": user.get("name", ""),
        "fullName": user.get("full_name", user.get("name", "")),
        "email": user.get("email", ""),
        "avatarUrl": user.get("avatar_url") or user.get("avatarUrl") or None,
        "memberSince": user.get("member_since", ""),
        "reliabilityScore": user.get("reliability_score", 5.0 if is_auth else 3.0),
        "reliabilityLabel": user.get("reliability_label", "Verified Authority Officer" if is_auth else "New Member"),
        "latitude": float(user_lat) if user_lat is not None else None,
        "longitude": float(user_lng) if user_lng is not None else None,
        "lat": float(user_lat) if user_lat is not None else None,
        "lng": float(user_lng) if user_lng is not None else None,
        "location": user.get("location"),
        "lastKnownLocation": user.get("last_known_location"),
        "role": "official" if is_auth else user.get("role", "citizen"),
        "isAuthority": is_auth,
        "department": user.get("department") or user.get("authority_department") or "Indore Traffic Police Control Room",
        "badgeNumber": user.get("badge_number") or "IND-TP-01",
        "assignedUnit": user.get("assigned_unit") or "UNIT-TP-01",
        "rank": user.get("rank") or "Municipal Operations Officer",
        "status": user.get("status", "On Duty" if is_auth else "Active"),
    }


async def _create_user_session(db, user: dict) -> tuple[str, str]:
    """Insert an active session record in MongoDB and return (token, session_id)."""
    session_id = uuid.uuid4().hex
    now = datetime.utcnow()
    
    session_doc = {
        "_id": session_id,
        "session_id": session_id,
        "user_id": str(user["_id"]),
        "email": user.get("email", ""),
        "name": user.get("name", ""),
        "created_at": now,
        "last_active": now,
        "is_active": True,
    }
    try:
        await db.sessions.insert_one(session_doc)
    except Exception:
        pass

    token = create_access_token({
        "sub": str(user["_id"]),
        "session_id": session_id,
        "email": user.get("email", ""),
        "name": user.get("name", ""),
    })
    return token, session_id


# ---------- endpoints ----------

@router.post("/register", response_model=TokenResponse, status_code=201, dependencies=[Depends(rate_limit("auth_register", max_requests=20, window_seconds=60))])
@router.post("/register/", response_model=TokenResponse, status_code=201, dependencies=[Depends(rate_limit("auth_register", max_requests=20, window_seconds=60))])
async def register(body: RegisterRequest, db = Depends(get_db)):
    """Create a new user account and open an active session."""
    email = body.email.strip().lower()
    name = body.name.strip()

    if not email or not body.password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email and password are required.",
        )

    safe_name_pattern = f"^{re.escape(name)}$"
    existing_user = None
    try:
        existing_user = await db.users.find_one({
            "$or": [
                {"email": email},
                {"name": {"$regex": safe_name_pattern, "$options": "i"}},
            ]
        })
    except Exception:
        existing_user = None

    if existing_user:
        if existing_user.get("email", "").lower() == email:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email already exists.",
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This username is already taken. Please choose another name or sign in.",
            )

    lat_val = body.latitude if body.latitude is not None else body.lat
    lng_val = body.longitude if body.longitude is not None else body.lng
    loc_record = None
    if lat_val is not None and lng_val is not None:
        loc_record = {
            "latitude": float(lat_val),
            "longitude": float(lng_val),
            "lat": float(lat_val),
            "lng": float(lng_val),
            "updated_at": datetime.utcnow(),
        }

    user_id = uuid.uuid4().hex
    user_doc = {
        "_id": user_id,
        "name": name,
        "full_name": name,
        "email": email,
        "password_hash": hash_password(body.password),
        "role": "citizen",
        "is_authority": False,
        "member_since": datetime.utcnow().strftime("%b %Y"),
        "reliability_score": 3.0,
        "reliability_label": "New Member",
        "created_at": datetime.utcnow(),
        "latitude": float(lat_val) if lat_val is not None else None,
        "longitude": float(lng_val) if lng_val is not None else None,
        "lat": float(lat_val) if lat_val is not None else None,
        "lng": float(lng_val) if lng_val is not None else None,
        "location": loc_record,
        "last_known_location": loc_record,
    }
    try:
        await db.users.insert_one(user_doc)
    except Exception:
        pass

    token, session_id = await _create_user_session(db, user_doc)
    return TokenResponse(
        access_token=token,
        session_id=session_id,
        user=_safe_user(user_doc),
    )


@router.post("/login", response_model=TokenResponse, dependencies=[Depends(rate_limit("auth_login", max_requests=20, window_seconds=60))])
@router.post("/login/", response_model=TokenResponse, dependencies=[Depends(rate_limit("auth_login", max_requests=20, window_seconds=60))])
async def login(body: LoginRequest, db = Depends(get_db)):
    """Authenticate an existing user via email or Login ID / username, and start a session."""
    raw_ident = (body.identifier or body.login_id or body.username or body.email or "").strip()
    if not raw_ident:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please provide your email address or Login ID.",
        )

    if not body.password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please enter your password.",
        )

    # Allow login by email or by username/name (case-insensitive, regex-safe)
    safe_pattern = f"^{re.escape(raw_ident)}$"
    user = None
    try:
        user = await db.users.find_one({
            "$or": [
                {"email": raw_ident.lower()},
                {"email": {"$regex": safe_pattern, "$options": "i"}},
                {"name": {"$regex": safe_pattern, "$options": "i"}},
                {"full_name": {"$regex": safe_pattern, "$options": "i"}},
            ]
        })
    except Exception:
        user = None

    if not user:
        # Offline/ephemeral demo login is disabled unless DEMO_MODE=true, and never grants authority
        if _is_demo_mode() and any(k in raw_ident.lower() for k in ("demo", "guest")):
            user = {
                "_id": "usr-demo",
                "name": raw_ident,
                "full_name": raw_ident,
                "email": f"{raw_ident.lower().replace(' ', '_')}@example.com" if "@" not in raw_ident else raw_ident,
                "role": "citizen",
                "is_authority": False,
                "member_since": "May 2025",
                "reliability_score": 4.6,
                "reliability_label": "Active Contributor",
            }
        else:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect Login ID / email or password.",
            )
    else:
        stored_hash = user.get("password_hash", "")
        if not stored_hash or not verify_password(body.password, stored_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect Login ID / email or password.",
            )

    # If coordinates passed during login, immediately update user record
    lat_val = body.latitude if body.latitude is not None else body.lat
    lng_val = body.longitude if body.longitude is not None else body.lng
    if lat_val is not None and lng_val is not None:
        loc_record = {
            "latitude": float(lat_val),
            "longitude": float(lng_val),
            "lat": float(lat_val),
            "lng": float(lng_val),
            "updated_at": datetime.utcnow(),
        }
        try:
            await db.users.update_one(
                {"_id": user["_id"]},
                {
                    "$set": {
                        "latitude": float(lat_val),
                        "longitude": float(lng_val),
                        "lat": float(lat_val),
                        "lng": float(lng_val),
                        "location": loc_record,
                        "last_known_location": loc_record,
                        "location_updated_at": datetime.utcnow(),
                    }
                }
            )
        except Exception:
            pass
        user["latitude"] = float(lat_val)
        user["longitude"] = float(lng_val)
        user["lat"] = float(lat_val)
        user["lng"] = float(lng_val)
        user["location"] = loc_record
        user["last_known_location"] = loc_record

    token, session_id = await _create_user_session(db, user)
    return TokenResponse(
        access_token=token,
        session_id=session_id,
        user=_safe_user(user),
    )


@router.get("/session")
@router.get("/session/")
async def check_session(
    current_user: dict = Depends(get_current_user),
    db = Depends(get_db),
):
    """Confirm active session status and return current user details."""
    return {
        "authenticated": True,
        "user": _safe_user(current_user),
    }


@router.post("/logout")
@router.post("/logout/")
async def logout(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
    db = Depends(get_db),
):
    """Terminate the active session in MongoDB."""
    try:
        payload = decode_token(credentials.credentials)
        session_id = payload.get("session_id")
        if session_id:
            await db.sessions.delete_one({"session_id": session_id})
    except Exception:
        pass
    return {"status": "ok", "message": "Logged out successfully"}


class AuthorityVerifyRequest(BaseModel):
    passkey: str
    department: Optional[str] = "Traffic Control Department"
    badge_number: Optional[str] = "IND-TP-01"


@router.post("/verify-authority", dependencies=[Depends(rate_limit("auth_authority", max_requests=10, window_seconds=60))])
@router.post("/verify-authority/", dependencies=[Depends(rate_limit("auth_authority", max_requests=10, window_seconds=60))])
async def verify_authority_access(
    body: AuthorityVerifyRequest,
    current_user: dict = Depends(get_current_user),
    db = Depends(get_db),
):
    """Verify server passkey to elevate current user and register in db.authorities."""
    _verify_authority_passkey(body.passkey)

    user_id = str(current_user.get("_id"))
    now = datetime.utcnow()
    dept = body.department or "Indore Traffic Police Control Room"
    badge = body.badge_number or "IND-TP-01"
    unit = badge.replace("IND-", "UNIT-") if "IND-" in badge else f"UNIT-{badge}"

    # 1. Update citizen in db.users
    update_data = {
        "role": "official",
        "is_authority": True,
        "authority_department": dept,
        "badge_number": badge,
        "assigned_unit": unit,
        "authority_verified_at": now,
        "last_active": now,
    }
    await db.users.update_one(
        {"_id": current_user["_id"]},
        {"$set": update_data}
    )

    # 2. Insert/upsert into separate table: db.authorities
    authority_doc = {
        "_id": f"auth-{user_id}",
        "id": f"auth-{user_id}",
        "user_id": user_id,
        "officer_id": badge,
        "name": current_user.get("name", "Officer"),
        "full_name": current_user.get("full_name", current_user.get("name", "Officer")),
        "email": current_user.get("email", ""),
        "department": dept,
        "badge_number": badge,
        "assigned_unit": unit,
        "role": "official",
        "rank": "Verified Field Officer",
        "status": "On Duty",
        "is_authority": True,
        "reliability_score": 5.0,
        "reliability_label": "Verified Authority Officer",
        "authority_verified_at": now,
        "created_at": current_user.get("created_at") or now,
        "last_active": now,
    }
    await db.authorities.update_one(
        {"_id": authority_doc["_id"]},
        {"$set": authority_doc},
        upsert=True
    )

    current_user.update(authority_doc)
    return {
        "status": "ok",
        "message": "Authority clearance granted. Personnel record registered.",
        "user": _safe_user(current_user),
    }


class AuthorityLoginRequest(BaseModel):
    identifier: str
    password: str
    passkey: str
    department: Optional[str] = "Indore Traffic Police Control Room"
    badge_number: Optional[str] = "IND-TP-01"


class ConsoleUnlockRequest(BaseModel):
    passkey: str


@router.post("/unlock-console", dependencies=[Depends(rate_limit("auth_authority", max_requests=10, window_seconds=60))])
@router.post("/unlock-console/", dependencies=[Depends(rate_limit("auth_authority", max_requests=10, window_seconds=60))])
async def unlock_authority_console(
    body: ConsoleUnlockRequest,
    current_authority: dict = Depends(get_current_authority_user),
):
    """Verify server-configured passkey to unlock an auto-locked authority terminal."""
    _verify_authority_passkey(body.passkey)
    return {"status": "ok", "unlocked": True}


@router.post("/authority-login", response_model=TokenResponse, dependencies=[Depends(rate_limit("auth_authority", max_requests=10, window_seconds=60))])
@router.post("/authority-login/", response_model=TokenResponse, dependencies=[Depends(rate_limit("auth_authority", max_requests=10, window_seconds=60))])
async def authority_login(body: AuthorityLoginRequest, db = Depends(get_db)):
    """Authenticate or register authority access via dedicated db.authorities table."""
    _verify_authority_passkey(body.passkey)

    identifier = body.identifier.strip().lower()
    raw_password = (body.password or "").strip()
    if not identifier or not raw_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Officer identifier and password are required.",
        )

    # Search in separate db.authorities collection first
    auth_person = None
    try:
        auth_person = await db.authorities.find_one({
            "$or": [
                {"officer_id": {"$regex": f"^{re.escape(identifier)}$", "$options": "i"}},
                {"badge_number": {"$regex": f"^{re.escape(identifier)}$", "$options": "i"}},
                {"email": identifier},
                {"name": {"$regex": f"^{re.escape(identifier)}$", "$options": "i"}},
            ]
        })
    except Exception:
        auth_person = None

    now = datetime.utcnow()
    dept = body.department or "Indore Traffic Police Control Room"
    badge = body.badge_number or "IND-TP-01"
    unit = badge.replace("IND-", "UNIT-") if "IND-" in badge else f"UNIT-{badge}"

    if auth_person:
        stored_hash = auth_person.get("password_hash")
        if not stored_hash and auth_person.get("user_id"):
            try:
                linked_user = await db.users.find_one({"_id": auth_person["user_id"]})
                stored_hash = linked_user.get("password_hash") if linked_user else None
            except Exception:
                stored_hash = None
        if not stored_hash or not verify_password(raw_password, stored_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect password for this authority officer account.",
            )
        try:
            await db.authorities.update_one(
                {"_id": auth_person["_id"]},
                {"$set": {"last_active": now, "status": "On Duty"}}
            )
        except Exception:
            pass
        auth_person["last_active"] = now
        auth_person["is_authority"] = True
    else:
        # Check if user exists in db.users and verify password before linking/elevating
        existing_user = None
        try:
            existing_user = await db.users.find_one({
                "$or": [
                    {"email": identifier},
                    {"name": {"$regex": f"^{re.escape(identifier)}$", "$options": "i"}},
                ]
            })
        except Exception:
            existing_user = None

        if existing_user:
            existing_hash = existing_user.get("password_hash", "")
            if not existing_hash or not verify_password(raw_password, existing_hash):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Incorrect password for existing account.",
                )
        elif len(raw_password) < 6:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Officer password must be at least 6 characters.",
            )

        user_id = str(existing_user["_id"]) if existing_user else uuid.uuid4().hex
        email = existing_user.get("email") if existing_user else (
            identifier if "@" in identifier else f"{identifier.replace(' ', '_')}@traffic.gov.in"
        )

        auth_person = {
            "_id": f"auth-{user_id}",
            "id": f"auth-{user_id}",
            "user_id": user_id,
            "officer_id": badge,
            "name": existing_user.get("name", body.identifier.strip()) if existing_user else body.identifier.strip(),
            "full_name": existing_user.get("full_name", body.identifier.strip()) if existing_user else body.identifier.strip(),
            "email": email,
            "password_hash": hash_password(raw_password),
            "role": "official",
            "department": dept,
            "badge_number": badge,
            "assigned_unit": unit,
            "rank": "Emergency Operations Officer",
            "status": "On Duty",
            "is_authority": True,
            "authority_verified_at": now,
            "member_since": now.strftime("%B %Y"),
            "reliability_score": 5.0,
            "reliability_label": "Verified Authority Officer",
            "created_at": now,
            "last_active": now,
        }
        try:
            await db.authorities.update_one(
                {"_id": auth_person["_id"]},
                {"$set": auth_person},
                upsert=True
            )
        except Exception:
            pass

        # Also mark user in db.users as official for system coherence
        if existing_user:
            try:
                await db.users.update_one(
                    {"_id": existing_user["_id"]},
                    {"$set": {"role": "official", "is_authority": True, "last_active": now}}
                )
            except Exception:
                pass

    token, session_id = await _create_user_session(db, auth_person)
    return {
        "access_token": token,
        "session_id": session_id,
        "token_type": "bearer",
        "user": _safe_user(auth_person),
    }


@router.get("/authority-personnel")
@router.get("/authority-personnel/")
async def list_authority_personnel(
    current_user: dict = Depends(get_current_authority_user),
    db = Depends(get_db),
):
    """Retrieve all authorized officers and dispatch personnel (official clearance required)."""
    cursor = db.authorities.find({}).sort("last_active", -1).limit(50)
    docs = await cursor.to_list(length=50)
    return [_safe_user(d) for d in docs]



