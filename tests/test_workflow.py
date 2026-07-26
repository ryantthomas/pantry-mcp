"""Inventory matching and the propose -> promote -> cook loop."""

import pytest

from pantry_mcp import db

SAMPLE = dict(
    title="Weeknight Chana Masala",
    ingredients=[
        "2 tbsp neutral oil",
        "1 large yellow onion, finely diced",
        "3 cloves garlic, minced",
        "2 cans (14 oz) chickpeas, drained",
        "salt to taste",
    ],
    instructions=["Heat the oil.", "Brown the onion.", "Simmer with chickpeas."],
    tags=["indian", "vegetarian"],
)

# neutral oil and salt are staples, so only these three ever count as missing.
NON_STAPLES = ["chickpeas", "garlic", "yellow onion"]


def titles(results):
    return [r["title"] for r in results]


class TestInventory:
    def test_stock_canonicalizes_onto_recipe_nodes(self):
        db.save_recipe(**SAMPLE)
        db.stock_pantry(["2 cans chickpeas, drained"])

        # Same node the recipe uses, not a second row.
        assert [i["name"] for i in db.list_inventory()] == ["chickpeas"]
        assert db.pantry_stats()["distinct_ingredients"] == 5

    def test_informal_phrasing_still_matches(self):
        db.save_recipe(**SAMPLE)
        db.stock_pantry(["half a bag of chickpeas"])
        assert db.find_recipes_i_can_make(missing_at_most=2)[0]["missing"] == [
            "garlic", "yellow onion"
        ]

    def test_use_up_removes(self):
        db.stock_pantry(["chickpeas", "cilantro"])
        assert db.use_up(["cilantro"]) == ["cilantro"]
        assert [i["name"] for i in db.list_inventory()] == ["chickpeas"]

    def test_use_up_unknown_is_a_noop(self):
        db.stock_pantry(["chickpeas"])
        assert db.use_up(["saffron"]) == []

    def test_restocking_updates_rather_than_duplicates(self):
        db.stock_pantry(["1 can chickpeas"])
        db.stock_pantry(["3 cans chickpeas"])
        inventory = db.list_inventory()
        assert len(inventory) == 1
        assert inventory[0]["quantity"] == 3.0


class TestCanMake:
    def test_nothing_stocked_means_nothing_cookable(self):
        db.save_recipe(**SAMPLE)
        assert db.find_recipes_i_can_make(missing_at_most=0) == []

    def test_fully_stocked_is_cookable_now(self):
        db.save_recipe(**SAMPLE)
        db.stock_pantry(NON_STAPLES)

        results = db.find_recipes_i_can_make(missing_at_most=0)
        assert titles(results) == ["Weeknight Chana Masala"]
        assert results[0]["missing"] == []

    def test_staples_never_count_as_missing(self):
        db.save_recipe(**SAMPLE)
        db.stock_pantry(NON_STAPLES)
        # Oil and salt were never stocked, yet the recipe is cookable.
        missing = db.find_recipes_i_can_make(missing_at_most=5)[0]["missing"]
        assert "salt" not in missing
        assert "neutral oil" not in missing

    def test_reports_the_exact_shopping_delta(self):
        db.save_recipe(**SAMPLE)
        db.stock_pantry(["chickpeas"])

        results = db.find_recipes_i_can_make(missing_at_most=3)
        assert results[0]["missing"] == ["garlic", "yellow onion"]

    def test_missing_at_most_is_a_boundary(self):
        db.save_recipe(**SAMPLE)
        db.stock_pantry(["chickpeas"])
        assert db.find_recipes_i_can_make(missing_at_most=1) == []
        assert db.find_recipes_i_can_make(missing_at_most=2)

    def test_ranks_fewest_missing_first(self):
        db.save_recipe(**SAMPLE)
        db.save_recipe(
            title="Garlic Toast",
            ingredients=["2 cloves garlic, minced", "4 slices bread"],
            instructions=["Toast it."],
        )
        db.stock_pantry(["garlic", "bread"])

        results = db.find_recipes_i_can_make(missing_at_most=5)
        assert titles(results)[0] == "Garlic Toast"

    def test_candidates_are_not_offered_as_cookable(self):
        db.propose_candidates([SAMPLE])
        db.stock_pantry(NON_STAPLES)
        assert db.find_recipes_i_can_make(missing_at_most=0) == []


class TestProposalLoop:
    @pytest.fixture
    def batch(self):
        return db.propose_candidates(
            [
                {**SAMPLE, "title": "Chana Masala"},
                {**SAMPLE, "title": "Red Lentil Dal"},
                {**SAMPLE, "title": "Aloo Gobi"},
            ],
            context="wants something Indian, 30 min",
        )

    def test_candidates_persist_before_any_choice(self, batch):
        assert len(batch["candidates"]) == 3
        assert db.pantry_stats()["candidates"] == 3
        assert db.pantry_stats()["recipes"] == 0

    def test_candidates_are_hidden_from_search(self, batch):
        assert db.search_recipes() == []
        assert len(db.search_recipes(include_candidates=True)) == 3

    def test_proposal_is_journaled_with_context(self, batch):
        proposed = [d for d in db.decision_history() if d["action"] == "proposed"]
        assert len(proposed) == 3
        assert proposed[0]["reason"] == "wants something Indian, 30 min"

    def test_promote_saves_the_pick_and_rejects_siblings(self, batch):
        chosen = batch["candidates"][1]["id"]
        result = db.promote_candidate(chosen, reason="wanted something lighter")

        assert result["accepted"] == chosen
        assert len(result["rejected"]) == 2

        assert titles(db.search_recipes()) == ["Red Lentil Dal"]
        assert db.pantry_stats()["recipes"] == 1

    def test_rejections_are_journaled(self, batch):
        db.promote_candidate(batch["candidates"][0]["id"], reason="fastest")
        history = db.decision_history()
        rejected = [d for d in history if d["action"] == "rejected"]

        assert {d["title"] for d in rejected} == {"Red Lentil Dal", "Aloo Gobi"}
        # The user's reason belongs on the acceptance, not the rejections.
        assert all(d["reason"] == "passed over in favor of Chana Masala" for d in rejected)
        accepted = next(d for d in history if d["action"] == "accepted")
        assert accepted["reason"] == "fastest"

    def test_whole_batch_shares_one_id(self, batch):
        batches = {d["batch"] for d in db.decision_history() if d["action"] == "proposed"}
        assert batches == {batch["batch"]}

    def test_cooking_is_journaled(self, batch):
        chosen = batch["candidates"][0]["id"]
        db.promote_candidate(chosen)
        db.rate_recipe(chosen, 5, "great")

        assert [d["action"] for d in db.decision_history()][0] == "cooked"

    def test_rating_a_candidate_directly_promotes_it(self, batch):
        # The user cooked one without a formal pick; it shouldn't stay hidden.
        chosen = batch["candidates"][2]["id"]
        db.rate_recipe(chosen, 4)
        assert titles(db.search_recipes()) == ["Aloo Gobi"]


def test_staple_flag_persists():
    db.save_recipe(
        title="Toast", ingredients=["2 slices bread", "1 tbsp butter"],
        instructions=["Toast it."],
    )
    db.stock_pantry(["butter"], staple=True)
    db.use_up(["butter"])  # gone from inventory, but still assumed on hand

    assert db.find_recipes_i_can_make(missing_at_most=5)[0]["missing"] == ["bread"]
