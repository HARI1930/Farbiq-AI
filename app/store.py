"""SQLite digital wardrobe. One row per garment; the garment itself is stored as JSON."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

GARMENT_FIELDS = ("name", "category", "fabric", "colour", "stain", "label_max_temp_c", "label_hand_wash",
                  "label_tumble_dry", "label_iron", "label_bleach", "label_dry_clean", "value_inr",
                  "image", "confidence", "source", "notes")


class Wardrobe:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        with self._conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS garments (id TEXT PRIMARY KEY, created REAL, data TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS washes (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, data TEXT)")

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5)

    # ------------------------------------------------------------- garments
    def all(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT id, created, data FROM garments ORDER BY created DESC").fetchall()
        return [{**json.loads(d), "id": i, "created": t} for i, t, d in rows]

    def get(self, gid: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT id, created, data FROM garments WHERE id=?", (gid,)).fetchone()
        return {**json.loads(row[2]), "id": row[0], "created": row[1]} if row else None

    def save(self, garment: dict) -> dict:
        data = {k: garment.get(k) for k in GARMENT_FIELDS if garment.get(k) is not None}
        gid = garment.get("id") or uuid.uuid4().hex[:10]
        existing = self.get(gid)
        created = existing["created"] if existing else time.time()
        with self._lock, self._conn() as c:
            c.execute("INSERT OR REPLACE INTO garments (id, created, data) VALUES (?, ?, ?)",
                      (gid, created, json.dumps(data)))
        return self.get(gid)

    def delete(self, gid: str) -> bool:
        with self._lock, self._conn() as c:
            return c.execute("DELETE FROM garments WHERE id=?", (gid,)).rowcount > 0

    def clear(self) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM garments")

    def count(self) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM garments").fetchone()[0]

    # --------------------------------------------------------------- washes
    def log_wash(self, record: dict) -> None:
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO washes (at, data) VALUES (?, ?)", (time.time(), json.dumps(record)))

    def wash_history(self, limit: int = 200) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT at, data FROM washes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{**json.loads(d), "at": t} for t, d in rows]

    def clear_washes(self) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM washes")
