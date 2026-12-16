"""Pydantic schemas — request/response shapes for the API.

These are the contracts the React frontend depends on.
Field names use camelCase aliases so JSON responses match
the existing mockData.js field names — no frontend changes needed.
"""
from datetime import datetime
from typing import Optional, List, Dict, Any
import uuid
from pydantic import BaseModel, ConfigDict, Field


# ---------- Incident ----------

class IncidentReportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    reportId: str
    reporter: str
    reporterReliability: float = 3.0
    description: str = ""
    severity: str = "Medium"
    location: str = ""
    fullLocation: str = ""
    coords: dict = {}
    reportedAt: str = ""
    reportedTimeFull: str = ""
    mediaUrls: List[str] = []
    mediaCount: int = 0
    source: str = "Web App"
    aiAssessment: Optional[str] = None
    mediaAuthenticity: Optional[Dict[str, Any]] = None


class IncidentCreate(BaseModel):
    category: str
    severity: str = "Medium"
    description: str
    location: str = "Unknown"
    full_location: str = "Unknown"
    lat: float = 0.0
    lng: float = 0.0
    reporter: str = "Anonymous"
    source: str = "Web App"
    media_urls: List[str] = []


class IncidentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    id: str
    category: str
    location: str
    fullLocation: str = ""
    coords: dict = {}
    reportedAt: str = ""
    reportedTimeFull: str = ""
    severity: str
    confidence: int
    reporter: str
    description: Optional[str] = ""
    source: str
    mediaCount: int = 0
    mediaUrls: List[str] = []
    verifications: int = 0
    aiAssessment: Optional[str] = None
    aiAuthenticityScore: int = 0
    aiVerified: bool = False
    stage: str = "Stage 1: AI Screening"
    mediaAuthenticity: Optional[Dict[str, Any]] = None
    nearbyVerifications: int = 0
    contradictions: int = 0
    avgReliability: float = 0.0
    mapPosition: dict = {}
    status: str = "Active"
    resolutionNotes: Optional[str] = None
    actionTaken: Optional[str] = None
    resolvedAt: Optional[str] = None
    resolvedBy: Optional[str] = None
    assignedUnit: Optional[str] = None
    isActive: bool = True
    reportCount: int = 1
    isConsolidated: bool = False
    reports: List[IncidentReportOut] = []
    auditLog: List[Dict[str, Any]] = []
    resolutionMediaUrls: List[str] = []

    @classmethod
    def from_mongo_doc(cls, inc: dict, verif_list: list[dict]):
        confirmations = sum(1 for v in verif_list if v.get("verdict") == "confirm")
        contradictions = sum(1 for v in verif_list if v.get("verdict") == "contradict")
        
        reported_at_full = inc.get("reported_at_full")
        media_list = inc.get("media_urls", [])
        has_media = bool(media_list and len(media_list) > 0) or (inc.get("media_count", 0) > 0)
        
        resolved_at = inc.get("resolved_at")
        is_active_val = inc.get("is_active", 1) in (1, True)
        
        status_val = inc.get("status")
        if not status_val:
            status_val = "Active" if is_active_val else "Resolved"

        # Corroborating reports subdocuments
        raw_reports = inc.get("reports")
        reports_out = []
        if raw_reports:
            for r in raw_reports:
                r_time = r.get("reported_at")
                reports_out.append(IncidentReportOut(
                    reportId=r.get("report_id") or f"rep-{uuid.uuid4().hex[:8]}",
                    reporter=r.get("reporter", "Anonymous"),
                    reporterReliability=float(r.get("reporter_reliability", 3.0)),
                    description=r.get("description", ""),
                    severity=r.get("severity", "Medium"),
                    location=r.get("location", ""),
                    fullLocation=r.get("full_location", ""),
                    coords={"lat": r.get("lat", 0.0), "lng": r.get("lng", 0.0)},
                    reportedAt=_relative_time(r_time),
                    reportedTimeFull=_format_dt(r_time),
                    mediaUrls=r.get("media_urls", []),
                    mediaCount=len(r.get("media_urls", [])),
                    source=r.get("source", "Web App"),
                    aiAssessment=r.get("ai_assessment"),
                    mediaAuthenticity=r.get("media_authenticity"),
                ))
        else:
            reports_out.append(IncidentReportOut(
                reportId=f"rep-{str(inc.get('id') or inc.get('_id', 'primary'))[-8:]}",
                reporter=inc.get("reporter", "Anonymous"),
                reporterReliability=float(inc.get("reporter_reliability", 3.0)),
                description=inc.get("description", ""),
                severity=inc.get("severity", "Medium"),
                location=inc.get("location", ""),
                fullLocation=inc.get("full_location", ""),
                coords={"lat": inc.get("lat", 0.0), "lng": inc.get("lng", 0.0)},
                reportedAt=_relative_time(reported_at_full),
                reportedTimeFull=_format_dt(reported_at_full),
                mediaUrls=media_list,
                mediaCount=len(media_list) or inc.get("media_count", 0),
                source=inc.get("source", "Web App"),
                aiAssessment=inc.get("ai_assessment"),
                mediaAuthenticity=inc.get("media_authenticity"),
            ))

        report_count = inc.get("report_count") or len(reports_out)
        is_consolidated = inc.get("is_consolidated", report_count > 1)

        # Retrieve AI assessment details directly from Gemini Vision or mediaAuthenticity
        media_authenticity = inc.get("media_authenticity")
        ai_score = inc.get("ai_authenticity_score")
        if ai_score is None and media_authenticity and media_authenticity.get("score") is not None:
            ai_score = int(media_authenticity["score"] * 100)
        elif ai_score is None and inc.get("media_score") is not None:
            ai_score = int(inc["media_score"] * 100)
        elif ai_score is None:
            ai_score = 0

        ai_assessment = inc.get("ai_assessment") or (media_authenticity.get("assessment") if media_authenticity else None) or "Pending AI Evaluation"
        ai_verified = bool(inc.get("ai_verified", ai_score >= 70 and has_media))
        stage = inc.get("stage") or ("Stage 2: Community Verification Open" if ai_verified else "Stage 1: AI Screening Pending")

        reliabilities = []
        if raw_reports:
            for r in raw_reports:
                if r.get("reporter_reliability") is not None:
                    reliabilities.append(float(r["reporter_reliability"]))
        elif inc.get("reporter_reliability") is not None:
            reliabilities.append(float(inc["reporter_reliability"]))

        for v in (verif_list or []):
            if v.get("voter_reliability") is not None:
                reliabilities.append(float(v["voter_reliability"]))
            elif v.get("reliability_score") is not None:
                reliabilities.append(float(v["reliability_score"]))
        avg_rel = round(sum(reliabilities) / len(reliabilities), 1) if reliabilities else 4.0

        raw_audit = inc.get("audit_log") or []
        audit_out: List[Dict[str, Any]] = []
        for entry in raw_audit:
            ts = entry.get("timestamp")
            audit_out.append({
                "action": entry.get("action", "Updated"),
                "status": entry.get("status", status_val),
                "actor": entry.get("actor", "System"),
                "actorRole": entry.get("actor_role", "citizen"),
                "notes": entry.get("notes", ""),
                "mediaUrls": entry.get("media_urls") or [],
                "timestamp": _format_dt(ts) if isinstance(ts, datetime) else (str(ts) if ts else ""),
                "relativeTime": _relative_time(ts) if isinstance(ts, datetime) else "",
            })

        res_media = list(inc.get("resolution_media_urls") or [])

        return cls(
            id=inc.get("id") or str(inc.get("_id", "")),
            category=inc.get("category", "Unknown"),
            location=inc.get("location", ""),
            fullLocation=inc.get("full_location", ""),
            coords={"lat": inc.get("lat", 0.0), "lng": inc.get("lng", 0.0)},
            reportedAt=_relative_time(reported_at_full),
            reportedTimeFull=_format_dt(reported_at_full),
            severity=inc.get("severity", "Medium"),
            confidence=inc.get("confidence", 50),
            reporter=inc.get("reporter", "Anonymous"),
            description=inc.get("description", ""),
            source=inc.get("source", "Web App"),
            mediaCount=len(media_list) or inc.get("media_count", 0),
            mediaUrls=media_list,
            verifications=len(verif_list),
            aiAssessment=ai_assessment,
            aiAuthenticityScore=ai_score,
            aiVerified=ai_verified,
            stage=stage,
            mediaAuthenticity=media_authenticity,
            nearbyVerifications=confirmations,
            contradictions=contradictions,
            avgReliability=avg_rel,
            mapPosition={"top": inc.get("map_position_top", "50%"), "left": inc.get("map_position_left", "50%")},
            status=status_val,
            resolutionNotes=inc.get("resolution_notes"),
            actionTaken=inc.get("action_taken"),
            resolvedAt=_format_dt(resolved_at) if resolved_at else None,
            resolvedBy=inc.get("resolved_by"),
            assignedUnit=inc.get("assigned_unit"),
            isActive=is_active_val,
            reportCount=report_count,
            isConsolidated=is_consolidated,
            reports=reports_out,
            auditLog=audit_out,
            resolutionMediaUrls=res_media,
        )


class IncidentResolutionUpdate(BaseModel):
    status: str  # "Active" | "Dispatched" | "In Progress" | "Resolved" | "False Alarm"
    resolution_notes: Optional[str] = None
    action_taken: Optional[str] = None
    assigned_unit: Optional[str] = None
    is_active: Optional[bool] = None
    resolution_media_urls: Optional[List[str]] = None
    clearance_photo_url: Optional[str] = None


# ---------- Verification ----------

class VerificationCreate(BaseModel):
    verdict: str   # "confirm" | "contradict" | "resolve"
    user_id: Optional[Any] = None
    user_lat: Optional[float] = None
    user_lng: Optional[float] = None
    proof_photo_url: Optional[str] = None


class VerificationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)
    id: str
    incident_id: str
    verdict: str
    new_confidence: Optional[int] = None
    confirmations: Optional[int] = None
    contradictions: Optional[int] = None
    resolutions: Optional[int] = None
    status: Optional[str] = None
    is_active: Optional[bool] = None
    isActive: Optional[bool] = None


# ---------- User & Settings ----------

class UserProfileUpdate(BaseModel):
    name: Optional[str] = None
    full_name: Optional[str] = None
    avatar_url: Optional[str] = None


class UserSettingsUpdate(BaseModel):
    notificationRadius: Optional[float] = None
    nearbyVerificationRequests: Optional[bool] = None
    nearbyNewIncidents: Optional[bool] = None
    highSeverityAlerts: Optional[bool] = None
    categories: Optional[Dict[str, bool]] = None
    locationSharingEnabled: Optional[bool] = None
    browserNotificationsEnabled: Optional[bool] = None


class UserLocationUpdate(BaseModel):
    lat: Optional[float] = None
    lng: Optional[float] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)
    id: Any = "0"
    name: str
    fullName: str = ""
    email: str
    avatarUrl: Optional[str] = None
    memberSince: str = ""
    reliabilityScore: Optional[float] = 3.0
    reliabilityLabel: Optional[str] = "Average"
    totalReports: int = 0
    totalVerifications: int = 0
    scoreFactors: list[str] = []
    recentActivity: list[dict] = []
    settings: Optional[Dict[str, Any]] = None
    role: Optional[str] = "citizen"
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    location: Optional[Dict[str, Any]] = None
    lastKnownLocation: Optional[Dict[str, Any]] = None


# ---------- Stats ----------

class StatsOut(BaseModel):
    totalActive: int
    highConfidence: int
    reportsToday: int
    verifiedToday: int


# ---------- helpers ----------

def _relative_time(dt: datetime) -> str:
    if not isinstance(dt, datetime):
        return "recently"
    diff = datetime.utcnow() - dt
    minutes = int(diff.total_seconds() / 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min{'s' if minutes != 1 else ''} ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = hours // 24
    return f"{days} day{'s' if days != 1 else ''} ago"


def _format_dt(dt: datetime) -> str:
    """Cross-platform datetime formatter (%-d is Linux-only)."""
    if not isinstance(dt, datetime):
        return ""
    # %d gives zero-padded day; lstrip removes the leading zero on single-digit days.
    day = dt.strftime("%d").lstrip("0") or "0"
    return dt.strftime(f"{day} %b %Y, %I:%M %p")


# --- Web Push Notification Schemas ---

class PushSubscriptionKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscriptionIn(BaseModel):
    endpoint: str
    keys: PushSubscriptionKeys
    lat: Optional[float] = None
    lng: Optional[float] = None
    radius: Optional[float] = 2.0


class PushSubscriptionOut(BaseModel):
    status: str
    endpoint: str
    message: str


class VapidPublicKeyOut(BaseModel):
    public_key: str


class TestPushRequest(BaseModel):
    endpoint: Optional[str] = None
    title: Optional[str] = "🚨 ITS Test Alert: Road Hazard"
    body: Optional[str] = "Testing lockscreen push notification and action buttons."
    incident_id: Optional[str] = "inc-test-demo"

