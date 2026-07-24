"""MCP server exposing the pantry.

Tool docstrings are the only documentation the model gets, so they describe
when to reach for each tool, not just what it does.
"""

from __future__ import annotations

import httpx
from mcp.server.fastmcp import FastMCP

from . import db, markdown
from .config import pantry_home
from .importer import import_from_url

mcp = FastMCP("pantry")


@mcp.tool()
def search_recipes(
    query: str | None = None,
    ingredient: str | None = None,
    tag: str | None = None,
    max_total_minutes: int | None = None,
    min_rating: int | None = None,
    limit: int = 20,
) -> list[dict]:
    """Search recipes the user has already saved to their pantry.

    Always call this before proposing new recipes — the user's own saved,
    highly-rated recipes are better suggestions than anything invented from
    scratch. Filters combine with AND.

    Args:
        query: Free text matched against title, description, steps and ingredients.
        ingredient: Restrict to recipes using this ingredient, e.g. "chickpeas".
        tag: Restrict to a cuisine, technique, meal or diet tag, e.g. "thai".
        max_total_minutes: Only recipes that take at most this long, start to finish.
        min_rating: Only recipes the user rated at least this highly (1-5).
        limit: Maximum results (default 20, capped at 100).

    Returns a list of summaries. Use get_recipe for full ingredients and steps.
    """
    return db.search_recipes(
        query=query,
        ingredient=ingredient,
        tag=tag,
        max_total_minutes=max_total_minutes,
        min_rating=min_rating,
        limit=limit,
    )


@mcp.tool()
def get_recipe(recipe_id: str) -> dict:
    """Fetch one saved recipe in full: ingredients, steps, notes, rating, links.

    Args:
        recipe_id: The id returned by search_recipes or save_recipe.
    """
    recipe = db.get_recipe(recipe_id)
    if recipe is None:
        return {"error": f"No recipe with id {recipe_id!r}. Try search_recipes first."}
    return recipe


@mcp.tool()
def save_recipe(
    title: str,
    ingredients: list[str],
    instructions: list[str],
    description: str | None = None,
    servings: str | None = None,
    prep_minutes: int | None = None,
    cook_minutes: int | None = None,
    tags: list[str] | None = None,
    source_url: str | None = None,
    notes: str | None = None,
) -> dict:
    """Save a recipe to the pantry. Use this when the user says they like one.

    Write ingredients as natural single lines ("2 cups all-purpose flour,
    sifted") — quantity, unit and ingredient name are parsed out automatically
    so they become queryable. Write instructions as one step per list item,
    with no leading numbers.

    Tags should be lowercase and specific: cuisines ("thai"), techniques
    ("braise"), meals ("weeknight-dinner"), diets ("vegetarian").

    Args:
        title: The recipe name.
        ingredients: One line per ingredient, in the order used.
        instructions: One step per item, in order.
        description: A sentence or two on what this is and why it's good.
        servings: Free text, e.g. "4" or "makes 12 cookies".
        prep_minutes: Hands-on time.
        cook_minutes: Cooking time.
        tags: Lowercase tags for later filtering.
        source_url: Where it came from, if anywhere.
        notes: Substitutions, warnings, or the user's own commentary.

    Returns the saved recipe id and the path of the generated markdown file.
    """
    try:
        recipe_id = db.save_recipe(
            title=title,
            ingredients=ingredients,
            instructions=instructions,
            description=description,
            servings=servings,
            prep_minutes=prep_minutes,
            cook_minutes=cook_minutes,
            tags=tags or [],
            source_url=source_url,
            source_type="imported" if source_url else "generated",
            notes=notes,
        )
    except ValueError as exc:
        return {"error": str(exc)}

    return _finalize(recipe_id)


@mcp.tool()
def import_recipe_from_url(url: str, save: bool = True, tags: list[str] | None = None) -> dict:
    """Import a recipe from a recipe-site URL by reading its schema.org metadata.

    Works on any site that publishes JSON-LD structured data, which is most of
    them. Prefer this over reading the page yourself: it gets exact quantities
    and step text rather than a summary, and it skips the blog preamble.

    Args:
        url: The recipe page URL.
        save: Save it to the pantry immediately (default). Set false to preview.
        tags: Extra tags to add on top of the site's own cuisine/category tags.
    """
    try:
        recipe = import_from_url(url)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403, 429):
            return {
                "error": (
                    f"{url} refused an automated request ({exc.response.status_code}). "
                    "Some publishers block this at the CDN. Ask the user to paste the "
                    "ingredients and steps, then use save_recipe with this source_url."
                )
            }
        return {"error": f"Could not fetch {url}: {exc}"}
    except httpx.HTTPError as exc:
        return {"error": f"Could not fetch {url}: {exc}"}
    except ValueError as exc:
        return {"error": str(exc)}

    if tags:
        recipe["tags"] = list(dict.fromkeys([*recipe["tags"], *tags]))

    if not save:
        return {"saved": False, "recipe": recipe}

    recipe_id = db.save_recipe(**recipe)
    return _finalize(recipe_id)


@mcp.tool()
def rate_recipe(recipe_id: str, rating: int, note: str | None = None) -> dict:
    """Record that the user cooked a recipe and how it went.

    This is what makes the pantry get better over time — rated recipes are
    ranked first in search results. Call it whenever the user reports back on
    something they made.

    Args:
        recipe_id: The recipe they cooked.
        rating: 1-5, where 5 means "make this again".
        note: What they'd change next time. Appended to the recipe's notes.
    """
    try:
        updated = db.rate_recipe(recipe_id, rating, note)
    except ValueError as exc:
        return {"error": str(exc)}
    if not updated:
        return {"error": f"No recipe with id {recipe_id!r}."}
    return _finalize(recipe_id)


@mcp.tool()
def link_recipes(from_recipe_id: str, to_recipe_id: str, relation: str) -> dict:
    """Record a relationship between two saved recipes.

    Args:
        from_recipe_id: The source recipe.
        to_recipe_id: The target recipe.
        relation: One of VARIANT_OF, INSPIRED_BY, PAIRS_WITH.
    """
    allowed = {"VARIANT_OF", "INSPIRED_BY", "PAIRS_WITH"}
    normalized = relation.upper().replace(" ", "_")
    if normalized not in allowed:
        return {"error": f"relation must be one of {sorted(allowed)}"}
    if db.get_recipe(from_recipe_id) is None or db.get_recipe(to_recipe_id) is None:
        return {"error": "Both recipes must already be saved."}
    db.link_recipes(from_recipe_id, to_recipe_id, normalized)
    return {"from": from_recipe_id, "to": to_recipe_id, "relation": normalized}


@mcp.tool()
def pantry_stats() -> dict:
    """Summarize the pantry: how many recipes, ingredients and tags it holds.

    Useful for orienting at the start of a cooking conversation, or for
    answering "what do I cook the most?".
    """
    stats = db.pantry_stats()
    stats["pantry_home"] = str(pantry_home())
    return stats


def _finalize(recipe_id: str) -> dict:
    """Regenerate the markdown file and return a compact confirmation."""
    recipe = db.get_recipe(recipe_id)
    assert recipe is not None
    path = markdown.write(recipe)
    db.set_markdown_path(recipe_id, str(path))
    return {
        "id": recipe_id,
        "title": recipe["title"],
        "tags": recipe["tags"],
        "rating": recipe["rating"],
        "markdown_path": str(path),
    }


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
