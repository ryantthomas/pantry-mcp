---
name: meal-discovery
description: Figure out what to cook and save it to the pantry. Use when the user asks what to make, wants recipe ideas, wants to use up an ingredient, mentions what's in their kitchen, shares a recipe URL, or reports back on something they cooked.
---

# Meal discovery

The workflow from "what should I make tonight?" to a saved, structured recipe.
Backed by the `pantry` MCP server.

```
   what are you craving? ──> time / who's eating / what needs using up
              │
              ▼
   ┌── find_recipes_i_can_make(0)   cook now, zero shopping
   ├── find_recipes_i_can_make(3)   a short shop away
   ├── search_recipes               anything saved that fits
   └── web search -> import         only if nothing saved works
              │
              ▼
   propose exactly 3  ──[SAVE: propose_candidates]──> user picks
              │
              ▼
   full ingredients + steps  ──[SAVE: promote_candidate]
              │
              ├── cooking for N?  ──> scale_recipe (a view, never saved back)
              ├── changed an ingredient? ──> save_variant (a new recipe)
              └── planning a week? ──> shopping_list
              │
              ▼
   they cook it  ─────────────[SAVE: rate_recipe]
```

## Save at the checkpoints, not at the end

The three `[SAVE]` markers above are not optional and they are not "when
convenient." Each one happens **before** the next conversational step:

- `propose_candidates` fires *before* you show the options, not after the user
  picks. If the conversation dies mid-flow, the options survive.
- `promote_candidate` fires *when they pick*, before you write out the steps.
- `rate_recipe` fires the moment they mention having cooked something — even
  in passing, even weeks later, even if that's all they said.

Also call `stock_pantry` whenever the user mentions what they have, bought, or
ran out of. It doesn't need to be a formal inventory session — "I've got some
chickpeas to use up" is a stock event.

## Start with what's actually in the kitchen

Call `list_inventory` and `find_recipes_i_can_make` before anything else.
"You can make this right now with what you have" is the single most useful
thing this pantry can say, and it's only possible because inventory and recipes
share the same ingredient nodes.

If inventory is empty, say so and offer to start tracking it — don't silently
fall through to generic suggestions.

## Establish constraints without interrogating

Ask at most two questions, and only about things that change the answer:

- **Time** — weeknight-fast or a project?
- **Constraint** — what needs using up, what's off-limits, who's eating?

If the user already said enough, assume and state the assumption. "Something
with the leftover chickpeas" is enough to work with.

## Search in order, and stop when you find something

1. `find_recipes_i_can_make(missing_at_most=0)` — cookable tonight
2. `find_recipes_i_can_make(missing_at_most=3)` — worth a quick shop; show the
   `missing` list so they can decide
3. `search_recipes` — saved recipes that fit, rated ones first
4. **Only if none of those fit**: use your own web search to find candidates,
   then `import_recipe_from_url`

Step 4 matters: import rather than writing the recipe from memory. The importer
reads the site's own structured data, so quantities are exact instead of
approximated. If a site returns 403, ask the user to paste it and use
`save_recipe` with the `source_url`.

## Propose exactly three

Three is enough for a real choice and few enough to read. One line each: what
it is, roughly how long, why it fits. **Don't write full recipes yet** — two of
the three are about to be discarded.

Call `propose_candidates` with all three *before* presenting them, passing what
the user asked for as `context`.

## Write out the one they pick

Call `promote_candidate` first — that saves it and records the other two as
rejected. Then give full ingredients with real quantities, steps in order, and
any substitution worth knowing.

Tags are what make the pantry searchable a year from now:

- **Cuisine**: `thai`, `sichuan`, `levantine`
- **Technique**: `braise`, `sheet-pan`, `no-cook`
- **Occasion**: `weeknight`, `make-ahead`, `feeds-a-crowd`
- **Diet**: `vegetarian`, `gluten-free`

Prefer specific over broad: `sheet-pan` earns its place, `food` does not.

Put substitutions, warnings and "this needs more salt than you think" into
`notes` — those are the parts that don't survive in your head.

If it's a spin on something already saved, call `link_recipes` with
`VARIANT_OF`. Those edges are what turn a pile of recipes into a graph.

## Cooking for a different number of people

If the headcount doesn't match the recipe, call `scale_recipe` rather than
doing the arithmetic yourself — it keeps the fractions readable and knows that
"salt to taste" and the cook time don't multiply.

Scaled output is a **view**. Never save it back; the stored recipe stays at its
original serving count on purpose, so scaling can be redone or undone freely.

When the user changes what actually goes *into* a dish — swapping cream for
coconut milk, dropping the chilli — that's a different recipe. Call
`save_variant`, which links it `VARIANT_OF` the original instead of overwriting
the one they started from. Substitution and scaling are not the same operation.

## Planning more than one meal

For a week, or anything with more than one dish, call `shopping_list` with all
the recipe ids at once. It merges amounts across recipes even when they were
written in different units, subtracts what's already in the kitchen, and leaves
off staples — all of which is tedious and error-prone to do by hand.

## Close the loop

When they report back, call `rate_recipe` with their verdict and whatever
they'd change. Ratings drive search ranking, so this is what makes the pantry
improve rather than just accumulate. Then `use_up` whatever the recipe consumed.

Over time, `decision_history` shows patterns worth mentioning — what they keep
turning down, what they cook on repeat.
