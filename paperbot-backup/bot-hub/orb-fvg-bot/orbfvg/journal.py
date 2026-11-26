"""Persistence for the paper bot: SQLite trade journal, JSONL event log, and a
status.json the bot-hub dashboard can poll."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from .engine import Trade, NY

_COLS = list(Trade.__dataclass_fields__)


class Journal:
    def __init__(self, data_dir: str | Path, mode: str = "paper"):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        self.db = sqlite3.connect(self.dir / "trades.db")
        cols = ", ".join(f"{c}" for c in _COLS)
        self.db.execute(f"CREATE TABLE IF NOT EXISTS trades (id INTEGER PRIMARY KEY, mode TEXT, {cols})")
        self.db.commit()
        self.events = (self.dir / "events.jsonl").open("a")

    def event(self, kind: str, data: dict) -> None:
        rec = {"at": datetime.now(NY).isoformat(timespec="seconds"), "kind": kind, **data}
        self.events.write(json.dumps(rec, default=str) + "\n")
        self.events.flush()
        if kind == "exit":
            vals = [data[c] for c in _COLS]
            q = ", ".join("?" for _ in _COLS)
            self.db.execute(f"INSERT INTO trades (mode, {', '.join(_COLS)}) VALUES (?, {q})",
                            [self.mode, *vals])
            self.db.commit()

    def all_trades(self) -> list[Trade]:
        rows = self.db.execute(f"SELECT {', '.join(_COLS)} FROM trades WHERE mode=? ORDER BY id",
                               [self.mode]).fetchall()
        return [Trade(*r) for r in rows]

    def write_status(self, status: dict) -> None:
        p = self.dir / "status.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(status, indent=2, default=str))
        tmp.replace(p)
