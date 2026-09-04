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

## Hosting on Cloud Run

Running `pantry-mcp` as a local stdio process ties your pantry to whichever
machine last ran it. To reach the same pantry from anywhere, host it instead:
push to GitHub, GitHub Actions builds and deploys it to Cloud Run, and any MCP
client connects to one URL.

The server picks its transport automatically: stdio when no `PORT` env var is
set (local use), streamable HTTP when one is (Cloud Run and most PaaS targets
set it). HTTP mode refuses to start without `PANTRY_MCP_TOKEN` — this holds
your recipes and kitchen inventory, so it never runs unauthenticated once it's
reachable over the network. Every request needs `Authorization: Bearer
<token>`; Cloud Run's own IAM layer stays open (`--allow-unauthenticated`)
since the app itself is the gate.

Cloud Run's filesystem is ephemeral, so `PANTRY_HOME` is mounted onto a Cloud
Storage bucket instead of local disk. GCS is not a true POSIX filesystem —
concurrent writers to the same SQLite file aren't safe — so the service is
capped at one instance (`--max-instances 1`). Fine for one person's pantry;
don't raise it without moving off SQLite first.

**One-time GCP setup** (needs a GCP project with billing enabled):

```bash
PROJECT_ID=your-project-id
REGION=us-central1
REPO=ryantthomas/pantry-mcp        # this GitHub repo

gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com secretmanager.googleapis.com \
  storage.googleapis.com --project "$PROJECT_ID"

# Bucket the pantry data lives on.
gcloud storage buckets create "gs://${PROJECT_ID}-pantry" \
  --project "$PROJECT_ID" --location "$REGION"

# The auth secret every request must present.
python3 -c "import secrets; print(secrets.token_urlsafe(32))" | \
  gcloud secrets create pantry-mcp-token --data-file=- --project "$PROJECT_ID"

# Service account GitHub Actions deploys as, and the roles it needs.
gcloud iam service-accounts create pantry-mcp-deployer --project "$PROJECT_ID"
SA="pantry-mcp-deployer@${PROJECT_ID}.iam.gserviceaccount.com"
for role in roles/run.admin roles/cloudbuild.builds.editor \
            roles/iam.serviceAccountUser roles/artifactregistry.writer \
            roles/secretmanager.secretAccessor; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member "serviceAccount:${SA}" --role "$role"
done

# Workload Identity Federation, so GitHub Actions authenticates without a
# long-lived JSON key.
gcloud iam workload-identity-pools create github --project "$PROJECT_ID" \
  --location global
gcloud iam workload-identity-pools providers create-oidc github \
  --project "$PROJECT_ID" --location global \
  --workload-identity-pool github \
  --issuer-uri "https://token.actions.githubusercontent.com" \
  --attribute-mapping "google.subject=assertion.sub,attribute.repository=assertion.repository" \
  --attribute-condition "attribute.repository == '${REPO}'"
gcloud iam service-accounts add-iam-policy-binding "$SA" --project "$PROJECT_ID" \
  --role roles/iam.workloadIdentityUser \
  --member "principalSet://iam.googleapis.com/projects/$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')/locations/global/workloadIdentityPools/github/attribute.repository/${REPO}"
```

Then, in the repo's **Settings → Secrets and variables → Actions → Variables**,
set:

| Variable | Value |
|---|---|
| `GCP_PROJECT_ID` | `$PROJECT_ID` |
| `GCP_REGION` | `$REGION` |
| `GCP_WIF_PROVIDER` | `projects/<project-number>/locations/global/workloadIdentityPools/github/providers/github` |
| `GCP_SERVICE_ACCOUNT` | `pantry-mcp-deployer@<project-id>.iam.gserviceaccount.com` |
| `PANTRY_BUCKET` | `<project-id>-pantry` |

Push to `main` and `.github/workflows/deploy.yml` builds and deploys the
service. `gcloud run services describe pantry-mcp --region "$REGION" --format
'value(status.url)'` gets you the URL afterwards.

**Connecting:**

```bash
claude mcp add --transport http pantry https://<your-service-url>/mcp \
  --header "Authorization: Bearer <the token from pantry-mcp-token>"
```

Claude Desktop's `claude_desktop_config.json` equivalent:

```json
{
  "mcpServers": {
    "pantry": {
      "transport": "http",
      "url": "https://<your-service-url>/mcp",
      "headers": { "Authorization": "Bearer <the token from pantry-mcp-token>" }
    }
  }
}
```

Rotate the token any time with `gcloud secrets versions add pantry-mcp-token
--data-file=-` followed by a new revision deploy — old tokens stop working
immediately since the app reads the secret at container startup.

## Tools

**Discovery**

| Tool | What it's for |
|---|---|
| `find_recipes_i_can_make` | Recipes ranked by how little you'd have to buy |
| `search_recipes` | Search saved recipes by text, ingredient, tag, time or rating |
| `get_recipe` | Full ingredients, steps, notes and links for one recipe |

**Cooking for a different number of people**

| Tool | What it's for |
|---|---|
| `scale_recipe` | Re-render a recipe for N people |
| `shopping_list` | Merge what several recipes need, minus what's in the kitchen |
| `save_variant` | Save a substitution as its own recipe, linked to the original |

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

### The ingredient model

Every ingredient line is parsed into fixed fields and stored alongside the
original text, which is never discarded:

| Field | Example | Why it exists |
|---|---|---|
| `name` | `all-purpose flour` | The shared graph node — one flour, many recipes |
| `match_key` | `egg` (for `eggs`) | Identity, so singular and plural are one node |
| `quantity` / `unit` | `2` / `cup` | As the recipe wrote it |
| `base_quantity` / `dimension` | `473.18` / `volume` | ml for volume, g for mass — the comparable scale |
| `prep` | `sifted` | How it's prepared, not what it is |
| `note` | `plus more for dusting` | Asides that shouldn't reach the node |
| `optional` | `false` | Keeps optional items off the shopping list |
| `scalable` | `true` | `false` for "to taste", so doubling can't produce "2 salt to taste" |
| `raw_text` | `2 cups all-purpose flour, sifted` | The source of truth |

`base_quantity` is what makes the arithmetic possible: `2 tbsp` and `⅛ cup`
become the same number, so amounts can be scaled, compared against the kitchen,
and merged across recipes.

Identity and display are separate on purpose. `match_key` holds the
singularized name and is what lookups join on, so stocking `eggs` satisfies a
recipe asking for `1 egg`. `name` keeps whatever the first recipe called it, so
the pantry still reads like the recipes that filled it — you see `chickpeas`,
not `chickpea`.

Crossing between volume and mass is *ingredient-specific* — a cup of flour is
120 g, a cup of honey is 340 g — so it only happens when the density is known.
About forty common ingredients ship seeded; anything else stays uncompared
rather than guessed.

### Scaling is a projection, not an edit

`scale_recipe` never writes. Stored quantities stay at whatever the source
said, so scaling is idempotent, reversible, and can't corrupt an import.
Amounts are re-rendered into kitchen fractions on the way out — `1½ cups`, not
`1.4999999 cups` — and stay in the unit the recipe was written in unless the
number stops being measurable.

Changing an *ingredient* is a different operation: `save_variant` writes a new
recipe linked `VARIANT_OF` rather than overwriting the one you started from.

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
- [x] `shopping_list` — merge requirements across recipes, combining units
- [x] Quantity-aware inventory ("do I have *enough* flour?")
- [x] Scaling — re-render quantities for a different serving count
- [x] Singular/plural collapsing — `egg` and `eggs` are one node
- [ ] Guided cook mode — `cook_step`, with ingredients attached to each step
- [ ] `plan_meals` — build a week from saved recipes, respecting time budgets
- [ ] Substitution graph — `(Ingredient)-[:SUBSTITUTES_FOR]->(Ingredient)`
- [ ] Neo4j / DuckDB export for the whole pantry

## Contributing

Issues and PRs welcome. The importer is the easiest high-value place to start:
if you hit a site it can't read, open an issue with the URL. The ingredient
parser in `src/pantry_mcp/parsing.py` is the other one — it's a pile of
heuristics and it will get things wrong.

## License

MIT
