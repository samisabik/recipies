"""SQLite layer for the weekly recipe webapp.

One DB at <project_root>/data/recipes.db. Four tables: weeks, recipes,
ratings, shopping_lists. All recipe content lives here — no JSON files on disk.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_ROOT / "data" / "recipes.db"

# Fallback when a recipe is missing colour (e.g. malformed model output)
DEFAULT_RECIPE_COLOR = "#a07d56"

SCHEMA = """
CREATE TABLE IF NOT EXISTS weeks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    week_date TEXT NOT NULL UNIQUE,
    subtitle TEXT,
    dietary_tagline TEXT,
    footer_pills TEXT,
    partner_note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS recipes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    week_id INTEGER NOT NULL REFERENCES weeks(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    name TEXT NOT NULL,
    cuisine TEXT,
    category TEXT,
    time_min INTEGER,
    color TEXT,
    gluten_free INTEGER DEFAULT 1,
    tagline TEXT,
    ingredients TEXT NOT NULL,
    steps TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ratings (
    recipe_id INTEGER PRIMARY KEY REFERENCES recipes(id) ON DELETE CASCADE,
    stars INTEGER,
    notes TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS shopping_lists (
    week_id INTEGER PRIMARY KEY REFERENCES weeks(id) ON DELETE CASCADE,
    selected_recipes TEXT,
    items TEXT,
    ocado_results TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_recipes_week ON recipes(week_id, position);

CREATE TABLE IF NOT EXISTS gen_attempts (
    ip TEXT PRIMARY KEY,
    failures INTEGER NOT NULL DEFAULT 0,
    last_failed_at INTEGER
);
"""


@contextmanager
def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.executescript(SCHEMA)


# ---------------------------------------------------------------------------
# Weeks
# ---------------------------------------------------------------------------

def list_weeks() -> list[dict]:
    """All weeks, newest first, with avg rating + recipe count."""
    with connect() as conn:
        rows = conn.execute("""
            SELECT
                w.id, w.week_date, w.subtitle, w.dietary_tagline,
                w.footer_pills, w.partner_note, w.created_at,
                COUNT(r.id) AS recipe_count,
                ROUND(AVG(rt.stars), 2) AS avg_rating,
                SUM(CASE WHEN rt.stars IS NOT NULL THEN 1 ELSE 0 END) AS rated_count
            FROM weeks w
            LEFT JOIN recipes r ON r.week_id = w.id
            LEFT JOIN ratings rt ON rt.recipe_id = r.id
            GROUP BY w.id
            ORDER BY w.week_date DESC
        """).fetchall()
    return [dict(r) for r in rows]


def latest_week() -> dict | None:
    weeks = list_weeks()
    return weeks[0] if weeks else None


def current_week() -> dict | None:
    """The week whose Monday is the most recent on-or-before today.

    Future-dated weeks (e.g. one generated for next Monday) are excluded.
    """
    import datetime as _dt
    today = _dt.date.today()
    this_monday = (today - _dt.timedelta(days=today.weekday())).isoformat()
    with connect() as conn:
        row = conn.execute("""
            SELECT id, week_date FROM weeks
            WHERE week_date <= ?
            ORDER BY week_date DESC
            LIMIT 1
        """, (this_monday,)).fetchone()
    return dict(row) if row else None


def next_upcoming_week() -> dict | None:
    """The earliest week whose Monday is strictly after today's Monday."""
    import datetime as _dt
    today = _dt.date.today()
    this_monday = (today - _dt.timedelta(days=today.weekday())).isoformat()
    with connect() as conn:
        row = conn.execute("""
            SELECT id, week_date FROM weeks
            WHERE week_date > ?
            ORDER BY week_date ASC
            LIMIT 1
        """, (this_monday,)).fetchone()
    return dict(row) if row else None


def get_week(week_id: int) -> dict | None:
    """Full week data shaped like the original recipe_data.json."""
    with connect() as conn:
        w = conn.execute("SELECT * FROM weeks WHERE id = ?", (week_id,)).fetchone()
        if not w:
            return None
        recipes = conn.execute("""
            SELECT r.*, rt.stars, rt.notes
            FROM recipes r
            LEFT JOIN ratings rt ON rt.recipe_id = r.id
            WHERE r.week_id = ?
            ORDER BY r.position
        """, (week_id,)).fetchall()
    return {
        "id": w["id"],
        "week": w["week_date"],
        "subtitle": w["subtitle"] or "",
        "dietary_tagline": w["dietary_tagline"] or "",
        "footer_pills": json.loads(w["footer_pills"] or "[]"),
        "partner_note": w["partner_note"] or "",
        "recipes": [
            {
                "id": r["id"],
                "name": r["name"],
                "cuisine": r["cuisine"] or "",
                "category": r["category"] or "veggie",
                "time_min": r["time_min"] or 0,
                "color": r["color"] or DEFAULT_RECIPE_COLOR,
                "gluten_free": bool(r["gluten_free"]),
                "tagline": r["tagline"] or "",
                "ingredients": json.loads(r["ingredients"]),
                "steps": json.loads(r["steps"]),
                "stars": r["stars"],
                "notes": r["notes"] or "",
            }
            for r in recipes
        ],
    }


def upsert_week(data: dict) -> int:
    """Insert or replace a week + its recipes. Returns week_id."""
    week_date = data["week"]
    with connect() as conn:
        existing = conn.execute(
            "SELECT id FROM weeks WHERE week_date = ?", (week_date,)
        ).fetchone()
        if existing:
            week_id = existing["id"]
            conn.execute("""
                UPDATE weeks SET
                    subtitle = ?, dietary_tagline = ?, footer_pills = ?, partner_note = ?
                WHERE id = ?
            """, (
                data.get("subtitle", ""),
                data.get("dietary_tagline", ""),
                json.dumps(data.get("footer_pills", [])),
                data.get("partner_note", ""),
                week_id,
            ))
            conn.execute("DELETE FROM recipes WHERE week_id = ?", (week_id,))
        else:
            cur = conn.execute("""
                INSERT INTO weeks (week_date, subtitle, dietary_tagline, footer_pills, partner_note)
                VALUES (?, ?, ?, ?, ?)
            """, (
                week_date,
                data.get("subtitle", ""),
                data.get("dietary_tagline", ""),
                json.dumps(data.get("footer_pills", [])),
                data.get("partner_note", ""),
            ))
            week_id = cur.lastrowid

        for pos, r in enumerate(data["recipes"]):
            conn.execute("""
                INSERT INTO recipes (
                    week_id, position, name, cuisine, category, time_min,
                    color, gluten_free, tagline, ingredients, steps
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                week_id, pos, r["name"],
                r.get("cuisine", ""), r.get("category", "veggie"),
                int(r.get("time_min") or 0),
                r.get("color", DEFAULT_RECIPE_COLOR),
                1 if r.get("gluten_free", True) else 0,
                r.get("tagline", ""),
                json.dumps(r["ingredients"]),
                json.dumps(r["steps"]),
            ))
    return week_id


def delete_week(week_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM weeks WHERE id = ?", (week_id,))


def get_recipe(recipe_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("""
            SELECT r.*, rt.stars, rt.notes
            FROM recipes r
            LEFT JOIN ratings rt ON rt.recipe_id = r.id
            WHERE r.id = ?
        """, (recipe_id,)).fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "name": row["name"],
        "cuisine": row["cuisine"] or "",
        "category": row["category"] or "veggie",
        "time_min": row["time_min"] or 0,
        "color": row["color"] or DEFAULT_RECIPE_COLOR,
        "gluten_free": bool(row["gluten_free"]),
        "tagline": row["tagline"] or "",
        "ingredients": json.loads(row["ingredients"]),
        "steps": json.loads(row["steps"]),
        "stars": row["stars"],
        "notes": row["notes"] or "",
    }


# ---------------------------------------------------------------------------
# Ratings
# ---------------------------------------------------------------------------

def set_rating(recipe_id: int, stars: int | None, notes: str = "") -> None:
    with connect() as conn:
        conn.execute("""
            INSERT INTO ratings (recipe_id, stars, notes, updated_at)
            VALUES (?, ?, ?, datetime('now'))
            ON CONFLICT(recipe_id) DO UPDATE SET
                stars = excluded.stars,
                notes = excluded.notes,
                updated_at = excluded.updated_at
        """, (recipe_id, stars, notes))


def get_rating(recipe_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT stars, notes FROM ratings WHERE recipe_id = ?", (recipe_id,)
        ).fetchone()
    return dict(row) if row else None


def all_rated_recipes(min_stars: int | None = None) -> list[dict]:
    """Flat list of every rated recipe across all weeks. For training-prompt building."""
    sql = """
        SELECT
            r.id, r.name, r.cuisine, r.category, r.time_min,
            rt.stars, rt.notes,
            w.week_date
        FROM recipes r
        JOIN weeks w ON w.id = r.week_id
        JOIN ratings rt ON rt.recipe_id = r.id
        WHERE rt.stars IS NOT NULL
          AND (? IS NULL OR rt.stars >= ?)
        ORDER BY rt.stars DESC, w.week_date DESC
    """
    with connect() as conn:
        rows = conn.execute(sql, (min_stars, min_stars)).fetchall()
    return [dict(r) for r in rows]


def all_recipe_names(limit_weeks: int | None = None) -> list[dict]:
    """Names + cuisines of all recipes, for the 'don't repeat' check during generation."""
    sql = """
        SELECT r.name, r.cuisine, r.category, w.week_date
        FROM recipes r
        JOIN weeks w ON w.id = r.week_id
        ORDER BY w.week_date DESC, r.position
    """
    with connect() as conn:
        rows = conn.execute(sql).fetchall()
    out = [dict(r) for r in rows]
    if limit_weeks is not None:
        seen_weeks: set[str] = set()
        result = []
        for r in out:
            seen_weeks.add(r["week_date"])
            if len(seen_weeks) > limit_weeks:
                break
            result.append(r)
        return result
    return out


# ---------------------------------------------------------------------------
# Shopping lists
# ---------------------------------------------------------------------------

def get_shopping(week_id: int) -> dict:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM shopping_lists WHERE week_id = ?", (week_id,)
        ).fetchone()
    if not row:
        return {"selected_recipes": [], "items": [], "ocado_results": None}
    return {
        "selected_recipes": json.loads(row["selected_recipes"] or "[]"),
        "items": json.loads(row["items"] or "[]"),
        "ocado_results": json.loads(row["ocado_results"]) if row["ocado_results"] else None,
    }


def save_shopping(
    week_id: int,
    selected_recipes: list[int],
    items: list[dict],
    ocado_results: list[dict] | None,
) -> None:
    with connect() as conn:
        conn.execute("""
            INSERT INTO shopping_lists (week_id, selected_recipes, items, ocado_results, updated_at)
            VALUES (?, ?, ?, ?, datetime('now'))
            ON CONFLICT(week_id) DO UPDATE SET
                selected_recipes = excluded.selected_recipes,
                items = excluded.items,
                ocado_results = excluded.ocado_results,
                updated_at = excluded.updated_at
        """, (
            week_id,
            json.dumps(selected_recipes),
            json.dumps(items),
            json.dumps(ocado_results) if ocado_results is not None else None,
        ))


def gen_attempt_state(ip: str) -> tuple[int, int | None]:
    with connect() as conn:
        row = conn.execute(
            "SELECT failures, last_failed_at FROM gen_attempts WHERE ip = ?",
            (ip,),
        ).fetchone()
    if row is None:
        return 0, None
    return int(row["failures"]), row["last_failed_at"]


def gen_attempt_record_failure(ip: str, now: int) -> int:
    with connect() as conn:
        conn.execute("""
            INSERT INTO gen_attempts (ip, failures, last_failed_at)
            VALUES (?, 1, ?)
            ON CONFLICT(ip) DO UPDATE SET
                failures = failures + 1,
                last_failed_at = excluded.last_failed_at
        """, (ip, now))
        row = conn.execute(
            "SELECT failures FROM gen_attempts WHERE ip = ?", (ip,)
        ).fetchone()
    return int(row["failures"])


def gen_attempt_clear(ip: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM gen_attempts WHERE ip = ?", (ip,))
