"""Second brain: a local notes / memory store as an MCP server (built into maxx).

SQLite with full-text search, at ~/.config/maxx/brain.db. Nothing leaves your
machine. maxx scripts call it as brain__remember(...), brain__recall(...), etc.

  python -m code_mode_mcp.brain        # stdio MCP server (maxx starts it for you)
"""
from __future__ import annotations

from typing import Any

import json
import os
import sqlite3
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
SAFE_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)


def db_path() -> Path:
    home = Path(os.environ.get("CODE_MODE_HOME", Path.home() / ".config" / "maxx")).expanduser()
    return Path(os.environ.get("MAXX_BRAIN_DB", home / "brain.db")).expanduser()


class Brain:
    def __init__(self, path: Path | str | None = None):
        path = Path(path or db_path())
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS notes (
              id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL,
              tags TEXT NOT NULL DEFAULT '', created REAL, updated REAL);
            CREATE INDEX IF NOT EXISTS notes_title ON notes(title);
        """)
        try:
            self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5("
                            "title, body, tags, content='notes', content_rowid='id')")
            self.db.executescript("""
              CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
                INSERT INTO notes_fts(rowid, title, body, tags) VALUES (new.id, new.title, new.body, new.tags); END;
              CREATE TRIGGER IF NOT EXISTS notes_ad AFTER DELETE ON notes BEGIN
                INSERT INTO notes_fts(notes_fts, rowid, title, body, tags) VALUES('delete', old.id, old.title, old.body, old.tags); END;
              CREATE TRIGGER IF NOT EXISTS notes_au AFTER UPDATE ON notes BEGIN
                INSERT INTO notes_fts(notes_fts, rowid, title, body, tags) VALUES('delete', old.id, old.title, old.body, old.tags);
                INSERT INTO notes_fts(rowid, title, body, tags) VALUES (new.id, new.title, new.body, new.tags); END;
            """)
            self.fts = True
        except sqlite3.OperationalError:
            self.fts = False
        self.db.commit()

    @staticmethod
    def _row(r, full=True, preview=240):
        d = {"id": r["id"], "title": r["title"], "tags": [t for t in r["tags"].split(",") if t],
             "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["updated"]))}
        d["body"] = r["body"] if full else (r["body"][:preview] + ("..." if len(r["body"]) > preview else ""))
        return d

    def remember(self, title, body, tags=None, replace=False):
        tags = ",".join(sorted({t.strip().lower() for t in (tags or []) if t.strip()}))
        now = time.time()
        if replace:
            old = self.db.execute("SELECT id FROM notes WHERE title = ? ORDER BY id DESC LIMIT 1", (title,)).fetchone()
            if old:
                self.db.execute("UPDATE notes SET body=?, tags=?, updated=? WHERE id=?", (body, tags, now, old["id"]))
                self.db.commit()
                return {"id": old["id"], "status": "updated"}
        cur = self.db.execute("INSERT INTO notes(title, body, tags, created, updated) VALUES (?,?,?,?,?)",
                              (title, body, tags, now, now))
        self.db.commit()
        return {"id": cur.lastrowid, "status": "saved"}

    def recall(self, query="", tag="", limit=10, full=False):
        limit = max(1, min(int(limit), 100))
        params, where = [], []
        if tag:
            where.append("(',' || n.tags || ',') LIKE ?")
            params.append(f"%,{tag.lower()},%")
        if query and self.fts:
            terms = " OR ".join('"' + w.replace('"', "") + '"' for w in query.split() if w.strip())
            sql = ("SELECT n.* FROM notes_fts f JOIN notes n ON n.id = f.rowid WHERE notes_fts MATCH ? "
                   + ("AND " + " AND ".join(where) if where else "") + " ORDER BY bm25(notes_fts) LIMIT ?")
            rows = self.db.execute(sql, [terms, *params, limit]).fetchall()
        else:
            if query:
                where.append("(n.title LIKE ? OR n.body LIKE ?)")
                params += [f"%{query}%", f"%{query}%"]
            sql = ("SELECT n.* FROM notes n " + ("WHERE " + " AND ".join(where) if where else "")
                   + " ORDER BY n.updated DESC LIMIT ?")
            rows = self.db.execute(sql, [*params, limit]).fetchall()
        return [self._row(r, full) for r in rows]

    def get(self, id=None, title=None):
        if id is not None:
            r = self.db.execute("SELECT * FROM notes WHERE id=?", (int(id),)).fetchone()
        else:
            r = self.db.execute("SELECT * FROM notes WHERE title=? ORDER BY updated DESC LIMIT 1", (title,)).fetchone()
        if not r:
            raise ValueError(f"no note with {'id ' + str(id) if id is not None else 'title ' + repr(title)}")
        return self._row(r)

    def forget(self, id):
        n = self.db.execute("DELETE FROM notes WHERE id=?", (int(id),)).rowcount
        self.db.commit()
        if not n:
            raise ValueError(f"no note with id {id}")
        return {"id": int(id), "status": "deleted"}

    def stats(self):
        n = self.db.execute("SELECT COUNT(*) c FROM notes").fetchone()["c"]
        tags = {}
        for (t,) in self.db.execute("SELECT tags FROM notes"):
            for x in filter(None, t.split(",")):
                tags[x] = tags.get(x, 0) + 1
        return {"notes": n, "tags": tags, "full_text_search": self.fts}


mcp = FastMCP("brain", log_level="WARNING")
_brain: Brain | None = None


def B() -> Brain:
    global _brain
    if _brain is None:
        _brain = Brain()
    return _brain


@mcp.tool(annotations=SAFE_WRITE)
def remember(title: str, body: str, tags: list[str] | None = None, replace: bool = False) -> dict[str, Any]:
    """Save a note to your local second brain. replace=True overwrites the latest note with the same title
    (use it for living documents like 'resume'). Returns {id, status}."""
    return B().remember(title, body, tags, replace)


@mcp.tool(annotations=READ)
def recall(query: str = "", tag: str = "", limit: int = 10, full: bool = False) -> list[dict[str, Any]]:
    """Search notes by words (full-text, best match first) and/or one tag. Empty query lists the newest.
    full=False returns a 240-char preview of each body. Returns [{id, title, tags, updated, body}]."""
    return B().recall(query, tag, limit, full)


@mcp.tool(annotations=READ)
def get_note(id: int | None = None, title: str | None = None) -> dict[str, Any]:
    """Get one full note by id, or the newest note with exactly this title."""
    return B().get(id, title)


@mcp.tool(annotations=DESTRUCTIVE)
def forget(id: int) -> dict[str, Any]:
    """Permanently delete a note by id."""
    return B().forget(id)


@mcp.tool(annotations=READ)
def brain_stats() -> dict[str, Any]:
    """How many notes there are and which tags are used."""
    return B().stats()


if __name__ == "__main__":
    mcp.run("stdio")
