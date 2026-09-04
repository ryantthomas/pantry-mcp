"""MCP server exposing the pantry.

MCP advertises a flat list of tools — there is no nesting in the protocol — so
the guided workflow is expressed in four layers instead:

    instructions=   standing context, injected into the client every session
    @mcp.prompt()   user-invocable entry points into a flow
    skills/         the branching decision tree with confirmation gates
    @mcp.tool()     flat, single-purpose atoms (below)

Tool docstrings are the only documentation the model gets, so they describe
when to reach for each tool, not just what it does.
"""

from __future__ import annotations

import os
import secrets

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel

from . import db, markdown
from .config import pantry_home
from .importer import import_from_url

INSTRUCTIONS = """\
This server is a personal cooking data lake: saved recipes, what's currently in
the kitchen, and a record of what was proposed, chosen and cooked.

Working rules:
- Search before inventing. Call search_recipes or find_recipes_i_can_make
  before proposing anything new — a recipe the user already rated highly beats
  a fresh suggestion.
- Import, don't reconstruct. Given a recipe URL, call import_recipe_from_url
  rather than writing the recipe from memory; it reads the site's own
  structured data, so quantities are exact.
- Web search is yours, not the server's. Use your own search tool to find
  candidate URLs, then hand them to import_recipe_from_url.
- Save as you go, not at the end. Call propose_candidates the moment you offer
  options, before the user replies — that way nothing is lost if the
  conversation stops. promote_candidate records which one they picked.
- Close the loop. Any time the user mentions having cooked something, call
  rate_recipe. Ratings drive search ranking, so this is what makes the pantry
  improve rather than just accumulate.
- Scaling is a view, not an edit. scale_recipe returns a projection and leaves
  the saved recipe alone, so never save its output back. When the user changes
  an actual ingredient, that's a different dish — use save_variant.
"""

mcp = FastMCP("pantry", instructions=INSTRUCTIONS)


class Candidate(BaseModel):
    """One proposed recipe option."""

    title: str
    ingredients: list[str]
    instructions: list[str]
    description: str | None = None
    servings: str | None = None
    prep_minutes: int | None = None
    cook_minutes: int | None = None
    tags: list[str] = []
    source_url: str | None = None


# --- discovery --------------------------------------------------------------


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
def find_recipes_i_can_make(missing_at_most: int = 0, limit: int = 20) -> list[dict]:
    """Find saved recipes the user can cook with what's currently in stock.

    Start here whenever the user asks what to make tonight, or wants to use up
    what they have. Staples (salt, pepper, oil, water) are assumed on hand and
    never count as missing.

    Args:
        missing_at_most: Allow this many missing ingredients. 0 means "cook it
            right now with zero shopping"; 2 or 3 is useful for "what's a short
            trip to the store away?".
        limit: Maximum results.

    Each result includes a `missing` list — the exact shopping delta.
    """
    return db.find_recipes_i_can_make(missing_at_most=missing_at_most, limit=limit)


@mcp.tool()
def get_recipe(recipe_id: str, servings: int | None = None) -> dict:
    """Fetch one saved recipe in full: ingredients, steps, notes, rating, links.

    Each ingredient comes back structured (quantity, unit, name, prep, note)
    plus a ready-to-print `display` line, so you never have to reassemble it.

    Args:
        recipe_id: The id returned by search_recipes or save_recipe.
        servings: Re-scale the amounts for this many people. This is a view of
            the recipe — the saved copy is unchanged — so don't save the result
            back unless the user actually changed an ingredient.
    """
    recipe = db.get_recipe(recipe_id, servings)
    if recipe is None:
        return {"error": f"No recipe with id {recipe_id!r}. Try search_recipes first."}
    return recipe


@mcp.tool()
def scale_recipe(recipe_id: str, servings: int) -> dict:
    """Re-scale a saved recipe for a different number of people.

    Amounts that are directions rather than quantities ("salt to taste") are
    left alone, and cook times aren't scaled, since neither is linear in batch
    size. The result is a projection: the stored recipe never changes, so this
    is safe to call repeatedly and is always reversible.

    Args:
        recipe_id: The recipe to re-scale.
        servings: How many people to cook for.
    """
    recipe = db.get_recipe(recipe_id, servings)
    if recipe is None:
        return {"error": f"No recipe with id {recipe_id!r}."}
    return recipe


@mcp.tool()
def shopping_list(recipe_ids: list[str], servings: int | None = None) -> dict:
    """What to buy to cook all of these, merged and with the kitchen subtracted.

    Amounts are combined across recipes even when they were written in
    different units, and anything already in stock is deducted. Staples are
    left off. Use this for meal planning rather than calling get_recipe
    repeatedly and adding things up by hand.

    Args:
        recipe_ids: The recipes being planned.
        servings: Scale every recipe to this many people first.
    """
    items = db.shopping_list(recipe_ids, servings)
    return {"items": items, "count": len(items)}


@mcp.tool()
def save_variant(
    recipe_id: str,
    ingredients: list[str] | None = None,
    instructions: list[str] | None = None,
    title: str | None = None,
    note: str | None = None,
) -> dict:
    """Save a modified version of a recipe as its own entry, linked to the original.

    Use this when the user changes what goes *into* a dish — swapping cream for
    coconut milk, dropping the chilli. That makes a different recipe, so it gets
    its own row linked VARIANT_OF rather than overwriting the one they started
    from. For "same dish, more people" use scale_recipe instead.

    Args:
        recipe_id: The recipe being varied.
        ingredients: The full new ingredient list. Omit to keep the original's.
        instructions: The full new steps. Omit to keep the original's.
        title: Name for the variant. Defaults to "<original> (variant)".
        note: What changed and why — worth filling in, it's the only record.
    """
    try:
        result = db.save_variant(
            recipe_id, ingredients=ingredients, instructions=instructions,
            title=title, note=note,
        )
    except ValueError as exc:
        return {"error": str(exc)}
    return {**result, **_finalize(result["id"])}


# --- the proposal loop ------------------------------------------------------


@mcp.tool()
def propose_candidates(candidates: list[Candidate], context: str | None = None) -> dict:
    """Record the options you're about to offer the user, before they reply.

    Call this as soon as you have your shortlist — do not wait for the user to
    choose. Candidates are stored but excluded from normal search, so this is
    cheap and safe, and it means an abandoned conversation still leaves a
    record of what was considered.

    Then present the options conversationally and call promote_candidate with
    whichever one they pick.

    Args:
        candidates: The options, usually three.
        context: What the user asked for, e.g. "wants something Thai, 30 min,
            has chicken to use up". Stored as the reason on each proposal.
    """
    if not candidates:
        return {"error": "propose_candidates needs at least one candidate"}
    try:
        return db.propose_candidates(
            [
                # The MCP layer coerces to Candidate; direct Python callers
                # (tests, scripts) may pass plain dicts.
                candidate if isinstance(candidate, dict) else candidate.model_dump()
                for candidate in candidates
            ],
            context,
        )
    except ValueError as exc:
        return {"error": str(exc)}


@mcp.tool()
def promote_candidate(recipe_id: str, reason: str | None = None) -> dict:
    """Record which proposed option the user chose, and save it for real.

    Promotes the pick to a saved recipe and marks the rest of its batch
    rejected. Those rejections are real preference signal — they're the part
    that can't be reconstructed later.

    Args:
        recipe_id: The candidate the user picked.
        reason: Why, in their words, e.g. "wanted something lighter".
    """
    if db.get_recipe(recipe_id) is None:
        return {"error": f"No recipe with id {recipe_id!r}."}
    result = db.promote_candidate(recipe_id, reason)
    result.update(_finalize(recipe_id))
    return result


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
    """Save a recipe directly, when there was no proposal step to promote.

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

    db.journal(recipe_id, "accepted", "saved directly")
    return _finalize(recipe_id)


@mcp.tool()
def import_recipe_from_url(url: str, save: bool = True, tags: list[str] | None = None) -> dict:
    """Import a recipe from a recipe-site URL by reading its schema.org metadata.

    Works on any site that publishes JSON-LD structured data, which is most of
    them. Prefer this over reading the page yourself: it gets exact quantities
    and step text rather than a summary, and it skips the blog preamble.

    Use your own web search to find candidate URLs, then import them here.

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
    db.journal(recipe_id, "accepted", f"imported from {url}")
    return _finalize(recipe_id)


@mcp.tool()
def rate_recipe(recipe_id: str, rating: int, note: str | None = None) -> dict:
    """Record that the user cooked a recipe and how it went.

    This is what makes the pantry get better over time — rated recipes are
    ranked first in search results. Call it whenever the user reports back on
    something they made, even in passing.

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


# --- inventory --------------------------------------------------------------


@mcp.tool()
def stock_pantry(items: list[str], staple: bool = False) -> dict:
    """Record what the user currently has in their kitchen.

    Accepts natural lines — "half a bag of red lentils", "2 cans chickpeas" —
    and canonicalizes them onto the same ingredient nodes recipes use, which is
    what lets find_recipes_i_can_make work.

    Call this whenever the user mentions what they have, shopped for, or ran
    out of. It doesn't need to be a formal inventory session.

    Args:
        items: One line per ingredient.
        staple: Mark these as always-on-hand, so they never show as missing.
    """
    stocked = db.stock_pantry(items, staple=staple)
    return {"stocked": stocked, "count": len(stocked)}


@mcp.tool()
def list_inventory() -> list[dict]:
    """List what's currently in stock. Check this before suggesting a shop."""
    return db.list_inventory()


@mcp.tool()
def use_up(names: list[str]) -> dict:
    """Remove ingredients from inventory once they're used or gone.

    Args:
        names: Ingredient names, e.g. ["chickpeas", "cilantro"].
    """
    removed = db.use_up(names)
    return {"removed": removed, "count": len(removed)}


# --- meta -------------------------------------------------------------------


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
def decision_history(limit: int = 50) -> list[dict]:
    """Review what's been proposed, accepted, rejected and cooked over time.

    Useful for spotting patterns the user hasn't stated: what they keep turning
    down, what they cook on repeat.
    """
    return db.decision_history(limit)


@mcp.tool()
def pantry_stats() -> dict:
    """Summarize the pantry: recipes, ingredients, what's in stock.

    Useful for orienting at the start of a cooking conversation — an empty
    pantry and one with hundreds of recipes call for different conversations.
    """
    stats = db.pantry_stats()
    stats["pantry_home"] = str(pantry_home())
    return stats


# --- workflow entry point ---------------------------------------------------


@mcp.prompt()
def discover_meal(craving: str = "") -> str:
    """Walk through finding something to cook, end to end."""
    opening = f"The user is craving: {craving}." if craving else "Ask what they're craving."
    return f"""\
Help me figure out what to cook, using the pantry server. {opening}

Follow this order:

1. Call pantry_stats and list_inventory to see what's here.
2. Ask at most two questions: how much time, and anything that needs using up
   or avoiding. Don't interrogate — if I've said enough, assume and say so.
3. Look for matches in this order:
   a. find_recipes_i_can_make(missing_at_most=0) — cook now, no shopping
   b. find_recipes_i_can_make(missing_at_most=3) — a short shop away
   c. search_recipes — anything saved that fits
   d. only if none of those fit: web search, then import_recipe_from_url
4. Call propose_candidates with exactly three options, then show them to me as
   one line each. Don't write full recipes yet.
5. When I pick one, call promote_candidate, then write out the full
   ingredients and steps.
6. When I report back on cooking it, call rate_recipe.

Confirm with me at each step rather than running the whole thing at once.
"""


def _finalize(recipe_id: str) -> dict:
    """Regenerate the markdown file and return a compact confirmation."""
    recipe = db.get_recipe(recipe_id)
    assert recipe is not None
    result = {
        "id": recipe_id,
        "title": recipe["title"],
        "tags": recipe["tags"],
        "rating": recipe["rating"],
        "status": recipe["status"],
    }
    # Candidates stay out of the markdown folder until they're actually chosen.
    if recipe["status"] == "saved":
        path = markdown.write(recipe)
        db.set_markdown_path(recipe_id, str(path))
        result["markdown_path"] = str(path)
    return result


def main() -> None:
    """Run over stdio for local clients, or over HTTP when hosted.

    Cloud Run (and most PaaS targets) inject a PORT env var to say which port
    the container must listen on. Its presence is what selects HTTP mode, so
    no separate transport flag is needed: the same image runs stdio locally
    and HTTP once deployed.
    """
    port = os.environ.get("PORT")
    if port is None:
        mcp.run()
        return

    import uvicorn
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.types import ASGIApp

    token = os.environ.get("PANTRY_MCP_TOKEN")
    if not token:
        raise SystemExit(
            "PANTRY_MCP_TOKEN must be set to run pantry-mcp over HTTP — this "
            "server holds your recipes and kitchen inventory, so it refuses "
            "to start unauthenticated once it's reachable over the network."
        )

    class BearerAuthMiddleware(BaseHTTPMiddleware):
        def __init__(self, app: ASGIApp, expected_token: str) -> None:
            super().__init__(app)
            self._expected = expected_token

        async def dispatch(self, request: Request, call_next):
            header = request.headers.get("authorization", "")
            scheme, _, presented = header.partition(" ")
            if scheme.lower() != "bearer" or not secrets.compare_digest(presented, self._expected):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return await call_next(request)

    app = mcp.streamable_http_app()
    app.add_middleware(BearerAuthMiddleware, expected_token=token)
    uvicorn.run(app, host="0.0.0.0", port=int(port))


if __name__ == "__main__":
    main()
