import json
import os
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.auth.providers.google import GoogleProvider
from fastmcp.server.dependencies import get_access_token

ANKI_DB_PATH = os.environ["ANKI_DB_PATH"]
ALLOWED_EMAIL = os.environ["ALLOWED_EMAIL"].strip().lower()
BASE_URL = os.environ["MCP_BASE_URL"].rstrip("/")

auth = GoogleProvider(
    client_id=os.environ["GOOGLE_CLIENT_ID"],
    client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
    base_url=BASE_URL,
    required_scopes=["openid", "email"],
)

mcp = FastMCP("Anki Read-Only", auth=auth)

CARD_TYPES = {0: "new", 1: "learning", 2: "review", 3: "relearning"}
CARD_QUEUES = {
    -3: "user_buried",
    -2: "sched_buried",
    -1: "suspended",
    0: "new",
    1: "learning",
    2: "review",
    3: "day_learning",
}
EASE_LABELS = {1: "Again", 2: "Hard", 3: "Good", 4: "Easy"}
HTML_TAG_RE = re.compile(r"<[^>]+>")


def _require_owner() -> None:
    token = get_access_token()
    if token is None:
        raise PermissionError("Authentication required.")
    email = (token.claims.get("email") or "").strip().lower()
    if email != ALLOWED_EMAIL:
        raise PermissionError(f"Access denied for account: {email or 'unknown'}")


_COPY_LOCK = threading.Lock()
_SNAPSHOT_DIR = Path("/tmp/anki_snapshot")
_LAST_SIG: tuple[tuple[int, int] | None, tuple[int, int] | None] | None = None


def _file_sig(path: Path) -> tuple[int, int] | None:
    if not path.exists():
        return None
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)


def _refresh_snapshot() -> Path:
    global _LAST_SIG
    src_db = Path(ANKI_DB_PATH)
    if not src_db.exists():
        raise FileNotFoundError(
            f"Anki database not found at {ANKI_DB_PATH}. Sync at least once first."
        )
    src_wal = Path(f"{ANKI_DB_PATH}-wal")
    sig = (_file_sig(src_db), _file_sig(src_wal))

    with _COPY_LOCK:
        dst_db = _SNAPSHOT_DIR / "collection.anki2"
        if sig != _LAST_SIG or not dst_db.exists():
            _SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
            for suffix in ("", "-wal", "-shm"):
                old = _SNAPSHOT_DIR / f"collection.anki2{suffix}"
                if old.exists():
                    old.unlink()
            shutil.copyfile(src_db, dst_db)
            if src_wal.exists():
                shutil.copyfile(src_wal, _SNAPSHOT_DIR / "collection.anki2-wal")
            _LAST_SIG = sig
        return dst_db


def _connect_ro() -> sqlite3.Connection:
    db_path = _refresh_snapshot()
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.create_collation(
        "unicase", lambda a, b: (a.lower() > b.lower()) - (a.lower() < b.lower())
    )
    return conn


def _clean_field(raw: str, max_len: int = 300) -> str:
    text = HTML_TAG_RE.sub(" ", raw)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len] + ("…" if len(text) > max_len else "")


def _load_decks(conn: sqlite3.Connection) -> dict[int, str]:
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "decks" in tables:
        rows = conn.execute("SELECT id, name FROM decks").fetchall()
        return {int(r["id"]): r["name"].replace("\x1f", "::") for r in rows}
    row = conn.execute("SELECT decks FROM col LIMIT 1").fetchone()
    raw = json.loads(row["decks"])
    return {int(k): v["name"] for k, v in raw.items()}


def _load_field_names(conn: sqlite3.Connection) -> dict[int, list[str]]:
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "fields" in tables:
        rows = conn.execute(
            "SELECT ntid, ord, name FROM fields ORDER BY ntid, ord"
        ).fetchall()
        out: dict[int, list[str]] = {}
        for r in rows:
            out.setdefault(int(r["ntid"]), []).append(r["name"])
        return out
    row = conn.execute("SELECT models FROM col LIMIT 1").fetchone()
    raw = json.loads(row["models"])
    return {
        int(mid): [f["name"] for f in m.get("flds", [])]
        for mid, m in raw.items()
    }


def _parse_fsrs(data_str: str | None) -> dict[str, Any]:
    if not data_str:
        return {}
    try:
        d = json.loads(data_str)
    except json.JSONDecodeError:
        return {}
    out = {}
    if "s" in d:
        out["stability_days"] = round(float(d["s"]), 2)
    if "d" in d:
        out["difficulty"] = round(float(d["d"]), 2)
    if "dr" in d:
        out["desired_retention"] = d["dr"]
    return out


@mcp.tool()
def list_decks() -> list[dict[str, Any]]:
    """List all Anki decks with card counts (total, new, learning, review, suspended, leeches)."""
    _require_owner()
    with _connect_ro() as conn:
        deck_names = _load_decks(conn)
        rows = conn.execute(
            """
            SELECT
                did,
                COUNT(*) AS total,
                SUM(CASE WHEN queue = 0 THEN 1 ELSE 0 END) AS new_count,
                SUM(CASE WHEN queue IN (1, 3) THEN 1 ELSE 0 END) AS learning_count,
                SUM(CASE WHEN queue = 2 THEN 1 ELSE 0 END) AS review_count,
                SUM(CASE WHEN queue = -1 THEN 1 ELSE 0 END) AS suspended_count,
                SUM(CASE WHEN lapses >= 8 THEN 1 ELSE 0 END) AS leech_count
            FROM cards
            GROUP BY did
            """
        ).fetchall()

    result = []
    for r in rows:
        did = int(r["did"])
        result.append(
            {
                "deck_id": did,
                "name": deck_names.get(did, f"Deck {did}"),
                "total": r["total"],
                "new": r["new_count"],
                "learning": r["learning_count"],
                "review": r["review_count"],
                "suspended": r["suspended_count"],
                "leeches_8plus_lapses": r["leech_count"],
            }
        )
    result.sort(key=lambda x: x["name"])
    return result


@mcp.tool()
def search_cards(
    deck: str | None = None,
    query: str | None = None,
    tag: str | None = None,
    min_lapses: int = 0,
    include_suspended: bool = False,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """
    Search individual Anki cards by deck name substring, field text, tag, or minimum lapses.
    Returns card IDs, deck, fields, scheduling info, and FSRS stability/difficulty.
    """
    _require_owner()
    limit = max(1, min(limit, 100))

    with _connect_ro() as conn:
        deck_names = _load_decks(conn)
        field_names = _load_field_names(conn)

        clauses = ["c.lapses >= ?"]
        params: list[Any] = [min_lapses]

        if not include_suspended:
            clauses.append("c.queue != -1")

        if deck:
            matching_dids = [
                did for did, name in deck_names.items() if deck.lower() in name.lower()
            ]
            if not matching_dids:
                return []
            placeholders = ",".join("?" for _ in matching_dids)
            clauses.append(f"c.did IN ({placeholders})")
            params.extend(matching_dids)

        if query:
            clauses.append("LOWER(n.flds) LIKE ?")
            params.append(f"%{query.lower()}%")

        if tag:
            clauses.append("LOWER(n.tags) LIKE ?")
            params.append(f"% {tag.lower()} %")

        sql = f"""
            SELECT c.id, c.nid, c.did, c.type, c.queue, c.ivl, c.factor,
                   c.reps, c.lapses, c.data, n.mid, n.tags, n.flds
            FROM cards c
            JOIN notes n ON n.id = c.nid
            WHERE {' AND '.join(clauses)}
            ORDER BY c.lapses DESC, c.ivl ASC
            LIMIT ?
        """
        params.append(limit)
        rows = conn.execute(sql, params).fetchall()

    results = []
    for r in rows:
        raw_fields = r["flds"].split("\x1f")
        fnames = field_names.get(int(r["mid"]), [])
        fields_dict = {
            (fnames[i] if i < len(fnames) else f"Field_{i}"): _clean_field(val, 200)
            for i, val in enumerate(raw_fields)
        }
        results.append(
            {
                "card_id": r["id"],
                "deck": deck_names.get(int(r["did"]), str(r["did"])),
                "state": CARD_TYPES.get(r["type"], str(r["type"])),
                "queue": CARD_QUEUES.get(r["queue"], str(r["queue"])),
                "interval_days": r["ivl"],
                "ease_pct": round(r["factor"] / 10, 1) if r["factor"] else None,
                "reps": r["reps"],
                "lapses": r["lapses"],
                "fsrs": _parse_fsrs(r["data"]),
                "tags": r["tags"].strip().split(),
                "fields": fields_dict,
            }
        )
    return results


@mcp.tool()
def get_card_details(card_id: int, recent_reviews: int = 15) -> dict[str, Any]:
    """Get full details, all note fields, FSRS state, and recent review log for a specific card_id."""
    _require_owner()
    recent_reviews = max(1, min(recent_reviews, 50))

    with _connect_ro() as conn:
        deck_names = _load_decks(conn)
        field_names = _load_field_names(conn)

        row = conn.execute(
            """
            SELECT c.*, n.mid, n.tags, n.flds
            FROM cards c
            JOIN notes n ON n.id = c.nid
            WHERE c.id = ?
            """,
            (card_id,),
        ).fetchone()
        if not row:
            return {"error": f"Card {card_id} not found."}

        revs = conn.execute(
            """
            SELECT id, ease, ivl, lastIvl, time, type
            FROM revlog
            WHERE cid = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (card_id, recent_reviews),
        ).fetchall()

    raw_fields = row["flds"].split("\x1f")
    fnames = field_names.get(int(row["mid"]), [])
    fields_dict = {
        (fnames[i] if i < len(fnames) else f"Field_{i}"): _clean_field(val, 1000)
        for i, val in enumerate(raw_fields)
    }

    return {
        "card_id": row["id"],
        "note_id": row["nid"],
        "deck": deck_names.get(int(row["did"]), str(row["did"])),
        "state": CARD_TYPES.get(row["type"], str(row["type"])),
        "queue": CARD_QUEUES.get(row["queue"], str(row["queue"])),
        "interval_days": row["ivl"],
        "ease_pct": round(row["factor"] / 10, 1) if row["factor"] else None,
        "reps": row["reps"],
        "lapses": row["lapses"],
        "fsrs": _parse_fsrs(row["data"]),
        "tags": row["tags"].strip().split(),
        "fields": fields_dict,
        "recent_reviews": [
            {
                "timestamp_utc": time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.gmtime(rv["id"] / 1000)
                ),
                "rating": EASE_LABELS.get(rv["ease"], str(rv["ease"])),
                "new_ivl": rv["ivl"],
                "prev_ivl": rv["lastIvl"],
                "answer_sec": round(rv["time"] / 1000, 2),
            }
            for rv in revs
        ],
    }


@mcp.tool()
def get_review_stats(days: int = 7, deck: str | None = None) -> dict[str, Any]:
    """Get review volume, retention rate, and time studied over the past N days (optionally filtered by deck)."""
    _require_owner()
    days = max(1, min(days, 365))
    cutoff_ms = int((time.time() - days * 86400) * 1000)

    with _connect_ro() as conn:
        deck_names = _load_decks(conn)
        clauses = ["r.id >= ?"]
        params: list[Any] = [cutoff_ms]

        if deck:
            matching_dids = [
                did for did, name in deck_names.items() if deck.lower() in name.lower()
            ]
            if not matching_dids:
                return {"error": f"No deck matched '{deck}'."}
            placeholders = ",".join("?" for _ in matching_dids)
            clauses.append(f"c.did IN ({placeholders})")
            params.extend(matching_dids)

        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_reviews,
                SUM(CASE WHEN r.ease = 1 THEN 1 ELSE 0 END) AS again_count,
                SUM(CASE WHEN r.ease = 2 THEN 1 ELSE 0 END) AS hard_count,
                SUM(CASE WHEN r.ease = 3 THEN 1 ELSE 0 END) AS good_count,
                SUM(CASE WHEN r.ease = 4 THEN 1 ELSE 0 END) AS easy_count,
                SUM(r.time) AS total_ms
            FROM revlog r
            JOIN cards c ON c.id = r.cid
            WHERE {' AND '.join(clauses)}
            """,
            params,
        ).fetchone()

    total = row["total_reviews"] or 0
    again = row["again_count"] or 0
    retention = round(((total - again) / total) * 100, 1) if total else None
    return {
        "window_days": days,
        "deck_filter": deck,
        "total_reviews": total,
        "retention_pct": retention,
        "breakdown": {
            "again": again,
            "hard": row["hard_count"] or 0,
            "good": row["good_count"] or 0,
            "easy": row["easy_count"] or 0,
        },
        "total_minutes": round((row["total_ms"] or 0) / 60000, 1),
    }


if __name__ == "__main__":
    mcp.run(
        transport="streamable-http",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
    )
