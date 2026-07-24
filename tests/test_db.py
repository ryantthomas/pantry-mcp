from pantry_mcp import db, markdown

SAMPLE = dict(
    title="Weeknight Chana Masala",
    ingredients=[
        "2 tbsp neutral oil",
        "1 large yellow onion, finely diced",
        "3 cloves garlic, minced",
        "2 cans (14 oz) chickpeas, drained",
        "salt to taste",
    ],
    instructions=[
        "Heat the oil in a wide pan over medium heat.",
        "Cook the onion until deeply browned, about 12 minutes.",
        "Add the garlic and chickpeas and simmer 15 minutes.",
    ],
    description="A fast, pantry-stable curry.",
    servings="4",
    prep_minutes=10,
    cook_minutes=30,
    tags=["indian", "vegetarian", "weeknight"],
)


def test_save_and_get_roundtrip():
    recipe_id = db.save_recipe(**SAMPLE)
    recipe = db.get_recipe(recipe_id)

    assert recipe["title"] == "Weeknight Chana Masala"
    assert recipe["total_minutes"] == 40  # derived from prep + cook
    assert len(recipe["instructions"]) == 3
    assert len(recipe["ingredients"]) == 5
    assert recipe["tags"] == ["indian", "vegetarian", "weeknight"]


def test_ingredients_are_normalized_into_nodes():
    recipe_id = db.save_recipe(**SAMPLE)
    names = [i["name"] for i in db.get_recipe(recipe_id)["ingredients"]]
    assert "yellow onion" in names
    assert "chickpeas" in names

    garlic = next(i for i in db.get_recipe(recipe_id)["ingredients"] if i["name"] == "garlic")
    assert garlic["quantity"] == 3.0
    assert garlic["unit"] == "clove"


def test_ingredients_are_shared_across_recipes():
    db.save_recipe(**SAMPLE)
    db.save_recipe(
        title="Garlic Confit",
        ingredients=["3 cloves garlic, minced", "1 cup olive oil"],
        instructions=["Cook low and slow."],
    )
    # 'garlic' is one node used twice, not two rows.
    assert db.pantry_stats()["distinct_ingredients"] == 6


def test_get_missing_recipe_returns_none():
    assert db.get_recipe("does-not-exist") is None


def test_save_requires_instructions():
    import pytest

    with pytest.raises(ValueError):
        db.save_recipe(title="Empty", ingredients=["water"], instructions=[])


class TestSearch:
    def test_full_text(self):
        recipe_id = db.save_recipe(**SAMPLE)
        assert [r["id"] for r in db.search_recipes(query="chana")] == [recipe_id]

    def test_matches_instruction_text(self):
        db.save_recipe(**SAMPLE)
        assert db.search_recipes(query="deeply browned")

    def test_by_ingredient(self):
        db.save_recipe(**SAMPLE)
        assert db.search_recipes(ingredient="chickpeas")
        assert not db.search_recipes(ingredient="pork")

    def test_by_tag(self):
        db.save_recipe(**SAMPLE)
        assert db.search_recipes(tag="vegetarian")

    def test_by_max_time(self):
        db.save_recipe(**SAMPLE)
        assert not db.search_recipes(max_total_minutes=20)
        assert db.search_recipes(max_total_minutes=45)

    def test_filters_combine_with_and(self):
        db.save_recipe(**SAMPLE)
        assert not db.search_recipes(tag="vegetarian", ingredient="pork")

    def test_fts_operators_are_not_injected(self):
        db.save_recipe(**SAMPLE)
        # Unquoted, this is an FTS5 syntax error rather than a search.
        assert db.search_recipes(query='chana AND ("') is not None
        assert db.search_recipes(query='"*^ OR NEAR(') == []

    def test_empty_query_returns_everything(self):
        db.save_recipe(**SAMPLE)
        assert len(db.search_recipes()) == 1


class TestRating:
    def test_rating_and_cook_count(self):
        recipe_id = db.save_recipe(**SAMPLE)
        assert db.rate_recipe(recipe_id, 5, "needed more salt")

        recipe = db.get_recipe(recipe_id)
        assert recipe["rating"] == 5
        assert recipe["times_cooked"] == 1
        assert "needed more salt" in recipe["notes"]

    def test_notes_accumulate(self):
        recipe_id = db.save_recipe(**SAMPLE)
        db.rate_recipe(recipe_id, 4, "first try")
        db.rate_recipe(recipe_id, 5, "second try")

        recipe = db.get_recipe(recipe_id)
        assert "first try" in recipe["notes"]
        assert "second try" in recipe["notes"]
        assert recipe["times_cooked"] == 2

    def test_out_of_range_rejected(self):
        import pytest

        recipe_id = db.save_recipe(**SAMPLE)
        with pytest.raises(ValueError):
            db.rate_recipe(recipe_id, 9)

    def test_unknown_recipe(self):
        assert not db.rate_recipe("nope", 5)

    def test_rated_recipes_rank_first(self):
        db.save_recipe(title="Unrated", ingredients=["x"], instructions=["do it"])
        rated = db.save_recipe(title="Rated", ingredients=["x"], instructions=["do it"])
        db.rate_recipe(rated, 5)
        assert db.search_recipes()[0]["id"] == rated


def test_resave_replaces_edges_without_duplicating():
    recipe_id = db.save_recipe(**SAMPLE)
    db.save_recipe(**{**SAMPLE, "tags": ["indian"]}, recipe_id=recipe_id)

    recipe = db.get_recipe(recipe_id)
    assert recipe["tags"] == ["indian"]
    assert len(recipe["ingredients"]) == 5
    assert db.pantry_stats()["recipes"] == 1


def test_resave_preserves_rating_and_created_at():
    recipe_id = db.save_recipe(**SAMPLE)
    db.rate_recipe(recipe_id, 5)
    created = db.get_recipe(recipe_id)["created_at"]

    db.save_recipe(**SAMPLE, recipe_id=recipe_id)
    recipe = db.get_recipe(recipe_id)
    assert recipe["rating"] == 5
    assert recipe["created_at"] == created


def test_links():
    a = db.save_recipe(**SAMPLE)
    b = db.save_recipe(**{**SAMPLE, "title": "Chana Masala with Spinach"})
    db.link_recipes(b, a, "VARIANT_OF")

    links = db.get_recipe(b)["links"]
    assert links[0]["relation"] == "VARIANT_OF"
    assert links[0]["to_recipe_id"] == a


class TestMarkdown:
    def test_renders_expected_sections(self):
        recipe_id = db.save_recipe(**SAMPLE)
        text = markdown.render(db.get_recipe(recipe_id))

        assert text.startswith("---\n")
        assert "# Weeknight Chana Masala" in text
        assert "## Ingredients" in text
        assert "- 2 cans (14 oz) chickpeas, drained" in text
        assert "2. Cook the onion until deeply browned, about 12 minutes." in text
        assert 'tags: ["indian", "vegetarian", "weeknight"]' in text

    def test_writes_a_file(self):
        recipe_id = db.save_recipe(**SAMPLE)
        path = markdown.write(db.get_recipe(recipe_id))

        assert path.exists()
        assert path.suffix == ".md"
        assert "Chana Masala" in path.read_text(encoding="utf-8")
