"""Write each recipe out as a markdown file next to the database.

SQLite is what you query; markdown is what you read, diff, grep, sync to your
phone, and commit to git. Both are generated from the same rows, so the
markdown is a projection — safe to delete and regenerate.
"""

from __future__ import annotations

from pathlib import Path

from .config import recipes_dir
from .parsing import slugify


def _yaml_scalar(value: object) -> str:
    if value is None:
        return '""'
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).replace('"', '\\"')
    return f'"{text}"'


def render(recipe: dict) -> str:
    lines: list[str] = ["---"]
    for key in ("id", "title", "servings", "prep_minutes", "cook_minutes",
                "total_minutes", "rating", "times_cooked", "source_url",
                "source_type", "created_at", "updated_at"):
        if recipe.get(key) not in (None, ""):
            lines.append(f"{key}: {_yaml_scalar(recipe[key])}")
    if recipe.get("tags"):
        rendered = ", ".join(_yaml_scalar(tag) for tag in recipe["tags"])
        lines.append(f"tags: [{rendered}]")
    lines.append("---")
    lines.append("")
    lines.append(f"# {recipe['title']}")

    if recipe.get("description"):
        lines += ["", recipe["description"]]

    meta = []
    if recipe.get("servings"):
        meta.append(f"**Serves** {recipe['servings']}")
    if recipe.get("prep_minutes"):
        meta.append(f"**Prep** {recipe['prep_minutes']} min")
    if recipe.get("cook_minutes"):
        meta.append(f"**Cook** {recipe['cook_minutes']} min")
    if recipe.get("total_minutes"):
        meta.append(f"**Total** {recipe['total_minutes']} min")
    if meta:
        lines += ["", " · ".join(meta)]

    lines += ["", "## Ingredients"]
    # Components ("For the sauce") get their own subheadings; a recipe with no
    # groups just gets one flat list.
    current_group = ...
    for ingredient in recipe.get("ingredients", []):
        group = ingredient.get("ingredient_group")
        if group != current_group:
            current_group = group
            lines += ["", f"### {group}", ""] if group else [""]
        # Prefer what the source actually wrote. `display` is reassembled from
        # the parsed parts and is the right thing for scaled output in a
        # conversation, but a file on disk should stay faithful to the recipe.
        lines.append(f"- {ingredient.get('raw_text') or ingredient['display']}")

    lines += ["", "## Instructions", ""]
    for number, step in enumerate(recipe.get("instructions", []), start=1):
        lines.append(f"{number}. {step}")

    if recipe.get("notes"):
        lines += ["", "## Notes", "", recipe["notes"]]

    if recipe.get("source_url"):
        lines += ["", "---", "", f"Source: <{recipe['source_url']}>"]

    return "\n".join(lines) + "\n"


def write(recipe: dict) -> Path:
    path = recipes_dir() / f"{slugify(recipe['title'])}-{recipe['id'][-6:]}.md"
    path.write_text(render(recipe), encoding="utf-8")
    return path
