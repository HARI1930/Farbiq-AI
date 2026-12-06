"""Digital wardrobe and wash history: SQLite on a laptop, Neon Postgres in the cloud (DATABASE_URL)."""
from __future__ import annotations

import json
import re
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


# --------------------------------------------------------------------------- cloud
class CloudError(RuntimeError):
    pass


class NeonWardrobe:
    """Same interface as Wardrobe, stored in a Neon Postgres database so nothing is lost when the
    free cloud server restarts or sleeps.

    Uses Neon's HTTPS SQL endpoint (port 443) with the standard library only - no database driver,
    and it works through office proxies. Garments are also kept in memory, so reads are instant and
    only writes go over the network.
    """

    def __init__(self, database_url: str, timeout_s: float = 15) -> None:
        import urllib.parse
        u = urllib.parse.urlparse(database_url)
        if u.scheme not in ("postgres", "postgresql") or not u.hostname:
            raise CloudError("DATABASE_URL must look like postgresql://user:pass@host/db")
        self.url = database_url
        self.host = u.hostname
        self.endpoints = ["https://" + re.sub(r"^[^.]+\.", "api.", self.host) + "/sql", "https://" + self.host + "/sql"]
        self.timeout = timeout_s
        self._lock = threading.Lock()
        self._q("CREATE TABLE IF NOT EXISTS garments (id TEXT PRIMARY KEY, created DOUBLE PRECISION, data TEXT)")
        self._q("CREATE TABLE IF NOT EXISTS washes (id SERIAL PRIMARY KEY, at DOUBLE PRECISION, data TEXT)")
        self._g: dict[str, dict] = {}
        for i, t, d in self._q("SELECT id, created, data FROM garments")["rows"]:
            self._g[i] = {**json.loads(d), "id": i, "created": float(t)}

    def _q(self, sql: str, params: list | None = None) -> dict:
        import urllib.error
        import urllib.request
        body = json.dumps({"query": sql, "params": [None if p is None else str(p) for p in (params or [])]}).encode()
        headers = {"Content-Type": "application/json", "Neon-Connection-String": self.url,
                   "Neon-Raw-Text-Output": "true", "Neon-Array-Mode": "true"}
        last = ""
        for ep in list(self.endpoints):
            try:
                req = urllib.request.Request(ep, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    out = json.loads(r.read().decode())
                if ep != self.endpoints[0]:
                    self.endpoints.remove(ep)
                    self.endpoints.insert(0, ep)           # remember the endpoint that works
                out.setdefault("rows", [])
                return out
            except urllib.error.HTTPError as e:
                msg = e.read().decode(errors="replace")[:300]
                if e.code < 500 and "message" in msg:      # a real SQL/auth error - don't try the other endpoint
                    raise CloudError(f"cloud database error: {json.loads(msg).get('message', msg)}") from None
                last = f"HTTP {e.code}"
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                last = str(getattr(e, "reason", e))
        raise CloudError(f"cloud database unreachable ({last})")

    # ------------------------------------------------------------- garments
    def all(self) -> list[dict]:
        return sorted((dict(g) for g in self._g.values()), key=lambda g: -g["created"])

    def get(self, gid: str) -> dict | None:
        g = self._g.get(gid)
        return dict(g) if g else None

    def save(self, garment: dict) -> dict:
        data = {k: garment.get(k) for k in GARMENT_FIELDS if garment.get(k) is not None}
        gid = garment.get("id") or uuid.uuid4().hex[:10]
        created = self._g[gid]["created"] if gid in self._g else time.time()
        with self._lock:
            self._q("INSERT INTO garments (id, created, data) VALUES ($1, $2, $3) "
                    "ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data", [gid, created, json.dumps(data)])
            self._g[gid] = {**data, "id": gid, "created": created}
        return self.get(gid)

    def delete(self, gid: str) -> bool:
        with self._lock:
            self._q("DELETE FROM garments WHERE id = $1", [gid])
            return self._g.pop(gid, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._q("DELETE FROM garments")
            self._g.clear()

    def count(self) -> int:
        return len(self._g)

    # --------------------------------------------------------------- washes
    def log_wash(self, record: dict) -> None:
        with self._lock:
            self._q("INSERT INTO washes (at, data) VALUES ($1, $2)", [time.time(), json.dumps(record)])

    def wash_history(self, limit: int = 200) -> list[dict]:
        rows = self._q("SELECT at, data FROM washes ORDER BY id DESC LIMIT $1", [int(limit)])["rows"]
        return [{**json.loads(d), "at": float(t)} for t, d in rows]

    def clear_washes(self) -> None:
        with self._lock:
            self._q("DELETE FROM washes")
