"""Scaling as a projection, shortages, variants and shopping lists."""

import pytest

from pantry_mcp import db

CAKE = dict(
    title="Plain Cake",
    servings="4 servings",
    ingredients=[
        "2 cups all-purpose flour",
        "1 cup granulated sugar",
        "3 eggs",
        "salt to taste",
    ],
    instructions=["Mix.", "Bake."],
    prep_minutes=15,
    cook_minutes=30,
)


def amounts(recipe):
    return {i["name"]: i["amount"] for i in recipe["ingredients"]}


class TestScaling:
    def test_doubling_doubles_the_measurable(self):
        rid = db.save_recipe(**CAKE)
        assert amounts(db.get_recipe(rid, servings=8))["all-purpose flour"] == "4 cups"

    def test_to_taste_never_multiplies(self):
        rid = db.save_recipe(**CAKE)
        scaled = db.get_recipe(rid, servings=8)
        salt = next(i for i in scaled["ingredients"] if i["name"] == "salt")
        # "2 salt to taste" would be nonsense.
        assert salt["amount"] is None
        assert salt["display"] == "salt (to taste)"

    def test_awkward_factors_still_read_like_a_recipe(self):
        rid = db.save_recipe(**CAKE)
        # 4 -> 6 is 1.5x: two cups of flour becomes three, one cup becomes 1½.
        scaled = amounts(db.get_recipe(rid, servings=6))
        assert scaled["all-purpose flour"] == "3 cups"
        assert scaled["granulated sugar"] == "1½ cups"

    def test_scaling_down(self):
        rid = db.save_recipe(**CAKE)
        assert amounts(db.get_recipe(rid, servings=2))["all-purpose flour"] == "1 cup"

    def test_counts_scale_too(self):
        rid = db.save_recipe(**CAKE)
        assert amounts(db.get_recipe(rid, servings=8))["eggs"] == "6"

    def test_the_stored_recipe_is_untouched(self):
        rid = db.save_recipe(**CAKE)
        db.get_recipe(rid, servings=8)
        assert amounts(db.get_recipe(rid))["all-purpose flour"] == "2 cups"

    def test_scaling_is_idempotent(self):
        rid = db.save_recipe(**CAKE)
        first = amounts(db.get_recipe(rid, servings=8))
        second = amounts(db.get_recipe(rid, servings=8))
        assert first == second

    def test_times_are_not_scaled(self):
        rid = db.save_recipe(**CAKE)
        scaled = db.get_recipe(rid, servings=8)
        assert scaled["cook_minutes"] == 30
        assert "times are not" in scaled["scaling_note"]

    def test_scaling_reports_where_it_came_from(self):
        rid = db.save_recipe(**CAKE)
        scaled = db.get_recipe(rid, servings=8)
        assert (scaled["scaled_from"], scaled["scaled_to"]) == (4, 8)

    def test_unscalable_recipe_says_so_instead_of_guessing(self):
        rid = db.save_recipe(**{**CAKE, "servings": None})
        scaled = db.get_recipe(rid, servings=8)
        assert "no numeric serving count" in scaled["scaling_note"]
        assert amounts(scaled)["all-purpose flour"] == "2 cups"

    def test_display_line_reassembles_the_ingredient(self):
        rid = db.save_recipe(
            title="Soup", servings="2",
            ingredients=["1 large yellow onion, finely diced"],
            instructions=["Cook."],
        )
        assert db.get_recipe(rid)["ingredients"][0]["display"] == (
            "1 yellow onion, large, finely diced"
        )


class TestShortages:
    def test_having_some_is_not_having_enough(self):
        rid = db.save_recipe(**CAKE)
        db.stock_pantry(["1 cup all-purpose flour", "1 cup granulated sugar", "3 eggs"])

        result = db.find_recipes_i_can_make(missing_at_most=3)[0]
        assert result["missing"] == ["all-purpose flour"]
        assert result["shortages"] == {"all-purpose flour": "1 cup"}

    def test_enough_is_enough(self):
        db.save_recipe(**CAKE)
        db.stock_pantry(["3 cups all-purpose flour", "2 cups granulated sugar", "12 eggs"])

        cookable = db.find_recipes_i_can_make(missing_at_most=0)
        assert len(cookable) == 1
        assert cookable[0]["missing"] == []

    def test_density_bridges_weight_and_volume(self):
        db.save_recipe(**CAKE)
        # Flour is stocked by weight, needed by volume. A cup of flour is 120 g,
        # so 500 g covers two cups and 100 g does not.
        db.stock_pantry(["500 g all-purpose flour", "2 cups granulated sugar", "12 eggs"])
        assert db.find_recipes_i_can_make(missing_at_most=0)[0]["missing"] == []

        db.stock_pantry(["100 g all-purpose flour"])
        assert db.find_recipes_i_can_make(missing_at_most=1)[0]["missing"] == [
            "all-purpose flour"
        ]

    def test_mismatched_scales_fall_back_to_presence(self):
        db.save_recipe(
            title="Salad", servings="4",
            ingredients=["2 cups rocket"], instructions=["Toss."],
        )
        # Rocket has no known density, so grams and cups can't be reconciled.
        # Presence has to be enough rather than a made-up shortage.
        db.stock_pantry(["50 g rocket"])
        assert db.find_recipes_i_can_make(missing_at_most=0)[0]["missing"] == []

    def test_unmeasured_stock_falls_back_to_presence(self):
        db.save_recipe(**CAKE)
        db.stock_pantry(["some all-purpose flour", "granulated sugar", "eggs"])
        # No numbers to compare, so "I have flour" counts.
        assert len(db.find_recipes_i_can_make(missing_at_most=0)) == 1

    def test_incomparable_units_do_not_invent_a_shortage(self):
        db.save_recipe(
            title="Stew", servings="4",
            ingredients=["2 cans tomatoes"], instructions=["Simmer."],
        )
        db.stock_pantry(["1 kg tomatoes"])
        # Cans and kilograms aren't comparable; don't claim they're short.
        assert db.find_recipes_i_can_make(missing_at_most=0)[0]["missing"] == []


class TestShoppingList:
    def test_merges_across_recipes(self):
        a = db.save_recipe(**CAKE)
        b = db.save_recipe(
            title="Biscuits", servings="4",
            ingredients=["1 cup all-purpose flour", "2 tbsp granulated sugar"],
            instructions=["Bake."],
        )
        items = {i["name"]: i for i in db.shopping_list([a, b])}
        assert items["all-purpose flour"]["amount"] == "3 cups"
        assert items["all-purpose flour"]["for"] == ["Biscuits", "Plain Cake"]

    def test_subtracts_what_is_already_stocked(self):
        rid = db.save_recipe(**CAKE)
        db.stock_pantry(["1 cup all-purpose flour"])
        items = {i["name"]: i for i in db.shopping_list([rid])}
        assert items["all-purpose flour"]["amount"] == "1 cup"
        assert items["all-purpose flour"]["partially_stocked"] is True

    def test_fully_stocked_items_drop_off(self):
        rid = db.save_recipe(**CAKE)
        db.stock_pantry(["6 cups all-purpose flour"])
        assert "all-purpose flour" not in {i["name"] for i in db.shopping_list([rid])}

    def test_stock_in_another_unit_still_counts(self):
        rid = db.save_recipe(
            title="Toast", servings="2",
            ingredients=["4 tbsp butter"], instructions=["Spread."],
        )
        db.stock_pantry(["500 g butter"])
        # 4 tbsp is about 57 g, so half a kilo covers it.
        assert db.shopping_list([rid]) == []

    def test_staples_are_never_on_the_list(self):
        rid = db.save_recipe(**CAKE)
        assert "salt" not in {i["name"] for i in db.shopping_list([rid])}

    def test_scales_before_merging(self):
        rid = db.save_recipe(**CAKE)
        items = {i["name"]: i for i in db.shopping_list([rid], servings=8)}
        assert items["all-purpose flour"]["amount"] == "4 cups"


class TestMigration:
    def test_a_pre_0_3_pantry_gets_backfilled(self):
        rid = db.save_recipe(**CAKE)
        db.stock_pantry(["1 cup all-purpose flour"])

        # Rewind to what 0.2 would have left behind: schema present, but none
        # of the parsed columns populated.
        conn = db.connect()
        with conn:
            conn.execute(
                """UPDATE recipe_ingredients SET base_quantity = NULL,
                   dimension = NULL, prep = NULL, note = NULL, scalable = 1"""
            )
            conn.execute("UPDATE recipes SET servings_count = NULL")
            conn.execute("UPDATE inventory SET base_quantity = NULL, dimension = NULL")
            conn.execute("PRAGMA user_version = 2")
        conn.close()

        # Reconnecting is all it should take.
        scaled = db.get_recipe(rid, servings=8)
        assert amounts(scaled)["all-purpose flour"] == "4 cups"
        assert db.find_recipes_i_can_make(missing_at_most=3)[0]["shortages"] == {
            "all-purpose flour": "1 cup"
        }

    def test_backfill_does_not_run_twice(self):
        db.save_recipe(**CAKE)
        conn = db.connect()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.close()
        assert version == db.SCHEMA_VERSION


class TestVariants:
    def test_variant_is_a_new_recipe_linked_to_the_original(self):
        rid = db.save_recipe(**CAKE)
        variant = db.save_variant(
            rid,
            ingredients=["2 cups all-purpose flour", "1 cup honey", "3 eggs"],
            title="Honey Cake",
            note="swapped sugar for honey",
        )

        assert variant["id"] != rid
        stored = db.get_recipe(variant["id"])
        assert stored["title"] == "Honey Cake"
        assert stored["links"] == [
            {"relation": "VARIANT_OF", "to_recipe_id": rid, "title": "Plain Cake"}
        ]

    def test_the_original_survives_untouched(self):
        rid = db.save_recipe(**CAKE)
        db.save_variant(rid, ingredients=["1 cup honey"], title="Honey Cake")
        assert "granulated sugar" in amounts(db.get_recipe(rid))

    def test_unspecified_fields_carry_over(self):
        rid = db.save_recipe(**CAKE)
        variant = db.get_recipe(db.save_variant(rid, title="Same Cake")["id"])
        assert variant["servings"] == "4 servings"
        assert len(variant["ingredients"]) == 4

    def test_unknown_recipe_is_an_error(self):
        with pytest.raises(ValueError):
            db.save_variant("nope")
