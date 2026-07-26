"""The lake itself: normalized SQLite.

The schema is deliberately graph-shaped. Ingredients, tags and recipe-to-recipe
links are their own tables rather than JSON blobs on the recipe row, so
projecting this into Neo4j or a warehouse later is an export, not a rewrite:

    (Recipe)-[:HAS_INGREDIENT {quantity, unit}]->(Ingredient)
    (Recipe)-[:TAGGED {kind}]->(Tag)
    (Recipe)-[:VARIANT_OF|INSPIRED_BY|PAIRS_WITH]->(Recipe)
    (Ingredient)<-[:IN_STOCK]-(Inventory)

That shared Ingredient node is what makes "what can I cook right now?" a join
instead of a guess: stocking 'chickpeas' once matches every recipe using them.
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

# Assumed to be on hand in any kitchen, so they never count as "missing".
# Users can mark more via stock_pantry(..., staple=True).
DEFAULT_STAPLES = (
    "salt", "kosher salt", "sea salt", "pepper", "black pepper", "water",
    "oil", "olive oil", "neutral oil", "vegetable oil", "cooking oil",
)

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
    status         TEXT NOT NULL DEFAULT 'saved',   -- candidate | saved | archived
    notes          TEXT,
    rating         INTEGER,                -- 1-5, set once you've actually cooked it
    times_cooked   INTEGER NOT NULL DEFAULT 0,
    markdown_path  TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingredients (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
    is_staple  INTEGER NOT NULL DEFAULT 0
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

-- What's actually in the kitchen right now.
CREATE TABLE IF NOT EXISTS inventory (
    ingredient_id  INTEGER PRIMARY KEY REFERENCES ingredients(id),
    quantity       REAL,
    unit           TEXT,
    note           TEXT,
    updated_at     TEXT NOT NULL
);

-- Every proposal and verdict, so preference signal survives the conversation.
CREATE TABLE IF NOT EXISTS decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_id   TEXT REFERENCES recipes(id) ON DELETE CASCADE,
    batch       TEXT,
    action      TEXT NOT NULL,      -- proposed | accepted | rejected | cooked
    reason      TEXT,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ri_ingredient ON recipe_ingredients(ingredient_id);
CREATE INDEX IF NOT EXISTS idx_rt_tag        ON recipe_tags(tag_id);
CREATE INDEX IF NOT EXISTS idx_recipes_total ON recipes(total_minutes);
CREATE INDEX IF NOT EXISTS idx_recipes_status ON recipes(status);
CREATE INDEX IF NOT EXISTS idx_decisions_batch ON decisions(batch);

CREATE VIRTUAL TABLE IF NOT EXISTS recipes_fts USING fts5(
    recipe_id UNINDEXED, title, description, instructions, ingredients_text
);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a pantry was first created.

    CREATE TABLE IF NOT EXISTS silently does nothing on an existing table, so
    new columns need an explicit ALTER for anyone upgrading from 0.1.
    """
    for table, column, ddl in (
        ("recipes", "status", "ALTER TABLE recipes ADD COLUMN status TEXT NOT NULL DEFAULT 'saved'"),
        ("ingredients", "is_staple", "ALTER TABLE ingredients ADD COLUMN is_staple INTEGER NOT NULL DEFAULT 0"),
    ):
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if columns and column not in columns:
            conn.execute(ddl)


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id(title: str) -> str:
    return f"{slugify(title, 40)}-{uuid.uuid4().hex[:6]}"


def _staple_sql(alias: str = "i") -> tuple[str, list[str]]:
    """SQL fragment matching ingredients that don't count as missing."""
    placeholders = ", ".join("?" * len(DEFAULT_STAPLES))
    return (
        f"({alias}.is_staple = 1 OR {alias}.name IN ({placeholders}))",
        list(DEFAULT_STAPLES),
    )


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
    status: str = "saved",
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
                                     source_url, source_type, status, notes, rating,
                                     created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title, description=excluded.description,
                    instructions=excluded.instructions, servings=excluded.servings,
                    prep_minutes=excluded.prep_minutes, cook_minutes=excluded.cook_minutes,
                    total_minutes=excluded.total_minutes, source_url=excluded.source_url,
                    source_type=excluded.source_type, status=excluded.status,
                    notes=excluded.notes,
                    rating=COALESCE(excluded.rating, recipes.rating),
                    updated_at=excluded.updated_at
                """,
                (
                    rid, title.strip(), description, json.dumps(list(instructions)),
                    servings, prep_minutes, cook_minutes, total_minutes,
                    source_url, source_type, status, notes, rating, created, _now(),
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


def journal(recipe_id: str | None, action: str, reason: str | None = None,
            batch: str | None = None) -> None:
    conn = connect()
    try:
        with conn:
            conn.execute(
                """INSERT INTO decisions (recipe_id, batch, action, reason, created_at)
                   VALUES (?,?,?,?,?)""",
                (recipe_id, batch, action, reason, _now()),
            )
    finally:
        conn.close()


def propose_candidates(candidates: list[dict], context: str | None = None) -> dict:
    """Persist proposed recipes immediately, before the user has chosen.

    This is what makes the workflow crash-safe: the options exist in the lake
    the moment they're generated, so an abandoned conversation still leaves a
    trail instead of nothing.
    """
    batch = uuid.uuid4().hex[:12]
    proposed = []
    for candidate in candidates:
        payload = {**candidate, "status": "candidate"}
        payload.setdefault("source_type", "generated")
        recipe_id = save_recipe(**payload)
        journal(recipe_id, "proposed", context, batch)
        proposed.append({"id": recipe_id, "title": candidate["title"]})
    return {"batch": batch, "candidates": proposed}


def promote_candidate(recipe_id: str, reason: str | None = None) -> dict:
    """Accept one candidate; archive and journal the rest of its batch."""
    conn = connect()
    try:
        with conn:
            row = conn.execute(
                """SELECT batch FROM decisions
                   WHERE recipe_id = ? AND action = 'proposed'
                   ORDER BY id DESC LIMIT 1""",
                (recipe_id,),
            ).fetchone()
            batch = row["batch"] if row else None

            conn.execute(
                "UPDATE recipes SET status = 'saved', updated_at = ? WHERE id = ?",
                (_now(), recipe_id),
            )
            conn.execute(
                """INSERT INTO decisions (recipe_id, batch, action, reason, created_at)
                   VALUES (?,?,?,?,?)""",
                (recipe_id, batch, "accepted", reason, _now()),
            )

            chosen = conn.execute(
                "SELECT title FROM recipes WHERE id = ?", (recipe_id,)
            ).fetchone()
            # The reason the user gave is why they *accepted*; recording it
            # verbatim on the rejections would misread later.
            passed_over = f"passed over in favor of {chosen['title']}" if chosen else None

            rejected: list[str] = []
            if batch:
                siblings = conn.execute(
                    """SELECT DISTINCT recipe_id FROM decisions
                       WHERE batch = ? AND action = 'proposed' AND recipe_id != ?""",
                    (batch, recipe_id),
                ).fetchall()
                for sibling in siblings:
                    sid = sibling["recipe_id"]
                    conn.execute(
                        "UPDATE recipes SET status = 'archived' WHERE id = ? AND status = 'candidate'",
                        (sid,),
                    )
                    conn.execute(
                        """INSERT INTO decisions (recipe_id, batch, action, reason, created_at)
                           VALUES (?,?,?,?,?)""",
                        (sid, batch, "rejected", passed_over, _now()),
                    )
                    rejected.append(sid)
        return {"accepted": recipe_id, "batch": batch, "rejected": rejected}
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
                       status = CASE WHEN status = 'candidate' THEN 'saved' ELSE status END,
                       notes = CASE
                           WHEN ? IS NULL THEN notes
                           WHEN notes IS NULL OR notes = '' THEN ?
                           ELSE notes || char(10) || char(10) || ?
                       END,
                       updated_at = ?
                   WHERE id = ?""",
                (rating, note, note, note, _now(), recipe_id),
            )
            if cursor.rowcount:
                conn.execute(
                    """INSERT INTO decisions (recipe_id, action, reason, created_at)
                       VALUES (?,?,?,?)""",
                    (recipe_id, "cooked", note, _now()),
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


# --- inventory --------------------------------------------------------------


def stock_pantry(items: Iterable[str], staple: bool = False) -> list[dict]:
    """Record that these ingredients are on hand.

    Lines go through the same parser recipes use, so 'a bag of chickpeas' and
    '2 cans chickpeas, drained' both land on the shared 'chickpeas' node.
    """
    stocked: list[dict] = []
    conn = connect()
    try:
        with conn:
            for line in items:
                if not line or not line.strip():
                    continue
                parsed = parse_ingredient(line)
                name = parsed["name"] or parsed["raw_text"]
                ingredient_id = _upsert_lookup(conn, "ingredients", name)
                if staple:
                    conn.execute(
                        "UPDATE ingredients SET is_staple = 1 WHERE id = ?",
                        (ingredient_id,),
                    )
                conn.execute(
                    """INSERT INTO inventory (ingredient_id, quantity, unit, note, updated_at)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(ingredient_id) DO UPDATE SET
                           quantity=excluded.quantity, unit=excluded.unit,
                           note=excluded.note, updated_at=excluded.updated_at""",
                    (ingredient_id, parsed["quantity"], parsed["unit"],
                     parsed["raw_text"], _now()),
                )
                stocked.append({"name": name, "quantity": parsed["quantity"],
                                "unit": parsed["unit"]})
        return stocked
    finally:
        conn.close()


def list_inventory() -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(
            """SELECT i.name, i.is_staple, inv.quantity, inv.unit, inv.note, inv.updated_at
               FROM inventory inv JOIN ingredients i ON i.id = inv.ingredient_id
               ORDER BY i.name"""
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def use_up(names: Iterable[str]) -> list[str]:
    """Remove ingredients from inventory, matching on the canonical name."""
    removed: list[str] = []
    conn = connect()
    try:
        with conn:
            for raw in names:
                if not raw or not raw.strip():
                    continue
                name = parse_ingredient(raw)["name"] or raw.strip().lower()
                cursor = conn.execute(
                    """DELETE FROM inventory WHERE ingredient_id IN
                       (SELECT id FROM ingredients WHERE name = ?)""",
                    (name,),
                )
                if cursor.rowcount:
                    removed.append(name)
        return removed
    finally:
        conn.close()


def find_recipes_i_can_make(missing_at_most: int = 0, limit: int = 20) -> list[dict]:
    """Recipes rankable by how little you'd have to buy.

    Staples never count as missing — nobody wants 'you're missing: salt'.
    """
    staple_clause, staple_params = _staple_sql("i")
    conn = connect()
    try:
        rows = conn.execute(
            f"""SELECT r.id, r.title, r.total_minutes, r.servings, r.rating,
                       SUM(CASE WHEN inv.ingredient_id IS NULL AND NOT {staple_clause}
                                THEN 1 ELSE 0 END) AS missing_count
                FROM recipes r
                JOIN recipe_ingredients ri ON ri.recipe_id = r.id
                JOIN ingredients i ON i.id = ri.ingredient_id
                LEFT JOIN inventory inv ON inv.ingredient_id = i.id
                WHERE r.status = 'saved'
                GROUP BY r.id
                HAVING missing_count <= ?
                ORDER BY missing_count ASC, COALESCE(r.rating, 0) DESC, r.updated_at DESC
                LIMIT ?""",
            (*staple_params, max(0, missing_at_most), max(1, min(limit, 100))),
        ).fetchall()

        results = []
        for row in rows:
            recipe = dict(row)
            missing = conn.execute(
                f"""SELECT i.name FROM recipe_ingredients ri
                    JOIN ingredients i ON i.id = ri.ingredient_id
                    LEFT JOIN inventory inv ON inv.ingredient_id = i.id
                    WHERE ri.recipe_id = ? AND inv.ingredient_id IS NULL
                          AND NOT {staple_clause}
                    ORDER BY i.name""",
                (recipe["id"], *staple_params),
            ).fetchall()
            recipe["missing"] = [r["name"] for r in missing]
            recipe["tags"] = _tags_for(conn, recipe["id"])
            results.append(recipe)
        return results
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
    include_candidates: bool = False,
) -> list[dict]:
    conn = connect()
    try:
        clauses: list[str] = []
        params: list[Any] = []

        if not include_candidates:
            clauses.append("r.status = 'saved'")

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
                       r.rating, r.times_cooked, r.source_url, r.status, r.updated_at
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


def decision_history(limit: int = 50) -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(
            """SELECT d.action, d.reason, d.batch, d.created_at, d.recipe_id, r.title
               FROM decisions d LEFT JOIN recipes r ON r.id = d.recipe_id
               ORDER BY d.id DESC LIMIT ?""",
            (max(1, min(limit, 200)),),
        ).fetchall()
        return [dict(row) for row in rows]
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
               JOIN recipes r ON r.id = ri.recipe_id AND r.status = 'saved'
               GROUP BY i.name ORDER BY uses DESC, i.name LIMIT 10"""
        ).fetchall()
        return {
            "recipes": count("SELECT COUNT(*) FROM recipes WHERE status = 'saved'"),
            "candidates": count("SELECT COUNT(*) FROM recipes WHERE status = 'candidate'"),
            "distinct_ingredients": count("SELECT COUNT(*) FROM ingredients"),
            "in_stock": count("SELECT COUNT(*) FROM inventory"),
            "tags": count("SELECT COUNT(*) FROM tags"),
            "rated_recipes": count(
                "SELECT COUNT(*) FROM recipes WHERE rating IS NOT NULL AND status = 'saved'"
            ),
            "top_ingredients": [dict(r) for r in top],
        }
    finally:
        conn.close()
