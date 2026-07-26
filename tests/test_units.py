"""Conversion, and the rendering that decides whether scaling looks broken."""

import pytest

from pantry_mcp import units


class TestDimensions:
    def test_volume_units_share_a_dimension(self):
        assert units.dimension_of("cup") == units.dimension_of("teaspoon") == "volume"

    def test_mass_units_share_a_dimension(self):
        assert units.dimension_of("gram") == units.dimension_of("pound") == "mass"

    def test_counts_keep_their_unit(self):
        # Cloves must never be comparable with heads.
        assert units.dimension_of("clove") == "count:clove"
        assert units.dimension_of("head") == "count:head"

    def test_bare_quantity_is_a_count(self):
        assert units.dimension_of(None) == "count:each"

    def test_vague_units_have_no_dimension(self):
        assert units.dimension_of("pinch") is None


class TestToBase:
    def test_volume_collapses_to_millilitres(self):
        eighth_cup, _ = units.to_base(0.125, "cup")
        two_tbsp, _ = units.to_base(2, "tablespoon")
        assert eighth_cup == pytest.approx(two_tbsp, rel=1e-3)

    def test_mass_collapses_to_grams(self):
        assert units.to_base(1, "pound")[0] == pytest.approx(453.59, rel=1e-3)

    def test_unmeasured_refuses_rather_than_guesses(self):
        assert units.to_base(1, "pinch") == (None, None)

    def test_missing_quantity_refuses(self):
        assert units.to_base(None, "cup") == (None, None)

    def test_unknown_unit_refuses(self):
        assert units.to_base(2, "smidgen") == (None, None)


class TestConvert:
    def test_within_dimension(self):
        assert units.convert(1, "cup", "tablespoon") == pytest.approx(16, rel=1e-3)

    def test_across_dimensions_is_refused(self):
        # Without a density, cups of *what* is unanswerable.
        assert units.convert(1, "cup", "gram") is None

    def test_mismatched_counts_are_refused(self):
        assert units.convert(3, "clove", "head") is None


class TestDensity:
    def test_seed_table_crosses_volume_to_mass(self):
        density = units.grams_per_cup("all-purpose flour")
        assert units.to_grams(2, "cup", density) == pytest.approx(240, rel=1e-2)

    def test_learned_density_wins_over_the_seed(self):
        assert units.grams_per_cup("all-purpose flour", learned=125) == 125

    def test_unknown_ingredient_has_no_density(self):
        assert units.grams_per_cup("dragonfruit") is None

    def test_mass_needs_no_density(self):
        assert units.to_grams(2, "ounce", None) == pytest.approx(56.7, rel=1e-2)

    def test_volume_without_density_refuses(self):
        assert units.to_grams(2, "cup", None) is None


class TestFormatNumber:
    @pytest.mark.parametrize(
        "value,expected",
        [
            (2.0, "2"),
            (1.5, "1½"),
            (0.5, "½"),
            (0.3333333, "⅓"),
            (0.6666666, "⅔"),
            (0.25, "¼"),
            (0.125, "⅛"),
            (2.75, "2¾"),
        ],
    )
    def test_kitchen_fractions(self, value, expected):
        assert units.format_number(value) == expected

    def test_rounding_up_carries_into_the_whole(self):
        assert units.format_number(1.99) == "2"

    def test_large_numbers_drop_the_fractions(self):
        # Nobody weighs out 237⅛ grams.
        assert units.format_number(237.5) == "238"


class TestRenderAmount:
    def render(self, quantity, unit, preferred=None):
        base, dimension = units.to_base(quantity, unit)
        return units.render_amount(base, dimension, preferred or unit)

    def test_the_whole_point(self):
        # 1.5 cups must not render as "1.4999999999 cups".
        assert self.render(1.5, "cup") == "1½ cups"

    def test_singular_when_exactly_one(self):
        assert self.render(1, "cup") == "1 cup"

    def test_steps_down_to_a_sensible_unit(self):
        # A sixteenth of a cup is a tablespoon, and should say so.
        assert self.render(0.0625, "cup") == "1 tbsp"

    def test_steps_up_from_teaspoons(self):
        assert self.render(48, "teaspoon") == "1 cup"

    def test_keeps_the_unit_the_recipe_was_written_in(self):
        # 6 tbsp of butter is ⅜ of a cup, which is true and useless.
        assert self.render(6, "tablespoon") == "6 tbsp"

    def test_amounts_under_one_are_singular(self):
        assert self.render(0.5, "cup") == "½ cup"
        assert self.render(0.75, "cup") == "¾ cup"

    def test_unusual_units_are_kept_when_readable(self):
        assert self.render(2, "quart") == "2 quarts"

    def test_metric_stays_metric(self):
        assert self.render(500, "gram") == "500 g"
        assert self.render(1500, "gram") == "1.5 kg"

    def test_us_mass_stays_us(self):
        assert self.render(8, "ounce") == "8 oz"

    def test_counts_pluralize(self):
        assert self.render(3, "clove") == "3 cloves"
        assert self.render(1, "clove") == "1 clove"

    def test_sibilant_counts_pluralize_correctly(self):
        assert self.render(2, "bunch") == "2 bunches"

    def test_bare_counts_have_no_unit(self):
        assert self.render(3, None) == "3"

    def test_nothing_to_render(self):
        assert units.render_amount(None, None) is None
