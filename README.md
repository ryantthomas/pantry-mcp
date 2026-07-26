# pantry-mcp

An MCP server that finds recipes, tracks what's in your kitchen, and saves the
ones you like into a local cooking data lake that gets more useful the more you
cook.

Recipes live in **normalized SQLite** (so you can query them) and as **markdown
files** (so you can read, grep, diff and `git commit` them). No cloud, no
account, no API key.

```
"What should I make with the chickpeas I need to use up?"
   -> checks what's actually in your kitchen
   -> ranks saved recipes by how little you'd have to buy
   -> web-searches only if nothing saved fits
   -> imports the one you pick, exactly, from the source site
   -> saves it — including the two you turned down
```

## Quickstart

```bash
git clone https://github.com/ryantthomas/pantry-mcp
cd pantry-mcp
pip install -e .
```

**Claude Code:**

```bash
claude mcp add -s user pantry /path/to/pantry-mcp/.venv/bin/pantry-mcp
```

**Claude Desktop** — add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "pantry": {
      "command": "/path/to/pantry-mcp/.venv/bin/pantry-mcp"
    }
  }
}
```

On Windows the console script is at `.venv\Scripts\pantry-mcp.exe`. Use the
one inside your virtualenv — it needs the venv's Python to find the package.

Then copy `skills/meal-discovery/` into `~/.claude/skills/` for the guided
workflow. Clients without skill support can use the `discover_meal` prompt the
server exposes instead.

Your pantry lands in `~/.pantry` (override with `PANTRY_HOME`):

```
~/.pantry/
  pantry.db                          normalized recipe store
  recipes/
    weeknight-chana-masala-a3f2b1.md readable copy of every saved recipe
```

## Tools

**Discovery**

| Tool | What it's for |
|---|---|
| `find_recipes_i_can_make` | Recipes ranked by how little you'd have to buy |
| `search_recipes` | Search saved recipes by text, ingredient, tag, time or rating |
| `get_recipe` | Full ingredients, steps, notes and links for one recipe |

**The proposal loop**

| Tool | What it's for |
|---|---|
| `propose_candidates` | Persist options *before* the user chooses |
| `promote_candidate` | Record the pick; journal the rest as rejected |
| `save_recipe` | Save directly, when there was no proposal step |
| `import_recipe_from_url` | Pull an exact recipe from any site publishing schema.org JSON-LD |
| `rate_recipe` | Record that you cooked it and how it went |

**Inventory**

| Tool | What it's for |
|---|---|
| `stock_pantry` | Record what's in the kitchen, in natural language |
| `list_inventory` | What's in stock right now |
| `use_up` | Remove things once they're gone |

**Meta**

| Tool | What it's for |
|---|---|
| `link_recipes` | Relate recipes: `VARIANT_OF`, `INSPIRED_BY`, `PAIRS_WITH` |
| `decision_history` | What's been proposed, accepted, rejected and cooked |
| `pantry_stats` | Counts, and your most-used ingredients |

### Importing works on most of the internet

Recipe sites embed `{"@type": "Recipe"}` JSON-LD for Google's rich results.
`import_recipe_from_url` reads that structured data directly, which means exact
quantities and step text — no scraping heuristics, no site-specific rules, and
none of the blog preamble. A few large publishers block automated fetches at
the CDN; the tool says so and tells the agent to ask you to paste instead.

## How the workflow is structured

MCP advertises a **flat list of tools** — there's no nesting in the protocol.
So the guided, tree-like flow is expressed in four layers:

| Layer | Mechanism | Role |
|---|---|---|
| Always-on context | `FastMCP(instructions=…)` | Standing rules, injected every session |
| Entry point | `@mcp.prompt()` | `discover_meal` — the front door to the flow |
| The tree | `skills/meal-discovery/` | Branching and confirmation gates |
| Leaves | `@mcp.tool()` | Flat, single-purpose atoms |

### Saving is a side effect, not a final step

An MCP server can't force a model to call a tool, so the workflow doesn't
depend on one. `propose_candidates` writes all three options the moment they're
generated — before the user replies — so an abandoned conversation still leaves
a record. Choosing one is a *promotion*, not a new decision.

The two you turn down get journaled as rejections, which is real preference
signal ("turned down two Thai options this month") and impossible to
reconstruct after the fact.

## The schema is a graph

Ingredients, tags, inventory and recipe-to-recipe relations are their own
tables rather than JSON blobs on the recipe row. `garlic` is one node
referenced by every recipe that uses it *and* by your kitchen inventory — which
is exactly why "what can I cook right now?" is a join instead of a guess:

```
(Recipe)-[:HAS_INGREDIENT {quantity, unit}]->(Ingredient)
(Recipe)-[:TAGGED {kind}]->(Tag)
(Recipe)-[:VARIANT_OF|INSPIRED_BY|PAIRS_WITH]->(Recipe)
(Ingredient)<-[:IN_STOCK]-(Inventory)
```

Ingredient lines are parsed onto canonical nodes, so `2 cans (14 oz) chickpeas,
drained` and `half a bag of chickpeas` both land on `chickpeas`. That shape is
deliberate: projecting the pantry into a graph database or a warehouse later is
an export, not a migration.

## Development

```bash
pip install -e ".[dev]"
pytest
```

Tests are offline — the importer is tested against fixture HTML, and each test
gets a throwaway `PANTRY_HOME`, so running them never touches your real pantry.

## Roadmap

- [x] Kitchen inventory + "what can I make right now?"
- [x] Decision journal (proposed / accepted / rejected / cooked)
- [ ] `plan_meals` — build a week from saved recipes, respecting time budgets
- [ ] `shopping_list` — merge the `missing` deltas across a week, combining units
- [ ] Quantity-aware inventory ("do I have *enough* flour?")
- [ ] Substitution graph — `(Ingredient)-[:SUBSTITUTES_FOR]->(Ingredient)`
- [ ] Scaling — rewrite quantities for a different serving count
- [ ] Neo4j / DuckDB export for the whole pantry

## Contributing

Issues and PRs welcome. The importer is the easiest high-value place to start:
if you hit a site it can't read, open an issue with the URL. The ingredient
parser in `src/pantry_mcp/parsing.py` is the other one — it's a pile of
heuristics and it will get things wrong.

## License

MIT
