"""Import a recipe from any URL that publishes schema.org JSON-LD.

Almost every recipe site on the internet embeds a machine-readable
`{"@type": "Recipe", ...}` block for Google's rich results. That means we can
skip HTML scraping heuristics entirely and read the structured data the site
already publishes — which is why this works on thousands of sites without a
single site-specific rule.
"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from typing import Any

import httpx

from .parsing import normalize_whitespace, parse_iso_duration_minutes, strip_html

USER_AGENT = "pantry-mcp/0.1 (+https://github.com/ryantthomas/pantry-mcp)"


class _LdJsonCollector(HTMLParser):
    """Pull the contents of every <script type="application/ld+json"> block."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.blocks: list[str] = []
        self._capturing = False
        self._buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        attributes = {k.lower(): (v or "") for k, v in attrs}
        if "ld+json" in attributes.get("type", "").lower():
            self._capturing = True
            self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._capturing:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._capturing:
            self.blocks.append("".join(self._buffer))
            self._capturing = False
            self._buffer = []


def _walk(node: Any):
    """Yield every dict in a JSON-LD document, wherever it's nested."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _is_recipe(node: dict) -> bool:
    node_type = node.get("@type")
    if isinstance(node_type, str):
        return node_type.lower() == "recipe"
    if isinstance(node_type, list):
        return any(str(t).lower() == "recipe" for t in node_type)
    return False


def find_recipe_node(html_text: str) -> dict | None:
    collector = _LdJsonCollector()
    collector.feed(html_text)
    for block in collector.blocks:
        try:
            document = json.loads(block)
        except json.JSONDecodeError:
            continue
        for node in _walk(document):
            if _is_recipe(node):
                return node
    return None


def _as_text_list(value: Any) -> list[str]:
    """recipeInstructions is a mess in the wild: strings, HowToStep, HowToSection."""
    out: list[str] = []
    if value is None:
        return out
    if isinstance(value, str):
        # Some sites cram every step into one HTML blob; turn block-level
        # boundaries into newlines before the tags are stripped away.
        blocked = re.sub(r"(?i)</(?:p|li|div|br)\s*>|<br\s*/?>", "\n", value)
        for chunk in strip_html(blocked).split("\n"):
            cleaned = normalize_whitespace(chunk)
            if cleaned:
                out.append(cleaned)
        return out
    if isinstance(value, list):
        for item in value:
            out.extend(_as_text_list(item))
        return out
    if isinstance(value, dict):
        if "itemListElement" in value:  # HowToSection
            return _as_text_list(value["itemListElement"])
        text = value.get("text") or value.get("name")
        if text:
            out.extend(_as_text_list(text))
    return out


def _as_tag_list(*values: Any) -> list[str]:
    tags: list[str] = []
    for value in values:
        if isinstance(value, str):
            tags.extend(part.strip() for part in value.split(","))
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    tags.append(item.strip())
    seen: set[str] = set()
    result = []
    for tag in tags:
        tag = normalize_whitespace(tag).lower()
        if tag and tag not in seen:
            seen.add(tag)
            result.append(tag)
    return result


def _yield_text(value: Any) -> str | None:
    if isinstance(value, str):
        return normalize_whitespace(value) or None
    if isinstance(value, list) and value:
        return _yield_text(value[0])
    if isinstance(value, (int, float)):
        return str(value)
    return None


def normalize_recipe_node(node: dict, source_url: str) -> dict:
    prep = parse_iso_duration_minutes(_yield_text(node.get("prepTime")))
    cook = parse_iso_duration_minutes(_yield_text(node.get("cookTime")))
    total = parse_iso_duration_minutes(_yield_text(node.get("totalTime")))
    if total is None and (prep or cook):
        total = (prep or 0) + (cook or 0)

    description = node.get("description")
    return {
        "title": normalize_whitespace(strip_html(_yield_text(node.get("name")) or "Untitled recipe")),
        "description": normalize_whitespace(strip_html(description)) if isinstance(description, str) else None,
        "ingredients": [
            normalize_whitespace(strip_html(line))
            for line in (node.get("recipeIngredient") or node.get("ingredients") or [])
            if isinstance(line, str) and line.strip()
        ],
        "instructions": _as_text_list(node.get("recipeInstructions")),
        "servings": _yield_text(node.get("recipeYield")),
        "prep_minutes": prep,
        "cook_minutes": cook,
        "total_minutes": total,
        "tags": _as_tag_list(
            node.get("recipeCuisine"), node.get("recipeCategory"), node.get("keywords")
        ),
        "source_url": source_url,
        "source_type": "imported",
    }


def import_from_url(url: str, timeout: float = 20.0) -> dict:
    """Fetch a URL and return a normalized recipe dict. Raises ValueError if absent."""
    response = httpx.get(
        url,
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"},
    )
    response.raise_for_status()

    node = find_recipe_node(response.text)
    if node is None:
        raise ValueError(
            f"No schema.org Recipe JSON-LD found at {url}. "
            "The page may not be a recipe, or the site may render it client-side."
        )

    recipe = normalize_recipe_node(node, str(response.url))
    if not recipe["instructions"]:
        raise ValueError(f"Found a Recipe block at {url} but it contained no instructions.")
    return recipe
