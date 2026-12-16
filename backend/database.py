"""Motor (MongoDB) engine + database factory, batch query helpers, and startup index setup."""
import os
from pathlib import Path
from typing import Dict, List
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

# Load backend/.env first, then root .env
load_dotenv(Path(__file__).resolve().parent / ".env")
load_dotenv()

MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = os.getenv("MONGO_DB", "its_db")

client = None


def get_db():
    """FastAPI dependency — returns the MongoDB database instance."""
    if client is None:
        raise Exception("Database client not initialized")
    return client[MONGO_DB]


async def batch_fetch_verifications(db, incident_ids: List[str]) -> Dict[str, List[dict]]:
    """Fetch verifications for multiple incidents in one `$in` query to avoid N+1 roundtrips."""
    clean_ids = list(dict.fromkeys(str(i) for i in incident_ids if i))
    grouped: Dict[str, List[dict]] = {i: [] for i in clean_ids}
    if not clean_ids:
        return grouped
    try:
        cursor = db.verifications.find({"incident_id": {"$in": clean_ids}})
        docs = await cursor.to_list(length=max(500, len(clean_ids) * 50))
        for v in docs:
            inc_id = v.get("incident_id")
            if inc_id is not None:
                grouped.setdefault(str(inc_id), []).append(v)
    except Exception:
        pass
    return grouped


async def batch_fetch_incidents_by_ids(db, incident_ids: List[str]) -> Dict[str, dict]:
    """Fetch incident documents for multiple IDs in a single `$in` query."""
    clean_ids = list(dict.fromkeys(str(i) for i in incident_ids if i))
    if not clean_ids:
        return {}
    try:
        cursor = db.incidents.find({"id": {"$in": clean_ids}})
        docs = await cursor.to_list(length=max(50, len(clean_ids)))
        return {str(d["id"]): d for d in docs if d.get("id") is not None}
    except Exception:
        return {}


async def ensure_indexes(db) -> None:
    """Create hot-path MongoDB indexes idempotently on application startup."""
    index_specs = [
        (db.incidents, "id", {"unique": True, "background": True}),
        (
            db.incidents,
            [("is_active", 1), ("category", 1), ("lat", 1), ("lng", 1)],
            {"background": True},
        ),
        (db.incidents, [("reported_at_full", -1)], {"background": True}),
        (db.verifications, "incident_id", {"background": True}),
        (db.verifications, [("incident_id", 1), ("verdict", 1)], {"background": True}),
        (db.sessions, "session_id", {"unique": True, "sparse": True, "background": True}),
        (db.push_subscriptions, "endpoint", {"unique": True, "sparse": True, "background": True}),
        (db.users, "email", {"unique": True, "sparse": True, "background": True}),
    ]
    for collection, keys, kwargs in index_specs:
        try:
            await collection.create_index(keys, **kwargs)
        except Exception:
            try:
                await collection.create_index(keys)
            except Exception:
                pass
