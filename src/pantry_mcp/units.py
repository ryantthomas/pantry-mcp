"""Unit conversion, and rendering amounts back into something a cook can read.

Two jobs, deliberately separated:

1. `to_base` collapses an amount onto a comparable scale — millilitres for
   volume, grams for mass — so "2 tbsp" and "1/8 cup" stop being unrelated
   strings and start being the same number. That is what makes scaling,
   shortage checks and shopping-list merges possible.

2. `render_amount` turns that number back into "1½ cups". This is the half
   that's easy to skip and the half people notice: arithmetic on 236.588 ml
   is trivial, but a recipe that asks for 1.4999999 cups reads as broken.

Nothing here touches the database, so it can be tested in isolation.

Dimensions are strings rather than an enum because counts carry their unit
with them: `count:clove` and `count:head` must never be comparable, while
`volume` is comparable with itself regardless of the unit it arrived in.
"""

from __future__ import annotations

from fractions import Fraction

# --- conversion tables ------------------------------------------------------

_TO_ML: dict[str, float] = {
    "teaspoon": 4.92892,
    "tablespoon": 14.78676,
    "fluid ounce": 29.57353,
    "cup": 236.5882,
    "pint": 473.1765,
    "quart": 946.3529,
    "gallon": 3785.412,
    "milliliter": 1.0,
    "liter": 1000.0,
}

_TO_G: dict[str, float] = {
    "gram": 1.0,
    "kilogram": 1000.0,
    "ounce": 28.34952,
    "pound": 453.5924,
}

# Discrete things you can count. Each keeps its own dimension, so cloves are
# comparable with cloves and never with heads.
_COUNTABLE = frozenset({
    "clove", "slice", "piece", "head", "sprig", "stalk",
    "can", "jar", "package", "bunch",
})

# Genuinely vague. A "pinch" is not a quantity, and pretending otherwise would
# put made-up numbers into the shortage math.
_UNMEASURED = frozenset({"pinch", "dash", "handful"})

# Grams per US cup. Volume-to-mass is ingredient-specific — a cup of flour and
# a cup of honey differ by nearly 3x — so there is no global conversion, only
# this table and whatever gets learned later. Keys are canonical ingredient
# names as produced by parsing.canonical_ingredient_name.
SEED_DENSITIES: dict[str, float] = {
    # flours and dry baking
    "all-purpose flour": 120, "flour": 120, "bread flour": 127,
    "whole wheat flour": 113, "cake flour": 114, "cornstarch": 128,
    "cornmeal": 138, "semolina": 167, "cocoa powder": 85,
    "baking powder": 192, "baking soda": 220,
    # sugars and syrups
    "granulated sugar": 200, "sugar": 200, "brown sugar": 213,
    "powdered sugar": 120, "honey": 340, "maple syrup": 322, "molasses": 337,
    # dairy and fats
    "butter": 227, "milk": 244, "heavy cream": 232, "yogurt": 245,
    "sour cream": 230, "olive oil": 216, "vegetable oil": 218,
    "neutral oil": 218, "oil": 218,
    # grains and pulses (dry)
    "rolled oats": 90, "rice": 185, "white rice": 185, "brown rice": 190,
    "basmati rice": 180, "quinoa": 170, "lentils": 192, "chickpeas": 200,
    # everything else
    "water": 236, "breadcrumbs": 108, "panko": 60, "peanut butter": 258,
    "chocolate chips": 170, "raisins": 145, "coconut milk": 240,
    "soy sauce": 255, "tomato sauce": 245, "kosher salt": 145, "salt": 273,
}

# Preferred output ladders, largest first. Rendering walks these and takes the
# first unit that leaves a number a person would actually write down.
_VOLUME_US = (("cup", 236.5882, 0.25), ("tablespoon", 14.78676, 1.0),
              ("teaspoon", 4.92892, 0.0))
_VOLUME_METRIC = (("liter", 1000.0, 1.0), ("milliliter", 1.0, 0.0))
_MASS_US = (("pound", 453.5924, 0.75), ("ounce", 28.34952, 0.0))
_MASS_METRIC = (("kilogram", 1000.0, 1.0), ("gram", 1.0, 0.0))

_METRIC_UNITS = frozenset({"milliliter", "liter", "gram", "kilogram"})

# The band in which a US kitchen unit still reads naturally. Below it you're
# measuring dust; above it you've lost count.
_READABLE_LOW, _READABLE_HIGH = 0.25, 24.0

_ABBREVIATIONS = {
    "teaspoon": "tsp", "tablespoon": "tbsp", "fluid ounce": "fl oz",
    "gram": "g", "kilogram": "kg", "ounce": "oz", "pound": "lb",
    "milliliter": "ml", "liter": "l",
}

# Denominators a kitchen actually uses. Snapping to this set is why scaling
# prints ⅔ cup instead of 0.6666666666666666 cup.
_KITCHEN_DENOMINATORS = (1, 2, 3, 4, 8)

_VULGAR = {
    Fraction(1, 2): "½", Fraction(1, 3): "⅓", Fraction(2, 3): "⅔",
    Fraction(1, 4): "¼", Fraction(3, 4): "¾", Fraction(1, 8): "⅛",
    Fraction(3, 8): "⅜", Fraction(5, 8): "⅝", Fraction(7, 8): "⅞",
}


# --- conversion -------------------------------------------------------------


def dimension_of(unit: str | None) -> str | None:
    """The comparison space a unit lives in, or None if it isn't measurable.

    A bare quantity with no unit ("3 eggs") counts as `count:each`, which is
    what lets two eggs in the fridge answer a recipe asking for three.
    """
    if unit is None:
        return "count:each"
    if unit in _TO_ML:
        return "volume"
    if unit in _TO_G:
        return "mass"
    if unit in _COUNTABLE:
        return f"count:{unit}"
    return None


def to_base(
    quantity: float | None, unit: str | None
) -> tuple[float | None, str | None]:
    """Collapse an amount onto its base scale: ml for volume, g for mass.

    Returns (None, None) when there's nothing to compare — no quantity at all,
    or a unit like "pinch" that doesn't denote an amount.
    """
    if quantity is None or unit in _UNMEASURED:
        return None, None
    dimension = dimension_of(unit)
    if dimension is None:
        return None, None
    if dimension == "volume":
        return quantity * _TO_ML[unit], dimension
    if dimension == "mass":
        return quantity * _TO_G[unit], dimension
    return float(quantity), dimension


def convert(
    quantity: float | None, unit: str | None, target_unit: str
) -> float | None:
    """Express an amount in `target_unit`, or None if they aren't comparable."""
    base, dimension = to_base(quantity, unit)
    if base is None or dimension != dimension_of(target_unit):
        return None
    if dimension == "volume":
        return base / _TO_ML[target_unit]
    if dimension == "mass":
        return base / _TO_G[target_unit]
    return base


def grams_per_cup(name: str, learned: float | None = None) -> float | None:
    """Density for volume-to-mass, preferring what the pantry has learned."""
    return learned if learned is not None else SEED_DENSITIES.get(name.lower())


def grams_from_base(
    base_quantity: float | None, dimension: str | None, density: float | None
) -> float | None:
    """Grams from an already-collapsed amount, crossing volume only with a density.

    This is the bridge that lets "500 g butter" in the kitchen answer a recipe
    asking for "4 tbsp butter". Without a density it returns None rather than
    guessing — a cup of flour and a cup of honey differ by nearly 3x.
    """
    if base_quantity is None:
        return None
    if dimension == "mass":
        return base_quantity
    if dimension == "volume" and density is not None:
        return base_quantity / _TO_ML["cup"] * density
    return None


def to_grams(
    quantity: float | None, unit: str | None, density: float | None
) -> float | None:
    """Mass in grams, crossing from volume only when the density is known."""
    base, dimension = to_base(quantity, unit)
    return grams_from_base(base, dimension, density)


# --- rendering --------------------------------------------------------------


def pluralize(word: str) -> str:
    """'onion' -> 'onions'. Assumes the word is already singular."""
    if word.endswith(("s", "x", "z", "ch", "sh")):
        return word + "es"
    return word + "s"


def _pluralize(unit: str, value: float, rendered: str) -> str:
    """Pluralize against what the reader sees, not the float behind it.

    Two traps. 48 teaspoons is 0.99999983 cups, which displays as "1" — so the
    float says plural while the page says singular. And amounts under one take
    the singular: a recipe asks for ½ cup, never ½ cups.
    """
    if rendered == "1" or value < 1:
        return unit
    return pluralize(unit)


def _snap(value: float) -> Fraction:
    """Nearest fraction with a denominator a cook would recognise."""
    candidates = [
        Fraction(numerator, denominator)
        for denominator in _KITCHEN_DENOMINATORS
        for numerator in range(denominator + 1)
    ]
    return min(candidates, key=lambda f: abs(float(f) - value))


def format_number(value: float) -> str:
    """'1.5' -> '1½', '0.333' -> '⅓', '2.0' -> '2'.

    Above 10 the fractions stop helping — nobody measures 12⅛ grams — so
    larger numbers round to something plain.
    """
    if value >= 10:
        return f"{value:.0f}" if value >= 100 else f"{value:.10g}".rstrip(".")
    whole = int(value)
    snapped = _snap(value - whole)
    if snapped == 1:  # rounded up into the next whole number
        whole, snapped = whole + 1, Fraction(0)
    if snapped == 0:
        return str(whole)
    symbol = _VULGAR.get(snapped, f"{snapped.numerator}/{snapped.denominator}")
    return f"{whole}{symbol}" if whole else symbol


def render_amount(
    base_quantity: float | None,
    dimension: str | None,
    preferred_unit: str | None = None,
) -> str | None:
    """Turn a base quantity back into a line a cook can follow.

    `preferred_unit` is a hint taken from what the recipe originally said, so a
    recipe written in grams stays in grams and one written in cups stays in
    cups — but only as far as it stays readable. A sixteenth of a cup is
    rendered as a tablespoon regardless.
    """
    if base_quantity is None or dimension is None:
        return None

    if dimension.startswith("count:"):
        unit = dimension.split(":", 1)[1]
        number = format_number(base_quantity)
        if unit == "each":
            return number
        return f"{number} {_pluralize(unit, base_quantity, number)}"

    metric = preferred_unit in _METRIC_UNITS
    if dimension == "volume":
        ladder = _VOLUME_METRIC if metric else _VOLUME_US
        factors = _TO_ML
    elif dimension == "mass":
        ladder = _MASS_METRIC if metric else _MASS_US
        factors = _TO_G
    else:
        return None

    # Stay in the unit the recipe was written in, as long as the number remains
    # something you'd actually measure. Six tablespoons of butter is six
    # tablespoons; calling it ⅜ cup is arithmetically fine and useless in a
    # kitchen. Outside that band the ladder takes over, so a sixteenth of a cup
    # becomes a tablespoon and 48 teaspoons become a cup.
    if not metric and preferred_unit in factors:
        value = base_quantity / factors[preferred_unit]
        if _READABLE_LOW <= value <= _READABLE_HIGH:
            return _with_unit(preferred_unit, value)

    for unit, factor, threshold in ladder:
        value = base_quantity / factor
        if value >= threshold:
            break
    else:  # pragma: no cover - ladders always end at threshold 0.0
        return None

    return _with_unit(unit, value)


def _with_unit(unit: str, value: float) -> str:
    if unit in _METRIC_UNITS:
        rendered = f"{value:.10g}" if value < 10 else f"{value:.0f}"
        return f"{rendered} {_ABBREVIATIONS[unit]}"
    number = format_number(value)
    label = _ABBREVIATIONS.get(unit) or _pluralize(unit, value, number)
    return f"{number} {label}"
