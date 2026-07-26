from pantry_mcp.parsing import (
    canonical_ingredient_name,
    parse_ingredient,
    parse_iso_duration_minutes,
    parse_quantity,
    slugify,
)


class TestParseQuantity:
    def test_whole_number(self):
        assert parse_quantity("2 cups flour") == 2.0

    def test_decimal(self):
        assert parse_quantity("1.5 lb beef") == 1.5

    def test_simple_fraction(self):
        assert parse_quantity("1/2 tsp salt") == 0.5

    def test_mixed_number(self):
        assert parse_quantity("1 1/2 cups milk") == 1.5

    def test_range_takes_low_end(self):
        assert parse_quantity("2-3 cloves garlic") == 2.0

    def test_no_quantity(self):
        assert parse_quantity("salt to taste") is None


class TestParseIngredient:
    def test_full_line(self):
        result = parse_ingredient("2 cups all-purpose flour, sifted")
        assert result["quantity"] == 2.0
        assert result["unit"] == "cup"
        assert result["name"] == "all-purpose flour"
        assert result["raw_text"] == "2 cups all-purpose flour, sifted"

    def test_unicode_fraction(self):
        result = parse_ingredient("1½ tsp kosher salt")
        assert result["quantity"] == 1.5
        assert result["unit"] == "teaspoon"
        assert result["name"] == "kosher salt"

    def test_bare_unicode_fraction(self):
        assert parse_ingredient("¾ cup sugar")["quantity"] == 0.75

    def test_unit_synonyms_normalize(self):
        assert parse_ingredient("3 tbsp olive oil")["unit"] == "tablespoon"
        assert parse_ingredient("3 tablespoons olive oil")["unit"] == "tablespoon"

    def test_no_unit(self):
        result = parse_ingredient("2 large eggs")
        assert result["quantity"] == 2.0
        assert result["unit"] is None
        assert result["name"] == "eggs"

    def test_parenthetical_dropped(self):
        result = parse_ingredient("1 can (14 oz) diced tomatoes")
        assert result["unit"] == "can"
        # 'diced' is prep, not identity — canned diced tomatoes share the
        # 'tomatoes' node with every other tomato in the pantry.
        assert result["name"] == "tomatoes"
        assert result["raw_text"] == "1 can (14 oz) diced tomatoes"

    def test_unparsed_line_keeps_raw(self):
        result = parse_ingredient("salt and pepper to taste")
        assert result["quantity"] is None
        assert result["raw_text"] == "salt and pepper to taste"

    def test_html_is_stripped(self):
        result = parse_ingredient("2 cups <b>flour</b>")
        assert result["name"] == "flour"


class TestCanonicalName:
    def test_strips_prep_clause(self):
        assert canonical_ingredient_name("yellow onion, finely diced") == "yellow onion"

    def test_strips_leading_prep_word(self):
        assert canonical_ingredient_name("fresh basil") == "basil"

    def test_strips_trailing_serving_direction(self):
        assert canonical_ingredient_name("salt to taste") == "salt"
        assert canonical_ingredient_name("cilantro for garnish") == "cilantro"

    def test_unwraps_informal_containers(self):
        assert canonical_ingredient_name("half a bag of chickpeas") == "chickpeas"
        assert canonical_ingredient_name("a can of tomatoes") == "tomatoes"
        assert canonical_ingredient_name("some carrots") == "carrots"

    def test_does_not_unwrap_real_compound_names(self):
        # 'leg' isn't a container, so this must survive intact.
        assert canonical_ingredient_name("leg of lamb") == "leg of lamb"


class TestIsoDuration:
    def test_hours_and_minutes(self):
        assert parse_iso_duration_minutes("PT1H30M") == 90

    def test_minutes_only(self):
        assert parse_iso_duration_minutes("PT20M") == 20

    def test_days(self):
        assert parse_iso_duration_minutes("P1DT2H") == 1560

    def test_garbage(self):
        assert parse_iso_duration_minutes("about an hour") is None

    def test_none(self):
        assert parse_iso_duration_minutes(None) is None


def test_slugify():
    assert slugify("Grandma's Ragù Bolognese!") == "grandma-s-ragu-bolognese"
