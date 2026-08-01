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

from . import units
from .config import db_path
from .parsing import parse_ingredient, parse_servings, singularize, slugify
from .units import pluralize

# Assumed to be on hand in any kitchen, so they never count as "missing".
# Users can mark more via stock_pantry(..., staple=True).
DEFAULT_STAPLES = (
    "salt", "kosher salt", "sea salt", "pepper", "black pepper", "water",
    "oil", "olive oil", "neutral oil", "vegetable oil", "cooking oil",
)
_STAPLE_KEYS = tuple(singularize(name) for name in DEFAULT_STAPLES)

# The seed table stays readable with natural keys; identity needs the
# singularized ones. units.py can't do this itself without importing parsing,
# which already imports units.
_DENSITIES = {
    singularize(name): grams for name, grams in units.SEED_DENSITIES.items()
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS recipes (
    id             TEXT PRIMARY KEY,
    title          TEXT NOT NULL,
    description    TEXT,
    instructions   TEXT NOT NULL,          -- JSON array of steps
    servings       TEXT,
    servings_count INTEGER,                 -- numeric base for scaling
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

-- `name` is what to show — whatever the first recipe called it. `match_key` is
-- what to join on, so 'egg' and 'eggs' are one node. The unique index on
-- match_key is created in _migrate, not here: connect() runs this script before
-- the merge, and an existing pantry still has duplicates at that point.
CREATE TABLE IF NOT EXISTS ingredients (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL UNIQUE COLLATE NOCASE,
    match_key      TEXT,
    is_staple      INTEGER NOT NULL DEFAULT 0,
    grams_per_cup  REAL                     -- density, for volume<->mass
);

CREATE TABLE IF NOT EXISTS recipe_ingredients (
    recipe_id      TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
    ingredient_id  INTEGER NOT NULL REFERENCES ingredients(id),
    position       INTEGER NOT NULL,
    quantity       REAL,
    unit           TEXT,
    base_quantity  REAL,                    -- ml for volume, g for mass
    dimension      TEXT,                    -- volume | mass | count:<unit>
    prep           TEXT,                    -- 'finely diced'
    note           TEXT,                    -- 'plus more for garnish'
    optional       INTEGER NOT NULL DEFAULT 0,
    scalable       INTEGER NOT NULL DEFAULT 1,
    ingredient_group TEXT,                  -- 'For the sauce'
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
    base_quantity  REAL,
    dimension      TEXT,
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
        # 0.3: structured quantities and scaling.
        ("recipes", "servings_count", "ALTER TABLE recipes ADD COLUMN servings_count INTEGER"),
        ("ingredients", "grams_per_cup", "ALTER TABLE ingredients ADD COLUMN grams_per_cup REAL"),
        ("recipe_ingredients", "base_quantity", "ALTER TABLE recipe_ingredients ADD COLUMN base_quantity REAL"),
        ("recipe_ingredients", "dimension", "ALTER TABLE recipe_ingredients ADD COLUMN dimension TEXT"),
        ("recipe_ingredients", "prep", "ALTER TABLE recipe_ingredients ADD COLUMN prep TEXT"),
        ("recipe_ingredients", "note", "ALTER TABLE recipe_ingredients ADD COLUMN note TEXT"),
        ("recipe_ingredients", "optional", "ALTER TABLE recipe_ingredients ADD COLUMN optional INTEGER NOT NULL DEFAULT 0"),
        ("recipe_ingredients", "scalable", "ALTER TABLE recipe_ingredients ADD COLUMN scalable INTEGER NOT NULL DEFAULT 1"),
        ("recipe_ingredients", "ingredient_group", "ALTER TABLE recipe_ingredients ADD COLUMN ingredient_group TEXT"),
        ("inventory", "base_quantity", "ALTER TABLE inventory ADD COLUMN base_quantity REAL"),
        ("inventory", "dimension", "ALTER TABLE inventory ADD COLUMN dimension TEXT"),
        # 0.3.1: one node per ingredient regardless of singular/plural.
        ("ingredients", "match_key", "ALTER TABLE ingredients ADD COLUMN match_key TEXT"),
    ):
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if columns and column not in columns:
            conn.execute(ddl)

    _backfill(conn)
    # Only safe once _merge_ingredient_nodes has run: an upgrading pantry has
    # duplicate keys until then.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_ingredients_key "
        "ON ingredients(match_key)"
    )


SCHEMA_VERSION = 4


def _backfill(conn: sqlite3.Connection) -> None:
    """Populate columns added in 0.3 for rows written before they existed.

    Adding the columns isn't enough: a recipe saved by 0.2 has no base
    quantities, so scaling it would silently do nothing. Everything needed is
    already in raw_text, so the fix is to run it back through the parser once.
    Tracked with PRAGMA user_version so it happens exactly once per pantry.
    """
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version >= SCHEMA_VERSION:
        return

    for row in conn.execute(
        "SELECT recipe_id, position, raw_text FROM recipe_ingredients"
    ).fetchall():
        parsed = parse_ingredient(row["raw_text"])
        conn.execute(
            """UPDATE recipe_ingredients
               SET base_quantity = ?, dimension = ?, prep = ?, note = ?,
                   optional = ?, scalable = ?
               WHERE recipe_id = ? AND position = ?""",
            (parsed["base_quantity"], parsed["dimension"], parsed["prep"],
             parsed["note"], int(parsed["optional"]), int(parsed["scalable"]),
             row["recipe_id"], row["position"]),
        )

    for row in conn.execute("SELECT id, servings FROM recipes").fetchall():
        conn.execute(
            "UPDATE recipes SET servings_count = ? WHERE id = ?",
            (parse_servings(row["servings"]), row["id"]),
        )

    # Inventory stashes the original line in `note`.
    for row in conn.execute("SELECT ingredient_id, note FROM inventory").fetchall():
        parsed = parse_ingredient(row["note"] or "")
        conn.execute(
            "UPDATE inventory SET base_quantity = ?, dimension = ? WHERE ingredient_id = ?",
            (parsed["base_quantity"], parsed["dimension"], row["ingredient_id"]),
        )

    _merge_ingredient_nodes(conn)

    for row in conn.execute("SELECT id, match_key FROM ingredients").fetchall():
        _seed_density(conn, row["id"], row["match_key"])

    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def _merge_ingredient_nodes(conn: sqlite3.Connection) -> None:
    """Collapse ingredients that differ only by singular/plural into one node.

    Pantries written before 0.3.1 have 'egg' and 'eggs' as separate rows, which
    means stocking one doesn't satisfy a recipe wanting the other. Everything
    pointing at the losing rows is repointed before they're deleted.
    """
    groups: dict[str, list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT id, name, is_staple, grams_per_cup FROM ingredients ORDER BY id"
    ).fetchall():
        groups.setdefault(singularize(row["name"]), []).append(row)

    for key, rows in groups.items():
        # Keep the spelling that's actually used most; ties go to whichever
        # arrived first.
        def usage(row: sqlite3.Row) -> tuple[int, int]:
            count = conn.execute(
                "SELECT COUNT(*) FROM recipe_ingredients WHERE ingredient_id = ?",
                (row["id"],),
            ).fetchone()[0]
            return (-int(count), int(row["id"]))

        survivor, *losers = sorted(rows, key=usage)
        conn.execute(
            """UPDATE ingredients SET match_key = ?,
                   is_staple = ?, grams_per_cup = COALESCE(grams_per_cup, ?)
               WHERE id = ?""",
            (key,
             int(any(r["is_staple"] for r in rows)),
             next((r["grams_per_cup"] for r in rows
                   if r["grams_per_cup"] is not None), None),
             survivor["id"]),
        )

        for loser in losers:
            # recipe_ingredients is keyed (recipe_id, position), so repointing
            # can't collide.
            conn.execute(
                "UPDATE recipe_ingredients SET ingredient_id = ? WHERE ingredient_id = ?",
                (survivor["id"], loser["id"]),
            )
            _merge_inventory(conn, survivor["id"], loser["id"])
            conn.execute("DELETE FROM ingredients WHERE id = ?", (loser["id"],))


def _merge_inventory(conn: sqlite3.Connection, keep_id: int, drop_id: int) -> None:
    """Move a stock entry onto the surviving ingredient.

    Unlike recipe_ingredients, `inventory` is keyed *on* ingredient_id, so if
    both spellings were stocked the repoint would violate the primary key. Only
    one can survive, and the more recently updated entry is the truer picture of
    what's actually in the kitchen.
    """
    def stock(ingredient_id: int) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT updated_at FROM inventory WHERE ingredient_id = ?",
            (ingredient_id,),
        ).fetchone()

    losing_stock = stock(drop_id)
    if losing_stock is None:
        return

    keeping_stock = stock(keep_id)
    if keeping_stock is not None:
        if keeping_stock["updated_at"] >= losing_stock["updated_at"]:
            conn.execute("DELETE FROM inventory WHERE ingredient_id = ?", (drop_id,))
            return
        conn.execute("DELETE FROM inventory WHERE ingredient_id = ?", (keep_id,))

    conn.execute(
        "UPDATE inventory SET ingredient_id = ? WHERE ingredient_id = ?",
        (keep_id, drop_id),
    )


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
    placeholders = ", ".join("?" * len(_STAPLE_KEYS))
    return (
        f"({alias}.is_staple = 1 OR {alias}.match_key IN ({placeholders}))",
        list(_STAPLE_KEYS),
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


def _upsert_ingredient(conn: sqlite3.Connection, name: str) -> int:
    """Find or create the ingredient node for a name.

    Matching is on the singularized key, so 'egg' and 'eggs' resolve to the
    same row. The first spelling to arrive keeps the display name — the pantry
    should read the way the recipes that filled it read.
    """
    name = name.strip()
    key = singularize(name)
    row = conn.execute(
        "SELECT id FROM ingredients WHERE match_key = ?", (key,)
    ).fetchone()
    if row:
        return int(row["id"])
    cursor = conn.execute(
        "INSERT INTO ingredients (name, match_key) VALUES (?,?)", (name, key)
    )
    return int(cursor.lastrowid)


def _seed_density(conn: sqlite3.Connection, ingredient_id: int, name: str) -> None:
    """Fill in a known density the first time an ingredient shows up.

    Stored on the row rather than looked up every time so a user-supplied
    correction sticks — the seed table is a starting point, not the truth.
    """
    density = _DENSITIES.get(singularize(name or ""))
    if density is not None:
        conn.execute(
            "UPDATE ingredients SET grams_per_cup = ? WHERE id = ? "
            "AND grams_per_cup IS NULL",
            (density, ingredient_id),
        )


def _scale_ingredient(row: dict, factor: float) -> dict:
    """Project one ingredient row at a new scale.

    Never mutates the stored row — scaling is a view. Rows marked unscalable
    ('salt to taste') pass through untouched, because multiplying a direction
    produces nonsense.
    """
    scaled = dict(row)
    apply = factor != 1.0 and row.get("scalable", 1)

    quantity = row.get("quantity")
    base = row.get("base_quantity")
    if apply:
        scaled["quantity"] = quantity * factor if quantity is not None else None
        scaled["base_quantity"] = base * factor if base is not None else None

    scaled["amount"] = units.render_amount(
        scaled.get("base_quantity"), scaled.get("dimension"), row.get("unit")
    )
    return scaled


def _agree_with_count(name: str, row: dict) -> str:
    """Make the ingredient agree with a bare count: '2 yellow onions'.

    Only for counts with no unit — anything with one already reads correctly
    ('2 cans chickpeas'). The display name is whatever the first recipe wrote,
    which may be either form, so both directions are needed.
    """
    if row.get("dimension") != "count:each" or row.get("base_quantity") is None:
        return name
    words = name.split()
    if not words:
        return name
    last = words[-1]
    singular = singularize(last)
    # Only pluralize a word that is already singular, or 'eggs' becomes 'eggses'.
    words[-1] = singular if row["base_quantity"] == 1 else (
        pluralize(last) if singular == last else last
    )
    return " ".join(words)


def _display_line(row: dict) -> str:
    """Render an ingredient the way a recipe would print it."""
    parts = [row.get("amount"), _agree_with_count(row.get("name", ""), row)]
    line = " ".join(part for part in parts if part) or row.get("raw_text", "")
    if row.get("prep"):
        line = f"{line}, {row['prep']}"
    if row.get("note"):
        line = f"{line} ({row['note']})"
    if row.get("optional") and "optional" not in line.lower():
        line = f"{line} (optional)"
    return line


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
    ingredient_groups: Iterable[str | None] | None = None,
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
                                     servings_count,
                                     prep_minutes, cook_minutes, total_minutes,
                                     source_url, source_type, status, notes, rating,
                                     created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title, description=excluded.description,
                    instructions=excluded.instructions, servings=excluded.servings,
                    servings_count=excluded.servings_count,
                    prep_minutes=excluded.prep_minutes, cook_minutes=excluded.cook_minutes,
                    total_minutes=excluded.total_minutes, source_url=excluded.source_url,
                    source_type=excluded.source_type, status=excluded.status,
                    notes=excluded.notes,
                    rating=COALESCE(excluded.rating, recipes.rating),
                    updated_at=excluded.updated_at
                """,
                (
                    rid, title.strip(), description, json.dumps(list(instructions)),
                    servings, parse_servings(servings),
                    prep_minutes, cook_minutes, total_minutes,
                    source_url, source_type, status, notes, rating, created, _now(),
                ),
            )

            conn.execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?", (rid,))
            groups = list(ingredient_groups or [])
            for position, line in enumerate(ingredients):
                parsed = parse_ingredient(line)
                # An unparseable line still deserves a node; fall back to raw text.
                name = parsed["name"] or parsed["raw_text"]
                ingredient_id = _upsert_ingredient(conn, name)
                _seed_density(conn, ingredient_id, name)
                conn.execute(
                    """INSERT INTO recipe_ingredients
                       (recipe_id, ingredient_id, position, quantity, unit,
                        base_quantity, dimension, prep, note, optional, scalable,
                        ingredient_group, raw_text)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (rid, ingredient_id, position, parsed["quantity"],
                     parsed["unit"], parsed["base_quantity"], parsed["dimension"],
                     parsed["prep"], parsed["note"], int(parsed["optional"]),
                     int(parsed["scalable"]),
                     groups[position] if position < len(groups) else None,
                     parsed["raw_text"]),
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
                ingredient_id = _upsert_ingredient(conn, name)
                if staple:
                    conn.execute(
                        "UPDATE ingredients SET is_staple = 1 WHERE id = ?",
                        (ingredient_id,),
                    )
                _seed_density(conn, ingredient_id, name)
                conn.execute(
                    """INSERT INTO inventory (ingredient_id, quantity, unit,
                                              base_quantity, dimension, note, updated_at)
                       VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(ingredient_id) DO UPDATE SET
                           quantity=excluded.quantity, unit=excluded.unit,
                           base_quantity=excluded.base_quantity,
                           dimension=excluded.dimension,
                           note=excluded.note, updated_at=excluded.updated_at""",
                    (ingredient_id, parsed["quantity"], parsed["unit"],
                     parsed["base_quantity"], parsed["dimension"],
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
            """SELECT i.name, i.is_staple, inv.quantity, inv.unit,
                      inv.base_quantity, inv.dimension, inv.note, inv.updated_at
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
                       (SELECT id FROM ingredients WHERE match_key = ?)""",
                    (singularize(name),),
                )
                if cursor.rowcount:
                    removed.append(name)
        return removed
    finally:
        conn.close()


def _grams_sql(alias: str) -> str:
    """SQL expression putting an amount into grams, or NULL if it can't go there."""
    return f"""CASE
        WHEN {alias}.dimension = 'mass' THEN {alias}.base_quantity
        WHEN {alias}.dimension = 'volume' AND i.grams_per_cup IS NOT NULL
             THEN {alias}.base_quantity / 236.5882 * i.grams_per_cup
    END"""


# An ingredient falls short when it isn't stocked at all, or when both sides can
# be compared and the kitchen has less than the recipe wants. Comparison happens
# on the same scale where possible, otherwise via grams when the density is
# known. When neither works — 2 cans against 1 kg — presence has to be enough,
# because inventing a shortage is worse than missing one.
_SHORT_SQL = f"""(
    inv.ingredient_id IS NULL
    OR (ri.dimension IS NOT NULL AND ri.dimension = inv.dimension
        AND ri.base_quantity IS NOT NULL AND inv.base_quantity IS NOT NULL
        AND inv.base_quantity < ri.base_quantity)
    OR (ri.dimension IS NOT NULL AND inv.dimension IS NOT NULL
        AND ri.dimension <> inv.dimension
        AND ({_grams_sql('inv')}) IS NOT NULL AND ({_grams_sql('ri')}) IS NOT NULL
        AND ({_grams_sql('inv')}) < ({_grams_sql('ri')}))
)"""


def find_recipes_i_can_make(missing_at_most: int = 0, limit: int = 20) -> list[dict]:
    """Recipes rankable by how little you'd have to buy.

    Staples never count as missing — nobody wants 'you're missing: salt'.
    Where both the recipe and the kitchen give comparable amounts, "have some"
    isn't enough: half a cup of flour doesn't satisfy a recipe wanting two.
    """
    staple_clause, staple_params = _staple_sql("i")
    conn = connect()
    try:
        rows = conn.execute(
            f"""SELECT r.id, r.title, r.total_minutes, r.servings, r.rating,
                       SUM(CASE WHEN {_SHORT_SQL} AND NOT {staple_clause}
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
                f"""SELECT i.name, ri.unit, ri.dimension,
                           ri.base_quantity AS needed,
                           inv.base_quantity AS have
                    FROM recipe_ingredients ri
                    JOIN ingredients i ON i.id = ri.ingredient_id
                    LEFT JOIN inventory inv ON inv.ingredient_id = i.id
                    WHERE ri.recipe_id = ? AND {_SHORT_SQL}
                          AND NOT {staple_clause}
                    ORDER BY i.name""",
                (recipe["id"], *staple_params),
            ).fetchall()
            recipe["missing"] = [r["name"] for r in missing]
            # How much to buy, but only where the numbers actually support it.
            recipe["shortages"] = {
                r["name"]: amount
                for r in missing
                if r["have"] is not None and r["needed"] is not None
                and (amount := units.render_amount(
                    r["needed"] - r["have"], r["dimension"], r["unit"]
                ))
            }
            recipe["tags"] = _tags_for(conn, recipe["id"])
            results.append(recipe)
        return results
    finally:
        conn.close()


def shopping_list(recipe_ids: Iterable[str], servings: int | None = None) -> list[dict]:
    """Everything you'd need to buy to cook all of these, merged and de-duped.

    This is what base units are for: two recipes wanting '1 cup flour' and
    '250 g flour' become one line, and what's already in the kitchen is
    subtracted from it. Amounts that can't be compared are still listed —
    just without a number, which is honest rather than invented.
    """
    conn = connect()
    try:
        staples = {
            row["name"].lower()
            for row in conn.execute(
                "SELECT name FROM ingredients WHERE is_staple = 1"
            )
        } | {name.lower() for name in DEFAULT_STAPLES}

        stock = {
            row["name"].lower(): dict(row)
            for row in conn.execute(
                """SELECT i.name, i.grams_per_cup, inv.base_quantity, inv.dimension
                   FROM inventory inv JOIN ingredients i ON i.id = inv.ingredient_id"""
            )
        }
        densities = {
            row["name"].lower(): row["grams_per_cup"]
            for row in conn.execute(
                "SELECT name, grams_per_cup FROM ingredients "
                "WHERE grams_per_cup IS NOT NULL"
            )
        }
    finally:
        conn.close()

    needed: dict[tuple[str, str | None], dict] = {}
    for recipe_id in recipe_ids:
        recipe = get_recipe(recipe_id, servings)
        if recipe is None:
            continue
        for item in recipe["ingredients"]:
            name = item["name"]
            if name.lower() in staples or item.get("optional"):
                continue
            key = (name, item.get("dimension"))
            entry = needed.setdefault(
                key,
                {"name": name, "dimension": item.get("dimension"),
                 "unit": item.get("unit"), "base_quantity": None, "for": []},
            )
            entry["for"].append(recipe["title"])
            if item.get("base_quantity") is not None:
                entry["base_quantity"] = (entry["base_quantity"] or 0) + item["base_quantity"]

    results = []
    for entry in needed.values():
        key = entry["name"].lower()
        have = stock.get(key)
        density = densities.get(key)
        dimension, outstanding = entry["dimension"], entry["base_quantity"]
        comparable = False

        if have is not None and outstanding is not None:
            if have["dimension"] == dimension and have["base_quantity"] is not None:
                comparable, outstanding = True, outstanding - have["base_quantity"]
            else:
                # Different scales — bridge through grams if we know the density,
                # so 500 g of butter answers a recipe wanting 4 tbsp.
                need_g = units.grams_from_base(outstanding, dimension, density)
                have_g = units.grams_from_base(
                    have["base_quantity"], have["dimension"], density
                )
                if need_g is not None and have_g is not None:
                    comparable, dimension = True, "mass"
                    outstanding = need_g - have_g
        elif have is not None:
            continue  # in the kitchen, and no numbers to argue with

        if comparable and outstanding <= 0:
            continue  # already covered

        results.append({
            # Agree with the count here too, or a list built from a node named
            # 'egg' asks you to buy "4 egg".
            "name": _agree_with_count(
                entry["name"],
                {"dimension": dimension, "base_quantity": outstanding},
            ),
            "amount": units.render_amount(outstanding, dimension, entry["unit"]),
            "for": sorted(set(entry["for"])),
            "partially_stocked": bool(comparable),
        })
    return sorted(results, key=lambda r: r["name"])


def save_variant(
    recipe_id: str,
    *,
    ingredients: Iterable[str] | None = None,
    instructions: Iterable[str] | None = None,
    title: str | None = None,
    note: str | None = None,
) -> dict:
    """Save a modified version as its own recipe, linked back to the original.

    A substitution isn't a scale factor and isn't an edit — swapping cream for
    coconut milk makes a different dish, and overwriting the original would
    lose the one you started from. The editing itself belongs to the caller,
    which already has the full recipe; this just stores and links the result.
    """
    original = get_recipe(recipe_id)
    if original is None:
        raise ValueError(f"no recipe with id {recipe_id!r}")

    new_id = save_recipe(
        title=title or f"{original['title']} (variant)",
        ingredients=list(ingredients) if ingredients is not None
        else [i["raw_text"] for i in original["ingredients"]],
        instructions=list(instructions) if instructions is not None
        else original["instructions"],
        description=original["description"],
        servings=original["servings"],
        prep_minutes=original["prep_minutes"],
        cook_minutes=original["cook_minutes"],
        tags=original["tags"],
        source_url=original["source_url"],
        source_type="manual",
        notes=note,
    )
    link_recipes(new_id, recipe_id, "VARIANT_OF")
    journal(new_id, "accepted", note or f"variant of {original['title']}")
    return {"id": new_id, "variant_of": recipe_id}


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
                # Match on the identity key, so searching "egg" finds a recipe
                # written with "eggs".
                """r.id IN (SELECT ri.recipe_id FROM recipe_ingredients ri
                            JOIN ingredients i ON i.id = ri.ingredient_id
                            WHERE i.match_key LIKE ? OR i.name LIKE ?)"""
            )
            match = f"%{ingredient.strip().lower()}%"
            params.extend([f"%{singularize(ingredient)}%", match])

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


def get_recipe(recipe_id: str, servings: int | None = None) -> dict | None:
    """Fetch a recipe, optionally projected to a different number of servings.

    Scaling is a *view*: the stored quantities never change, so scaling is
    idempotent and always reversible. `scaled_from`/`scaled_to` are on the
    payload so a caller can't mistake a projection for the saved recipe.
    """
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
        if row is None:
            return None

        recipe = dict(row)
        recipe["instructions"] = json.loads(recipe["instructions"])
        recipe["tags"] = _tags_for(conn, recipe_id)

        rows = [
            dict(r)
            for r in conn.execute(
                """SELECT ri.raw_text, ri.quantity, ri.unit, ri.base_quantity,
                          ri.dimension, ri.prep, ri.note, ri.optional, ri.scalable,
                          ri.ingredient_group, i.name
                   FROM recipe_ingredients ri
                   JOIN ingredients i ON i.id = ri.ingredient_id
                   WHERE ri.recipe_id = ? ORDER BY ri.position""",
                (recipe_id,),
            ).fetchall()
        ]

        source = recipe.get("servings_count")
        factor = 1.0
        if servings and source:
            factor = servings / source
            recipe["scaled_from"] = source
            recipe["scaled_to"] = servings
            # Times are not linear in batch size, so they are deliberately
            # left alone rather than quietly multiplied.
            recipe["scaling_note"] = (
                "Ingredient amounts are scaled; prep and cook times are not."
            )
        elif servings:
            recipe["scaling_note"] = (
                "Could not scale: this recipe has no numeric serving count."
            )

        recipe["ingredients"] = [_scale_ingredient(r, factor) for r in rows]
        for ingredient in recipe["ingredients"]:
            ingredient["display"] = _display_line(ingredient)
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
