"""Turning free text into structured rows.

This module is what makes the graph possible later: an ingredient line like
"2 cups all-purpose flour, sifted" becomes (quantity=2.0, unit='cup',
name='all-purpose flour'), so 'flour' can be a node shared across every recipe
that uses it instead of a substring buried in a blob.
"""

from __future__ import annotations

import html
import re
import unicodedata

# --- units ------------------------------------------------------------------

_UNIT_SYNONYMS: dict[str, tuple[str, ...]] = {
    # Deliberately no bare "t"/"T": lowercase lookup makes teaspoon and
    # tablespoon collide, and guessing wrong by 3x is worse than not guessing.
    "teaspoon": ("teaspoon", "teaspoons", "tsp", "tsps"),
    "tablespoon": ("tablespoon", "tablespoons", "tbsp", "tbsps", "tbs", "tbl"),
    "cup": ("cup", "cups", "c"),
    "ounce": ("ounce", "ounces", "oz"),
    "fluid ounce": ("fluid ounce", "fluid ounces", "fl oz", "floz"),
    "pound": ("pound", "pounds", "lb", "lbs"),
    "gram": ("gram", "grams", "g", "gr"),
    "kilogram": ("kilogram", "kilograms", "kg"),
    "milliliter": ("milliliter", "milliliters", "millilitre", "millilitres", "ml"),
    "liter": ("liter", "liters", "litre", "litres", "l"),
    "quart": ("quart", "quarts", "qt"),
    "pint": ("pint", "pints", "pt"),
    "gallon": ("gallon", "gallons", "gal"),
    "clove": ("clove", "cloves"),
    "can": ("can", "cans"),
    "jar": ("jar", "jars"),
    "package": ("package", "packages", "pkg", "packet", "packets"),
    "bunch": ("bunch", "bunches"),
    "sprig": ("sprig", "sprigs"),
    "stalk": ("stalk", "stalks"),
    "slice": ("slice", "slices"),
    "piece": ("piece", "pieces"),
    "head": ("head", "heads"),
    "pinch": ("pinch", "pinches"),
    "dash": ("dash", "dashes"),
    "handful": ("handful", "handfuls"),
}

# Longest-first so "fluid ounce" wins over "ounce".
_UNIT_LOOKUP: dict[str, str] = {
    syn.lower(): canonical
    for canonical, syns in _UNIT_SYNONYMS.items()
    for syn in syns
}
_UNIT_PATTERN = "|".join(
    re.escape(s) for s in sorted(_UNIT_LOOKUP, key=len, reverse=True)
)

# Words that describe *how* an ingredient is prepped, not what it is.
_PREP_WORDS = {
    "chopped", "minced", "diced", "sliced", "grated", "shredded", "crushed",
    "melted", "softened", "beaten", "peeled", "seeded", "trimmed", "rinsed",
    "drained", "packed", "divided", "optional", "fresh", "freshly", "finely",
    "roughly", "coarsely", "thinly", "large", "small", "medium", "ripe",
    "cooked", "uncooked", "raw", "toasted", "ground",
}

# Vague amounts and containers people use when describing what's in the kitchen.
# "half a bag of chickpeas" has to reach the same node as "2 cans chickpeas".
_VAGUE_QUANTIFIERS = {
    "a", "an", "the", "some", "several", "few", "couple", "half", "quarter",
    "leftover", "leftovers", "bag", "box", "bunch", "jar", "bottle", "can",
    "cans", "package", "pack", "container", "tub", "carton", "block", "head",
    "handful", "pinch", "piece", "sprig", "stalk", "clove", "slice",
}

_QTY_RE = re.compile(
    r"""^\s*
    (?P<qty>
        \d+\s+\d+\s*/\s*\d+      # 1 1/2
      | \d+\s*/\s*\d+            # 1/2
      | \d+(?:[.,]\d+)?          # 1  or  1.5
    )
    (?:\s*(?:-|–|—|to)\s*(?:\d+(?:[.,]\d+)?(?:\s*/\s*\d+)?))?   # ranges: take the low end
    """,
    re.VERBOSE,
)

_UNIT_RE = re.compile(rf"^\s*(?P<unit>{_UNIT_PATTERN})\b\.?", re.IGNORECASE)

_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?"
    r"(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$",
    re.IGNORECASE,
)

_TAG_RE = re.compile(r"<[^>]+>")


def strip_html(text: str) -> str:
    """Recipe sites embed markup even inside their JSON-LD. Take it out."""
    return html.unescape(_TAG_RE.sub(" ", text)).strip()


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _expand_vulgar_fractions(text: str) -> str:
    """'1½ cups' -> '1 1/2 cups'. Unicode fractions are everywhere in recipes."""
    out: list[str] = []
    for ch in text:
        decomposed = unicodedata.decomposition(ch)
        if "frac" in decomposed:
            numeric = unicodedata.numeric(ch, None)
            if numeric is not None:
                # Separate from any preceding digit so "1½" reads as "1 + 1/2".
                if out and out[-1].isdigit():
                    out.append(" ")
                out.append(_float_to_fraction_str(numeric))
                continue
        out.append(ch)
    return "".join(out)


def _float_to_fraction_str(value: float) -> str:
    from fractions import Fraction

    frac = Fraction(value).limit_denominator(16)
    return f"{frac.numerator}/{frac.denominator}"


def parse_quantity(text: str) -> float | None:
    """Parse a leading quantity: '1 1/2', '3/4', '2.5', '2-3' (low end)."""
    match = _QTY_RE.match(text)
    if not match:
        return None
    raw = normalize_whitespace(match.group("qty")).replace(",", ".")
    try:
        if " " in raw:  # mixed number, e.g. "1 1/2"
            whole, frac = raw.split(" ", 1)
            num, denom = (part.strip() for part in frac.split("/"))
            return float(whole) + float(num) / float(denom)
        if "/" in raw:
            num, denom = (part.strip() for part in raw.split("/"))
            return float(num) / float(denom)
        return float(raw)
    except (ValueError, ZeroDivisionError):
        return None


def canonical_ingredient_name(text: str) -> str:
    """Reduce an ingredient phrase to the thing you'd actually buy.

    'all-purpose flour, sifted (plus more for dusting)' -> 'all-purpose flour'
    """
    name = re.sub(r"\([^)]*\)", " ", text)          # drop parentheticals
    name = name.split(",", 1)[0]                     # drop the prep clause
    name = normalize_whitespace(name).strip(" .-–—;:").lower()
    name = re.sub(r"^(?:of|or)\s+", "", name)
    # Trailing serving directions aren't part of the ingredient's identity:
    # 'salt to taste' has to land on the same node as 'salt'.
    name = re.sub(
        r"\s*\b(?:to taste|as needed|as desired|for serving|for garnish|"
        r"plus more.*|or more.*|if needed)$",
        "",
        name,
    ).strip()

    # "half a bag of chickpeas" -> "chickpeas", but leave "leg of lamb" alone:
    # only unwrap when everything before "of" is a container or vague amount.
    if " of " in name:
        head, tail = name.split(" of ", 1)
        if head.split() and all(word in _VAGUE_QUANTIFIERS for word in head.split()):
            name = tail.strip()

    words = name.split()
    while words and (words[0] in _PREP_WORDS or words[0] in _VAGUE_QUANTIFIERS):
        words.pop(0)
    while words and words[-1] in _PREP_WORDS:
        words.pop()
    return " ".join(words) or name


def parse_ingredient(line: str) -> dict:
    """Split one ingredient line into quantity / unit / name, keeping the raw text.

    The raw text is always preserved — parsing is a convenience for querying,
    never a replacement for what the recipe actually said.
    """
    raw = normalize_whitespace(strip_html(line))
    working = _expand_vulgar_fractions(raw)

    quantity = parse_quantity(working)
    if quantity is not None:
        working = _QTY_RE.sub("", working, count=1)

    unit: str | None = None
    unit_match = _UNIT_RE.match(working)
    if unit_match:
        # A bare "l"/"c"/"t" is far more often a word than a unit; only accept
        # single-letter units when a quantity preceded them.
        candidate = unit_match.group("unit")
        if len(candidate) > 1 or quantity is not None:
            unit = _UNIT_LOOKUP[candidate.lower()]
            working = working[unit_match.end():]

    name = canonical_ingredient_name(working)
    return {
        "raw_text": raw,
        "quantity": quantity,
        "unit": unit,
        "name": name,
    }


def parse_iso_duration_minutes(value: str | None) -> int | None:
    """schema.org durations are ISO 8601: 'PT1H30M' -> 90."""
    if not value:
        return None
    match = _ISO_DURATION_RE.match(value.strip())
    if not match:
        return None
    parts = {k: float(v) for k, v in match.groupdict(default="0").items()}
    total = (
        parts["days"] * 24 * 60
        + parts["hours"] * 60
        + parts["minutes"]
        + parts["seconds"] / 60
    )
    return int(round(total)) or None


def slugify(text: str, max_length: int = 60) -> str:
    ascii_text = (
        unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    )
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug[:max_length].strip("-") or "recipe"
