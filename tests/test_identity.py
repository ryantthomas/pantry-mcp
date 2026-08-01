"""One ingredient node per ingredient, whatever the recipe called it."""

import pytest

from pantry_mcp import db
from pantry_mcp.parsing import singularize


class TestSingularize:
    @pytest.mark.parametrize(
        "word,expected",
        [
            ("eggs", "egg"),
            ("egg", "egg"),
            ("onions", "onion"),
            ("tomatoes", "tomato"),
            ("dishes", "dish"),
            ("berries", "berry"),
            ("leaves", "leaf"),
            ("halves", "half"),
        ],
    )
    def test_rules(self, word, expected):
        assert singularize(word) == expected

    @pytest.mark.parametrize(
        "word", ["molasses", "asparagus", "couscous", "hummus", "glass", "oats"]
    )
    def test_words_that_only_look_plural(self, word):
        # 'molasse' is not a thing, and it's a seeded density key.
        assert singularize(word) == word

    def test_only_the_last_word_moves(self):
        # A green bean is a kind of bean, not a kind of green.
        assert singularize("green beans") == "green bean"
        assert singularize("chocolate chips") == "chocolate chip"

    def test_short_words_are_left_alone(self):
        assert singularize("as") == "as"


class TestNodeIdentity:
    def test_singular_and_plural_are_one_node(self):
        db.save_recipe(title="A", servings="2",
                       ingredients=["3 eggs"], instructions=["Cook."])
        db.save_recipe(title="B", servings="2",
                       ingredients=["1 egg"], instructions=["Cook."])
        assert db.pantry_stats()["distinct_ingredients"] == 1

    def test_the_first_spelling_stays_the_display_name(self):
        db.save_recipe(title="A", servings="2",
                       ingredients=["2 cans chickpeas"], instructions=["Cook."])
        db.save_recipe(title="B", servings="2",
                       ingredients=["1 chickpea"], instructions=["Cook."])
        assert [i["name"] for i in db.list_inventory()] == []
        assert db.pantry_stats()["top_ingredients"][0]["name"] == "chickpeas"

    def test_stocking_one_form_satisfies_the_other(self):
        db.save_recipe(title="B", servings="2",
                       ingredients=["1 egg"], instructions=["Cook."])
        db.stock_pantry(["12 eggs"])
        assert [r["title"] for r in db.find_recipes_i_can_make(0)] == ["B"]

    def test_use_up_matches_across_forms(self):
        db.stock_pantry(["12 eggs"])
        assert db.use_up(["egg"]) == ["egg"]
        assert db.list_inventory() == []

    def test_search_finds_either_form(self):
        db.save_recipe(title="A", servings="2",
                       ingredients=["3 eggs"], instructions=["Cook."])
        assert [r["title"] for r in db.search_recipes(ingredient="egg")] == ["A"]
        assert [r["title"] for r in db.search_recipes(ingredient="eggs")] == ["A"]

    def test_shopping_list_has_one_line_per_ingredient(self):
        a = db.save_recipe(title="A", servings="2",
                           ingredients=["3 eggs"], instructions=["Cook."])
        b = db.save_recipe(title="B", servings="2",
                           ingredients=["1 egg"], instructions=["Cook."])
        items = db.shopping_list([a, b])
        assert [(i["name"], i["amount"]) for i in items] == [("eggs", "4")]

    def test_shopping_list_agrees_with_the_count(self):
        # The node is named 'egg' here, since that recipe was saved first.
        a = db.save_recipe(title="A", servings="2",
                           ingredients=["1 egg"], instructions=["Cook."])
        b = db.save_recipe(title="B", servings="2",
                           ingredients=["3 eggs"], instructions=["Cook."])
        # Not "4 egg".
        assert db.shopping_list([a, b])[0]["name"] == "eggs"

    def test_shopping_list_singular_at_one(self):
        a = db.save_recipe(title="A", servings="2",
                           ingredients=["2 eggs"], instructions=["Cook."])
        assert db.shopping_list([a], servings=1)[0]["name"] == "egg"

    def test_densities_survive_singularization(self):
        # 'chickpeas' is a seeded density; the key is normalized, not lost.
        db.save_recipe(title="A", servings="2",
                       ingredients=["1 cup chickpeas"], instructions=["Cook."])
        db.stock_pantry(["100 g chickpeas"])
        # 1 cup of chickpeas is ~200 g, so 100 g is short — only computable
        # because the density still resolves.
        assert db.find_recipes_i_can_make(1)[0]["missing"] == ["chickpeas"]

    def test_staples_still_match(self):
        db.save_recipe(title="A", servings="2",
                       ingredients=["1 egg", "salt to taste"], instructions=["Cook."])
        db.stock_pantry(["12 eggs"])
        assert db.find_recipes_i_can_make(0)[0]["missing"] == []


class TestCountAgreement:
    def line(self, recipe_id, servings=None):
        return [i["display"] for i in db.get_recipe(recipe_id, servings)["ingredients"]]

    def test_bare_counts_pluralize(self):
        rid = db.save_recipe(title="A", servings="2",
                             ingredients=["1 large yellow onion"], instructions=["Cook."])
        assert self.line(rid) == ["1 yellow onion, large"]
        assert self.line(rid, servings=4) == ["2 yellow onions, large"]

    def test_an_already_plural_name_is_not_doubled(self):
        rid = db.save_recipe(title="A", servings="2",
                             ingredients=["3 eggs"], instructions=["Cook."])
        # Not "eggses".
        assert self.line(rid) == ["3 eggs"]

    def test_a_plural_name_goes_singular_at_one(self):
        rid = db.save_recipe(title="A", servings="6",
                             ingredients=["3 eggs"], instructions=["Cook."])
        assert self.line(rid, servings=2) == ["1 egg"]

    def test_units_are_left_alone(self):
        rid = db.save_recipe(title="A", servings="2",
                             ingredients=["2 cans chickpeas"], instructions=["Cook."])
        # The unit already carries the plural; the ingredient shouldn't change.
        assert self.line(rid, servings=4) == ["4 cans chickpeas"]


class TestMerging:
    def split_nodes(self, stock=()):
        """Build the pre-0.3.1 state: 'egg' and 'eggs' as two real rows.

        All of it happens on one connection, because reconnecting is what
        triggers the merge — anything set up afterwards would be pointing at a
        node that no longer exists.

        `stock` is (which_node, quantity, updated_at) with which_node in
        {"loser", "survivor"}.
        """
        a = db.save_recipe(title="A", servings="2",
                           ingredients=["3 eggs"], instructions=["Cook."])
        b = db.save_recipe(title="B", servings="2",
                           ingredients=["1 egg"], instructions=["Cook."])
        conn = db.connect()
        with conn:
            conn.execute("DROP INDEX IF EXISTS idx_ingredients_key")
            loser = conn.execute(
                "INSERT INTO ingredients (name, match_key) VALUES ('egg', 'egg-old')"
            ).lastrowid
            survivor = conn.execute(
                "SELECT id FROM ingredients WHERE name = 'eggs'"
            ).fetchone()["id"]
            # Point recipe B at the second node, as an old pantry would have.
            conn.execute(
                "UPDATE recipe_ingredients SET ingredient_id = ? WHERE recipe_id = ?",
                (loser, b),
            )
            for which, quantity, when in stock:
                conn.execute(
                    """INSERT INTO inventory (ingredient_id, quantity, note, updated_at)
                       VALUES (?,?,?,?)""",
                    (loser if which == "loser" else survivor,
                     quantity, f"{quantity:g} eggs", when),
                )
            conn.execute("PRAGMA user_version = 3")
        conn.close()
        return a, b, loser

    def test_duplicate_nodes_are_merged_on_upgrade(self):
        self.split_nodes()
        # Reconnecting is all it should take.
        assert db.pantry_stats()["distinct_ingredients"] == 1

    def test_the_more_used_spelling_wins(self):
        self.split_nodes()
        assert db.pantry_stats()["top_ingredients"][0]["name"] == "eggs"

    def test_recipes_are_repointed_not_orphaned(self):
        a, b, _ = self.split_nodes()
        assert [i["name"] for i in db.get_recipe(b)["ingredients"]] == ["eggs"]
        assert db.pantry_stats()["top_ingredients"][0]["uses"] == 2

    def test_stock_on_both_forms_keeps_the_newer(self):
        # Both spellings stocked: inventory is keyed on ingredient_id, so only
        # one row can survive the repoint.
        self.split_nodes(stock=[
            ("loser", 99.0, "2020-01-01T00:00:00+00:00"),
            ("survivor", 5.0, "2026-01-01T00:00:00+00:00"),
        ])
        inventory = db.list_inventory()
        assert len(inventory) == 1
        assert inventory[0]["quantity"] == 5.0  # the 2026 entry, not the 2020 one

    def test_the_newer_entry_wins_from_either_side(self):
        self.split_nodes(stock=[
            ("loser", 99.0, "2026-01-01T00:00:00+00:00"),
            ("survivor", 5.0, "2020-01-01T00:00:00+00:00"),
        ])
        inventory = db.list_inventory()
        assert len(inventory) == 1
        # The newer entry was on the node being deleted, so it had to move.
        assert (inventory[0]["name"], inventory[0]["quantity"]) == ("eggs", 99.0)

    def test_stock_on_only_the_losing_form_survives(self):
        self.split_nodes(stock=[("loser", 7.0, "2020-01-01T00:00:00+00:00")])
        inventory = db.list_inventory()
        assert len(inventory) == 1
        assert (inventory[0]["name"], inventory[0]["quantity"]) == ("eggs", 7.0)

    def test_merging_does_not_run_again(self):
        self.split_nodes()
        db.pantry_stats()  # triggers the merge
        conn = db.connect()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.close()
        assert version == db.SCHEMA_VERSION
