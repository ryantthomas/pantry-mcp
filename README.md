# pantry-mcp

An MCP server that finds recipes, saves the ones you like, and keeps them in a
local cooking data lake that gets more useful the more you cook.

Recipes live in **normalized SQLite** (so you can query them) and as **markdown
files** (so you can read, grep, diff and `git commit` them). No cloud, no
account, no API key.

```
"What should I make with the chickpeas I need to use up?"
   -> searches recipes you've already saved and loved
   -> proposes three options
   -> imports the one you pick, exactly, from the source site
   -> saves it, tagged, to ~/.pantry
```

## Quickstart

```bash
git clone https://github.com/YOUR_USERNAME/pantry-mcp
cd pantry-mcp
pip install -e .
```

Register it with Claude Code:

```bash
claude mcp add pantry -- python -m pantry_mcp.server
```

Or add it to any MCP client's config:

```json
{
  "mcpServers": {
    "pantry": {
      "command": "python",
      "args": ["-m", "pantry_mcp.server"]
    }
  }
}
```

Then copy `skills/recipe-finder/` into `~/.claude/skills/` to get the
conversational workflow that drives the tools.

Your pantry lands in `~/.pantry` (override with `PANTRY_HOME`):

```
~/.pantry/
  pantry.db                          normalized recipe store
  recipes/
    weeknight-chana-masala-a3f2b1.md readable copy of every recipe
```

## Tools

| Tool | What it's for |
|---|---|
| `search_recipes` | Search your saved recipes by text, ingredient, tag, time or rating |
| `get_recipe` | Full ingredients, steps, notes and links for one recipe |
| `save_recipe` | Save a recipe; quantities and units are parsed out automatically |
| `import_recipe_from_url` | Pull an exact recipe from any site publishing schema.org JSON-LD |
| `rate_recipe` | Record that you cooked it and how it went; drives search ranking |
| `link_recipes` | Relate recipes: `VARIANT_OF`, `INSPIRED_BY`, `PAIRS_WITH` |
| `pantry_stats` | Recipe/ingredient/tag counts and your most-used ingredients |

### Importing works on most of the internet

Recipe sites embed `{"@type": "Recipe"}` JSON-LD for Google's rich results.
`import_recipe_from_url` reads that structured data directly, which means exact
quantities and step text — no scraping heuristics, no site-specific rules, and
none of the blog preamble.

## The schema is a graph

Ingredients, tags and recipe-to-recipe relations are their own tables rather
than JSON blobs on the recipe row. `garlic` is one node referenced by every
recipe that uses it, so questions like "what do I cook most often?" or "what
else uses gochujang?" are joins, not full-text guesses:

```
(Recipe)-[:HAS_INGREDIENT {quantity, unit}]->(Ingredient)
(Recipe)-[:TAGGED {kind}]->(Tag)
(Recipe)-[:VARIANT_OF|INSPIRED_BY|PAIRS_WITH]->(Recipe)
```

That shape is deliberate: projecting the pantry into a real graph database or a
warehouse later is an export, not a migration.

## Development

```bash
pip install -e ".[dev]"
pytest
```

Tests are offline — the importer is tested against fixture HTML, and each test
gets a throwaway `PANTRY_HOME`, so running them never touches your real pantry.

## Roadmap

- [ ] `plan_meals` — build a week from saved recipes, respecting time budgets
- [ ] `shopping_list` — merge ingredients across recipes, combining like units
- [ ] Substitution graph — `(Ingredient)-[:SUBSTITUTES_FOR]->(Ingredient)`
- [ ] Scaling — rewrite quantities for a different serving count
- [ ] Neo4j / DuckDB export for the whole pantry
- [ ] Optional nutrition enrichment from the JSON-LD sites already publish

## Contributing

Issues and PRs welcome. The importer is the easiest high-value place to start:
if you hit a site it can't read, open an issue with the URL.

## License

MIT
