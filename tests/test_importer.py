import pytest

from pantry_mcp.importer import find_recipe_node, normalize_recipe_node

PAGE = """
<html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"WebSite","name":"Some Food Blog"}
</script>
<script type="application/ld+json">
{"@context":"https://schema.org",
 "@graph":[
   {"@type":"BreadcrumbList","itemListElement":[]},
   {"@type":["Recipe","NewsArticle"],
    "name":"Sheet-Pan Gochujang Chicken",
    "description":"Sticky, spicy, <b>one pan</b>.",
    "recipeIngredient":["1 1/2 lb chicken thighs","2 tbsp gochujang","1 tsp toasted sesame oil"],
    "recipeInstructions":[
      {"@type":"HowToStep","text":"Heat the oven to 425&deg;F."},
      {"@type":"HowToSection","itemListElement":[
        {"@type":"HowToStep","text":"Toss the chicken with the gochujang."},
        {"@type":"HowToStep","text":"Roast 25 minutes."}]}],
    "recipeYield":"4 servings",
    "prepTime":"PT10M","cookTime":"PT25M",
    "recipeCuisine":"Korean",
    "recipeCategory":["Dinner","Main"],
    "keywords":"weeknight, sheet pan"}]}
</script>
</head><body></body></html>
"""

BLOB_INSTRUCTIONS_PAGE = """
<html><head><script type="application/ld+json">
{"@type":"Recipe","name":"Toast",
 "recipeIngredient":["1 slice bread"],
 "recipeInstructions":"<p>Toast the bread.</p><p>Eat it.</p>"}
</script></head></html>
"""


class TestFindRecipeNode:
    def test_finds_recipe_nested_in_graph(self):
        node = find_recipe_node(PAGE)
        assert node is not None
        assert node["name"] == "Sheet-Pan Gochujang Chicken"

    def test_returns_none_when_absent(self):
        assert find_recipe_node("<html><body>no recipe here</body></html>") is None

    def test_survives_malformed_json(self):
        page = '<script type="application/ld+json">{not json}</script>'
        assert find_recipe_node(page) is None


class TestNormalize:
    @pytest.fixture
    def recipe(self):
        return normalize_recipe_node(find_recipe_node(PAGE), "https://example.com/r")

    def test_scalar_fields(self, recipe):
        assert recipe["title"] == "Sheet-Pan Gochujang Chicken"
        assert recipe["servings"] == "4 servings"
        assert recipe["source_type"] == "imported"
        assert recipe["source_url"] == "https://example.com/r"

    def test_html_stripped_from_description(self, recipe):
        assert recipe["description"] == "Sticky, spicy, one pan ."

    def test_durations_parsed_and_totalled(self, recipe):
        assert recipe["prep_minutes"] == 10
        assert recipe["cook_minutes"] == 25
        assert recipe["total_minutes"] == 35

    def test_flattens_nested_howto_sections(self, recipe):
        assert recipe["instructions"] == [
            "Heat the oven to 425°F.",
            "Toss the chicken with the gochujang.",
            "Roast 25 minutes.",
        ]

    def test_ingredients_kept_verbatim(self, recipe):
        assert recipe["ingredients"][0] == "1 1/2 lb chicken thighs"

    def test_tags_merged_and_deduped(self, recipe):
        assert recipe["tags"] == ["korean", "dinner", "main", "weeknight", "sheet pan"]


def test_instructions_from_html_blob():
    node = find_recipe_node(BLOB_INSTRUCTIONS_PAGE)
    recipe = normalize_recipe_node(node, "https://example.com/toast")
    assert recipe["instructions"] == ["Toast the bread.", "Eat it."]
