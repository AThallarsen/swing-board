"""In-memory document store with the same calls the trading hub used (put/get/list_docs/latest/delete).

The whole store is loaded from the encrypted state at the start of a build and saved at the end,
so history (weekly lists, graded calls, factor logs, the playbook, the Schwab login) carries over
between GitHub Actions runs.
"""
import itertools
import time
import uuid

_db: dict[str, dict[str, dict]] = {}
_tick = itertools.count()


def load(data: dict | None) -> None:
    _db.clear()
    for coll, docs in (data or {}).items():
        _db[coll] = dict(docs)


def dump() -> dict:
    return {c: d for c, d in _db.items() if d}


def put(collection: str, data: dict, doc_id: str | None = None) -> dict:
    now = time.time()
    doc_id = doc_id or data.get("id") or uuid.uuid4().hex[:12]
    existing = _db.setdefault(collection, {}).get(doc_id)
    doc = {**data, "id": doc_id, "created_at": existing["created_at"] if existing else now, "updated_at": now,
           "_seq": existing.get("_seq", 0) if existing else next(_tick) + now * 1000}
    _db[collection][doc_id] = doc
    return doc


def get(collection: str, doc_id: str) -> dict | None:
    return _db.get(collection, {}).get(doc_id)


def list_docs(collection: str, limit: int = 500, newest_first: bool = True) -> list[dict]:
    docs = sorted(_db.get(collection, {}).values(), key=lambda d: (d["created_at"], d.get("_seq", 0)),
                  reverse=newest_first)
    return docs[:limit]


def latest(collection: str) -> dict | None:
    docs = list_docs(collection, limit=1)
    return docs[0] if docs else None


def delete(collection: str, doc_id: str) -> bool:
    return _db.get(collection, {}).pop(doc_id, None) is not None
