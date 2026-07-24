---
name: recipe-finder
description: Find recipes to cook and save the good ones to the pantry. Use when the user asks what to make for dinner, wants recipe ideas, wants to use up an ingredient, shares a recipe URL, or reports back on something they cooked.
---

# Recipe finder

A workflow for going from "what should I make tonight?" to a saved, structured
recipe in the user's pantry. Backed by the `pantry` MCP server.

## Start by checking what they already have

Before inventing anything, call `search_recipes`. If they have a saved recipe
that fits — especially one they rated 4 or 5 — lead with it. A recipe they
already loved beats a novel suggestion, and re-surfacing it is the whole point
of keeping a pantry.

Call `pantry_stats` if you need to orient (empty pantry vs. hundreds of recipes
changes how you should talk about it).

## Establish constraints before proposing

Don't interrogate. Ask at most one or two questions, and only about things that
would actually change the answer:

- **Time** — weeknight-fast or a project?
- **Constraint** — what needs using up, what's off-limits, who's eating?

If the user already said enough to make a reasonable guess, guess and say what
you assumed. "Something with the leftover chickpeas" is enough to work with.

## Propose exactly three

Three is enough to have a real choice and few enough to actually read. For each,
give one line: what it is, roughly how long, and why it fits what they asked for.
Don't write the full recipe yet — that's wasted effort on two of the three.

If a proposal comes from a real source, use `import_recipe_from_url` rather than
reconstructing it from memory. It reads the site's structured data, so quantities
and steps are exact instead of approximated.

## Write out the one they pick

Full ingredients with real quantities, steps in order, and any substitution
worth knowing. Then ask whether to save it — or just save it if they've made it
clear that's what they want.

## Save it properly

Call `save_recipe`. Quality of tags is what makes the pantry searchable a year
from now, so spend a moment on them:

- **Cuisine**: `thai`, `sichuan`, `levantine`
- **Technique**: `braise`, `sheet-pan`, `no-cook`
- **Occasion**: `weeknight`, `make-ahead`, `feeds-a-crowd`
- **Diet**: `vegetarian`, `gluten-free`

Prefer specific over broad: `sheet-pan` earns its place, `food` does not.

Put substitutions, warnings and "this needs more salt than you think" into
`notes` — those are the parts that don't survive in your head.

If it's a spin on something already saved, call `link_recipes` with
`VARIANT_OF`. Those edges are what turn a pile of recipes into a graph.

## Close the loop when they cook it

Any time the user mentions having made something, call `rate_recipe` with their
verdict and whatever they'd change next time. Ratings drive search ranking, so
this is what makes the pantry improve rather than just accumulate.
