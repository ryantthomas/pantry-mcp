"""The lake itself: normalized SQLite.

The schema is deliberately graph-shaped. Ingredients, tags and recipe-to-recipe
links are their own tables rather than JSON blobs on the recipe row, so
projecting this into Neo4j or a warehouse later is an export, not a rewrite:

    (Recipe)-[:HAS_INGREDIENT {quantity, unit}]->(Ingredient)
    (Recipe)-[:TAGGED {kind}]->(Tag)
    (Recipe)-[:VARIANT_OF|INSPIRED_BY|PAIRS_WITH]->(Recipe)
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from .config import db_path
from .parsing import parse_ingredient, slugify

SCHEMA = """
CREATE TABLE IF NOT EXISTS recipes (
    id             TEXT PRIMARY KEY,
    title          TEXT NOT NULL,
    description    TEXT,
    instructions   TEXT NOT NULL,          -- JSON array of steps
    servings       TEXT,
    prep_minutes   INTEGER,
    cook_minutes   INTEGER,
    total_minutes  INTEGER,
    source_url     TEXT,
    source_type    TEXT NOT NULL DEFAULT 'manual',  -- manual | imported | generated
    notes          TEXT,
    rating         INTEGER,                -- 1-5, set once you've actually cooked it
    times_cooked   INTEGER NOT NULL DEFAULT 0,
    markdown_path  TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingredients (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    name  TEXT NOT NULL UNIQUE COLLATE NOCASE
);

CREATE TABLE IF NOT EXISTS recipe_ingredients (
    recipe_id      TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
    ingredient_id  INTEGER NOT NULL REFERENCES ingredients(id),
    position       INTEGER NOT NULL,
    quantity       REAL,
    unit           TEXT,
    raw_text       TEXT NOT NULL,
    PRIMARY KEY (recipe_id, position)
);

CREATE TABLE IF NOT EXISTS tags (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    name  TEXT NOT NULL UNIQUE COLLATE NOCASE,
    kind  TEXT NOT NULL DEFAULT 'general'   -- cuisine | technique | meal | diet | general
);

CREATE TABLE IF NOT EXISTS recipe_tags (
    recipe_id  TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
    tag_id     INTEGER NOT NULL REFERENCES tags(id),
    PRIMARY KEY (recipe_id, tag_id)
);

CREATE TABLE IF NOT EXISTS recipe_links (
    from_recipe_id  TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
    to_recipe_id    TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
    relation        TEXT NOT NULL,          -- VARIANT_OF | INSPIRED_BY | PAIRS_WITH
    PRIMARY KEY (from_recipe_id, to_recipe_id, relation)
);

CREATE INDEX IF NOT EXISTS idx_ri_ingredient ON recipe_ingredients(ingredient_id);
CREATE INDEX IF NOT EXISTS idx_rt_tag        ON recipe_tags(tag_id);
CREATE INDEX IF NOT EXISTS idx_recipes_total ON recipes(total_minutes);

CREATE VIRTUAL TABLE IF NOT EXISTS recipes_fts USING fts5(
    recipe_id UNINDEXED, title, description, instructions, ingredients_text
);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id(title: str) -> str:
    return f"{slugify(title, 40)}-{uuid.uuid4().hex[:6]}"


def _upsert_lookup(conn: sqlite3.Connection, table: str, name: str, **extra: Any) -> int:
    name = name.strip()
    row = conn.execute(f"SELECT id FROM {table} WHERE name = ?", (name,)).fetchone()
    if row:
        return int(row["id"])
    columns = ["name", *extra]
    placeholders = ", ".join("?" * len(columns))
    cursor = conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})",
        (name, *extra.values()),
    )
    return int(cursor.lastrowid)


# --- writes -----------------------------------------------------------------


def save_recipe(
    *,
    title: str,
    ingredients: Iterable[str],
    instructions: Iterable[str],
    description: str | None = None,
    servings: str | None = None,
    prep_minutes: int | None = None,
    cook_minutes: int | None = None,
    total_minutes: int | None = None,
    tags: Iterable[str] | None = None,
    source_url: str | None = None,
    source_type: str = "manual",
    notes: str | None = None,
    rating: int | None = None,
    recipe_id: str | None = None,
) -> str:
    """Insert or replace a recipe and all of its edges. Returns the recipe id."""
    ingredients = [line for line in ingredients if line and line.strip()]
    instructions = [step for step in instructions if step and step.strip()]
    if not title.strip():
        raise ValueError("title is required")
    if not instructions:
        raise ValueError("a recipe needs at least one instruction step")

    if total_minutes is None and (prep_minutes or cook_minutes):
        total_minutes = (prep_minutes or 0) + (cook_minutes or 0)

    conn = connect()
    try:
        with conn:
            existing = None
            if recipe_id:
                existing = conn.execute(
                    "SELECT created_at FROM recipes WHERE id = ?", (recipe_id,)
                ).fetchone()
            rid = recipe_id or _new_id(title)
            created = existing["created_at"] if existing else _now()

            conn.execute(
                """
                INSERT INTO recipes (id, title, description, instructions, servings,
                                     prep_minutes, cook_minutes, total_minutes,
                                     source_url, source_type, notes, rating,
                                     created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title, description=excluded.description,
                    instructions=excluded.instructions, servings=excluded.servings,
                    prep_minutes=excluded.prep_minutes, cook_minutes=excluded.cook_minutes,
                    total_minutes=excluded.total_minutes, source_url=excluded.source_url,
                    source_type=excluded.source_type, notes=excluded.notes,
                    rating=COALESCE(excluded.rating, recipes.rating),
                    updated_at=excluded.updated_at
                """,
                (
                    rid, title.strip(), description, json.dumps(list(instructions)),
                    servings, prep_minutes, cook_minutes, total_minutes,
                    source_url, source_type, notes, rating, created, _now(),
                ),
            )

            conn.execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?", (rid,))
            for position, line in enumerate(ingredients):
                parsed = parse_ingredient(line)
                # An unparseable line still deserves a node; fall back to raw text.
                name = parsed["name"] or parsed["raw_text"]
                ingredient_id = _upsert_lookup(conn, "ingredients", name)
                conn.execute(
                    """INSERT INTO recipe_ingredients
                       (recipe_id, ingredient_id, position, quantity, unit, raw_text)
                       VALUES (?,?,?,?,?,?)""",
                    (rid, ingredient_id, position, parsed["quantity"],
                     parsed["unit"], parsed["raw_text"]),
                )

            conn.execute("DELETE FROM recipe_tags WHERE recipe_id = ?", (rid,))
            for tag in tags or []:
                if not tag.strip():
                    continue
                tag_id = _upsert_lookup(conn, "tags", tag.strip().lower())
                conn.execute(
                    "INSERT OR IGNORE INTO recipe_tags (recipe_id, tag_id) VALUES (?,?)",
                    (rid, tag_id),
                )

            _reindex(conn, rid, title, description, instructions, ingredients)
        return rid
    finally:
        conn.close()


def _reindex(
    conn: sqlite3.Connection,
    recipe_id: str,
    title: str,
    description: str | None,
    instructions: Iterable[str],
    ingredients: Iterable[str],
) -> None:
    conn.execute("DELETE FROM recipes_fts WHERE recipe_id = ?", (recipe_id,))
    conn.execute(
        """INSERT INTO recipes_fts (recipe_id, title, description, instructions,
                                    ingredients_text)
           VALUES (?,?,?,?,?)""",
        (recipe_id, title, description or "",
         " ".join(instructions), " ".join(ingredients)),
    )


def set_markdown_path(recipe_id: str, path: str) -> None:
    conn = connect()
    try:
        with conn:
            conn.execute(
                "UPDATE recipes SET markdown_path = ? WHERE id = ?", (path, recipe_id)
            )
    finally:
        conn.close()


def rate_recipe(recipe_id: str, rating: int, note: str | None = None) -> bool:
    if not 1 <= rating <= 5:
        raise ValueError("rating must be between 1 and 5")
    conn = connect()
    try:
        with conn:
            cursor = conn.execute(
                """UPDATE recipes
                   SET rating = ?,
                       times_cooked = times_cooked + 1,
                       notes = CASE
                           WHEN ? IS NULL THEN notes
                           WHEN notes IS NULL OR notes = '' THEN ?
                           ELSE notes || char(10) || char(10) || ?
                       END,
                       updated_at = ?
                   WHERE id = ?""",
                (rating, note, note, note, _now(), recipe_id),
            )
        return cursor.rowcount > 0
    finally:
        conn.close()


def link_recipes(from_id: str, to_id: str, relation: str) -> None:
    conn = connect()
    try:
        with conn:
            conn.execute(
                """INSERT OR IGNORE INTO recipe_links
                   (from_recipe_id, to_recipe_id, relation) VALUES (?,?,?)""",
                (from_id, to_id, relation.upper()),
            )
    finally:
        conn.close()


# --- reads ------------------------------------------------------------------


def _fts_query(text: str) -> str:
    """Quote each term so user text can never be read as FTS5 operator syntax."""
    terms = re.findall(r"\w+", text)
    return " ".join(f'"{term}"' for term in terms)


def search_recipes(
    query: str | None = None,
    ingredient: str | None = None,
    tag: str | None = None,
    max_total_minutes: int | None = None,
    min_rating: int | None = None,
    limit: int = 20,
) -> list[dict]:
    conn = connect()
    try:
        clauses: list[str] = []
        params: list[Any] = []

        if query and query.strip():
            match = _fts_query(query)
            if match:
                clauses.append(
                    "r.id IN (SELECT recipe_id FROM recipes_fts WHERE recipes_fts MATCH ?)"
                )
                params.append(match)

        if ingredient and ingredient.strip():
            clauses.append(
                """r.id IN (SELECT ri.recipe_id FROM recipe_ingredients ri
                            JOIN ingredients i ON i.id = ri.ingredient_id
                            WHERE i.name LIKE ?)"""
            )
            params.append(f"%{ingredient.strip().lower()}%")

        if tag and tag.strip():
            clauses.append(
                """r.id IN (SELECT rt.recipe_id FROM recipe_tags rt
                            JOIN tags t ON t.id = rt.tag_id
                            WHERE t.name LIKE ?)"""
            )
            params.append(f"%{tag.strip().lower()}%")

        if max_total_minutes is not None:
            clauses.append("r.total_minutes IS NOT NULL AND r.total_minutes <= ?")
            params.append(max_total_minutes)

        if min_rating is not None:
            clauses.append("r.rating IS NOT NULL AND r.rating >= ?")
            params.append(min_rating)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"""SELECT r.id, r.title, r.description, r.total_minutes, r.servings,
                       r.rating, r.times_cooked, r.source_url, r.updated_at
                FROM recipes r
                {where}
                ORDER BY COALESCE(r.rating, 0) DESC, r.updated_at DESC
                LIMIT ?""",
            (*params, max(1, min(limit, 100))),
        ).fetchall()

        results = [dict(row) for row in rows]
        for result in results:
            result["tags"] = _tags_for(conn, result["id"])
        return results
    finally:
        conn.close()


def _tags_for(conn: sqlite3.Connection, recipe_id: str) -> list[str]:
    rows = conn.execute(
        """SELECT t.name FROM tags t
           JOIN recipe_tags rt ON rt.tag_id = t.id
           WHERE rt.recipe_id = ? ORDER BY t.name""",
        (recipe_id,),
    ).fetchall()
    return [row["name"] for row in rows]


def get_recipe(recipe_id: str) -> dict | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
        if row is None:
            return None

        recipe = dict(row)
        recipe["instructions"] = json.loads(recipe["instructions"])
        recipe["tags"] = _tags_for(conn, recipe_id)
        recipe["ingredients"] = [
            dict(r)
            for r in conn.execute(
                """SELECT ri.raw_text, ri.quantity, ri.unit, i.name
                   FROM recipe_ingredients ri
                   JOIN ingredients i ON i.id = ri.ingredient_id
                   WHERE ri.recipe_id = ? ORDER BY ri.position""",
                (recipe_id,),
            ).fetchall()
        ]
        recipe["links"] = [
            dict(r)
            for r in conn.execute(
                """SELECT rl.relation, rl.to_recipe_id, r2.title
                   FROM recipe_links rl JOIN recipes r2 ON r2.id = rl.to_recipe_id
                   WHERE rl.from_recipe_id = ?""",
                (recipe_id,),
            ).fetchall()
        ]
        return recipe
    finally:
        conn.close()


def pantry_stats() -> dict:
    conn = connect()
    try:
        def count(sql: str) -> int:
            return int(conn.execute(sql).fetchone()[0])

        top = conn.execute(
            """SELECT i.name, COUNT(*) AS uses
               FROM recipe_ingredients ri JOIN ingredients i ON i.id = ri.ingredient_id
               GROUP BY i.name ORDER BY uses DESC, i.name LIMIT 10"""
        ).fetchall()
        return {
            "recipes": count("SELECT COUNT(*) FROM recipes"),
            "distinct_ingredients": count("SELECT COUNT(*) FROM ingredients"),
            "tags": count("SELECT COUNT(*) FROM tags"),
            "rated_recipes": count("SELECT COUNT(*) FROM recipes WHERE rating IS NOT NULL"),
            "top_ingredients": [dict(r) for r in top],
        }
    finally:
        conn.close()
