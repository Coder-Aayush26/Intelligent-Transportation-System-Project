"""Verifications router — community confirmation/contradiction/resolution of incidents."""
from datetime import datetime, timezone
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException

from ..database import get_db
from ..schemas import VerificationCreate, VerificationOut
from ..auth import get_current_user_optional, is_authority_user
from ..realtime import realtime_manager
from ..services.confidence import compute_total_confidence, adjust_user_reliability, sanitize_uploaded_media_urls
from ..services.rate_limit import rate_limit
from .incidents import haversine_distance_meters, build_audit_entry

router = APIRouter(tags=["verifications"])


@router.post("/incidents/{incident_id}/verify", response_model=VerificationOut, status_code=201, dependencies=[Depends(rate_limit("verify_incident", max_requests=40, window_seconds=60))])
@router.post("/incidents/{incident_id}/verify/", response_model=VerificationOut, status_code=201, dependencies=[Depends(rate_limit("verify_incident", max_requests=40, window_seconds=60))])
async def verify_incident(
    incident_id: str,
    payload: VerificationCreate,
    db = Depends(get_db),
    current_user: Optional[dict] = Depends(get_current_user_optional),
):
    """Submit a community verification (confirm, contradict, or resolve) for an incident."""
    if payload.verdict not in ("confirm", "contradict", "resolve"):
        raise HTTPException(status_code=422, detail="verdict must be 'confirm', 'contradict', or 'resolve'")

    inc = await db.incidents.find_one({"id": incident_id})
    if not inc:
        raise HTTPException(status_code=404, detail="Incident not found")

    # ── Gate 1: Stage-1 AI Verification Threshold (Minimum 70% Authenticity) ──
    ai_score = inc.get("ai_authenticity_score")
    if ai_score is None and inc.get("media_score") is not None:
        ai_score = int(inc["media_score"] * 100)

    # If media was attached and scored below 70%, voting is locked
    if inc.get("media_urls") and ai_score is not None and ai_score < 70:
        raise HTTPException(
            status_code=403,
            detail=f"Community voting is locked: This incident has not passed Stage-1 AI verification (Authenticity Score: {ai_score}% < 70% required threshold).",
        )

    # ── Gate 2: Geographic Proximity Restriction (1000 meters / 1.0 km) ──
    voter_lat = payload.user_lat
    voter_lng = payload.user_lng
    if (voter_lat is None or voter_lng is None) and current_user:
        last_loc = current_user.get("last_known_location") or {}
        voter_lat = last_loc.get("lat")
        voter_lng = last_loc.get("lng")

    inc_lat = inc.get("lat")
    inc_lng = inc.get("lng")

    if voter_lat is not None and voter_lng is not None and inc_lat is not None and inc_lng is not None:
        try:
            dist_meters = haversine_distance_meters(float(voter_lat), float(voter_lng), float(inc_lat), float(inc_lng))
            if dist_meters > 1000.0:
                raise HTTPException(
                    status_code=403,
                    detail=f"Proximity restriction: You are {dist_meters:.0f} meters away ({(dist_meters / 1000.0):.2f} km). Community verification is strictly limited to road users within 1,000 meters (1.0 km) of the incident.",
                )
        except (ValueError, TypeError):
            pass

    user_id = str(current_user.get("_id", current_user.get("id", ""))) if current_user else (str(payload.user_id) if payload.user_id else None)
    user_name = current_user.get("name") if current_user else None

    # Determine voter reliability and authority status
    user_doc = None
    voter_reliability = 3.0
    if current_user and current_user.get("reliability_score") is not None:
        voter_reliability = float(current_user["reliability_score"])
    elif payload.user_id:
        user_doc = await db.users.find_one({"$or": [{"id": payload.user_id}, {"_id": payload.user_id}]})
        if user_doc and user_doc.get("reliability_score") is not None:
            voter_reliability = float(user_doc["reliability_score"])

    is_authority = False
    if current_user:
        is_authority = is_authority_user(current_user)
    elif user_doc:
        is_authority = is_authority_user(user_doc)

    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # Check if user already submitted a verification for this incident
    existing_verif = None
    if user_id:
        existing_verif = await db.verifications.find_one({"incident_id": incident_id, "user_id": str(user_id)})

    prev_verdict = existing_verif.get("verdict") if existing_verif else None

    if existing_verif:
        doc_id = existing_verif["_id"]
        await db.verifications.update_one(
            {"_id": doc_id},
            {"$set": {
                "verdict": payload.verdict,
                "voter_reliability": voter_reliability,
                "updated_at": now,
            }}
        )
    else:
        doc_id = uuid.uuid4().hex
        v_doc = {
            "_id": doc_id,
            "incident_id": incident_id,
            "user_id": user_id,
            "user_name": user_name,
            "verdict": payload.verdict,
            "voter_reliability": voter_reliability,
            "created_at": now,
        }
        await db.verifications.insert_one(v_doc)

    # Re-calculate confidence with full 6-factor model incorporating voter reliability
    verif_cursor = db.verifications.find({"incident_id": incident_id})
    all_verifs = await verif_cursor.to_list(length=500)
    confirmations = sum(1 for v in all_verifs if v.get("verdict") == "confirm")
    contradictions = sum(1 for v in all_verifs if v.get("verdict") == "contradict")

    new_conf = compute_total_confidence(
        description=inc.get("description", ""),
        media_urls=inc.get("media_urls", []),
        media_score=inc.get("media_score"),
        verif_list=all_verifs,
        report_count=inc.get("report_count", 1),
        reporter_reliability=float(inc.get("reporter_reliability", 3.0)),
        category=inc.get("category", "Other"),
        reported_at=inc.get("reported_at_full"),
        current_time=now,
    )

    # Count community votes from all_verifs
    confirmations = sum(1 for v in all_verifs if v.get("verdict") == "confirm")
    contradictions = sum(1 for v in all_verifs if v.get("verdict") == "contradict")
    resolve_votes = sum(1 for v in all_verifs if v.get("verdict") == "resolve")

    # Consensus resolution criteria:
    # - Official traffic authority or admin resolves immediately
    # - Citizens require consensus: at least 3 resolve votes and resolve votes > confirmations
    community_consensus_resolve = (resolve_votes >= 3 and resolve_votes > confirmations)

    incident_updates = {
        "confidence": new_conf,
        "last_activity_at": now,
    }

    resolver_name = None
    if current_user:
        resolver_name = current_user.get("name") or current_user.get("full_name")

    if payload.verdict == "resolve":
        if is_authority:
            incident_updates["status"] = "Resolved"
            incident_updates["is_active"] = 0
            incident_updates["resolved_by"] = resolver_name or "Traffic Authority Officer"
            incident_updates["resolved_at"] = now
        elif community_consensus_resolve:
            incident_updates["status"] = "Resolved"
            incident_updates["is_active"] = 0
            incident_updates["resolved_by"] = f"Community Consensus ({resolve_votes} Road Users)"
            incident_updates["resolved_at"] = now
        # Note: If single citizen votes "resolve" without quorum or authority,
        # the vote is recorded in db.verifications, but incident status remains active.
    elif payload.verdict == "confirm":
        # If community previously marked it resolved, but new confirmations arrive that overturn the consensus
        prev_resolver = str(inc.get("resolved_by") or "")
        is_official_resolution = any(k in prev_resolver.lower() for k in ("traffic authority", "police", "official", "admin"))
        if inc.get("status") == "Resolved" and not is_official_resolution and not is_authority:
            if confirmations >= resolve_votes:
                incident_updates["status"] = "Active"
                incident_updates["is_active"] = 1
                incident_updates["resolved_by"] = None
                incident_updates["resolved_at"] = None

    # Update reporter & voter reliability scores without allowing duplicate farming
    reporter_uid = inc.get("user_id") or inc.get("reporter_id")
    reporter_email = inc.get("user_email")
    is_self_vote = bool(user_id and reporter_uid and str(user_id) == str(reporter_uid))

    if not is_self_vote:
        verdict_weights = {"confirm": 0.08, "contradict": -0.12, "resolve": 0.0}
        reporter_delta = verdict_weights.get(payload.verdict, 0.0) - verdict_weights.get(prev_verdict, 0.0)

        if incident_updates.get("status") == "Resolved" and inc.get("status") != "Resolved" and not inc.get("reliability_resolution_rewarded"):
            incident_updates["reliability_resolution_rewarded"] = True
            reporter_delta += 0.20 if is_authority else 0.10

        if reporter_delta:
            await adjust_user_reliability(db, user_id=reporter_uid, email=reporter_email, delta=reporter_delta)

        if not existing_verif and user_id:
            await adjust_user_reliability(db, user_id=user_id, delta=0.02)

    # Record optional clearance proof photo & status transition audit log
    cleaned_proof = sanitize_uploaded_media_urls([payload.proof_photo_url]) if payload.proof_photo_url else []
    if cleaned_proof:
        existing_res_media = list(inc.get("resolution_media_urls") or [])
        for m in cleaned_proof:
            if m not in existing_res_media:
                existing_res_media.append(m)
        incident_updates["resolution_media_urls"] = existing_res_media

    if incident_updates.get("status") and incident_updates["status"] != inc.get("status"):
        existing_audit = list(inc.get("audit_log") or [])
        if not existing_audit:
            existing_audit.append(build_audit_entry(
                action="Reported",
                status="Active",
                actor=inc.get("reporter", "Anonymous"),
                actor_role="citizen",
                notes=f"{inc.get('category', 'Incident')} reported",
                timestamp=inc.get("reported_at_full") or now,
            ))
        if incident_updates["status"] == "Resolved":
            existing_audit.append(build_audit_entry(
                action="Resolved by Authority" if is_authority else "Resolved by Community Consensus",
                status="Resolved",
                actor=resolver_name or ("Authority Officer" if is_authority else f"{resolve_votes} Road Users"),
                actor_role="authority" if is_authority else "community",
                notes=incident_updates.get("resolved_by", ""),
                media_urls=cleaned_proof,
                timestamp=now,
            ))
        elif incident_updates["status"] == "Active":
            existing_audit.append(build_audit_entry(
                action="Reopened by Community Confirmations",
                status="Active",
                actor=user_name or "Community Member",
                actor_role="community",
                notes=f"Confirmations ({confirmations}) >= resolution votes ({resolve_votes})",
                timestamp=now,
            ))
        incident_updates["audit_log"] = existing_audit

    await db.incidents.update_one(
        {"id": incident_id},
        {"$set": incident_updates}
    )

    final_status = incident_updates.get("status", inc.get("status", "Active"))
    final_is_active = incident_updates.get("is_active", inc.get("is_active", 1)) in (1, True)

    try:
        await realtime_manager.broadcast("incident_verified", {
            "incident_id": incident_id,
            "confidence": new_conf,
            "verifications": len(all_verifs),
            "nearbyVerifications": confirmations,
            "contradictions": contradictions,
            "resolveVotes": resolve_votes,
            "status": final_status,
            "isActive": final_is_active,
        })
        if final_status == "Resolved" and inc.get("status") != "Resolved":
            await realtime_manager.broadcast("incident_resolved", {
                "id": incident_id,
                "status": "Resolved",
                "isActive": False,
                "resolvedBy": incident_updates.get("resolved_by", "Community Consensus"),
                "resolvedAt": now.isoformat(),
            })
    except Exception:
        pass

    return VerificationOut(
        id=str(doc_id),
        incident_id=incident_id,
        verdict=payload.verdict,
        new_confidence=new_conf,
        confirmations=confirmations,
        contradictions=contradictions,
        resolutions=resolve_votes,
        status=final_status,
        is_active=final_is_active,
        isActive=final_is_active,
    )
