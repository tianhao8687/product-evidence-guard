from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import math
import re
from typing import Any

from .field_registry import REGISTRY, field_definition, unit_pattern, unit_rule


@dataclass(frozen=True, slots=True)
class NormalizedValue:
    value: Any
    unit: str | None
    notes: tuple[str, ...] = ()


_NUMBER = r"[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?"
VALUE_SEMANTICS_REVISION = 8


UNIT_RULES = {
    family.name: family.units
    for family in REGISTRY.unit_families.values()
}
# Compatibility view for callers that only need multiplicative factors.
UNIT_FACTORS: dict[str, dict[str, Decimal]] = {
    name: {alias: rule.scale for alias, rule in rules.items()}
    for name, rules in UNIT_RULES.items()
}
BASE_UNITS = {
    family.name: family.base_unit
    for family in REGISTRY.unit_families.values()
}


def _clean_decimal(value: Decimal) -> int | float:
    quantized = value.normalize()
    if quantized == quantized.to_integral_value():
        return int(quantized)
    return float(quantized)


def normalize_text(value: str) -> str:
    compact = re.sub(r"\s+", " ", value.strip()).casefold()
    compact = compact.replace("，", ",").replace("：", ":")
    return compact


def normalize_fact_text(value: str) -> str:
    """Fold prose, not measurement symbols (including unfamiliar units).

    Used for values AND evidence identities. Protect the whole unit expression
    following a number, so MB/s, mW, MW, mΩ and MΩ remain distinct without a
    specialist field whitelist. Cosmetic whitespace is still interchangeable.
    No conversion is claimed for an opaque symbol.
    """
    text = re.sub(r"\s+", " ", value.strip()).replace("，", ",").replace("：", ":")
    atom = r"[A-Za-zµμΩω°℃℉%][A-Za-zµμΩω°℃℉%²³0-9]*"
    pattern = rf"(?<![A-Za-z0-9_])(?P<number>{_NUMBER})(?P<gap>\s*)(?P<unit>{atom}(?:\s*[/·⋅]\s*{atom})*)"
    parts, end = [], 0
    for match in re.finditer(pattern, text):
        parts.extend((text[end:match.start()].casefold(), match["number"].casefold(), match["gap"],
                      re.sub(r"\s+", "", match["unit"])))
        end = match.end()
    parts.append(text[end:].casefold())
    return "".join(parts)


def _numeric_text(raw: str) -> str | None:
    # PDF/OCR typography must not turn a negative value into a positive one.
    raw = raw.translate(str.maketrans({"−": "-", "﹣": "-", "－": "-", "＋": "+", "～": "~"}))
    # Bound numeric expansion before Decimal/int conversion; preserve extreme
    # or malformed values as reviewable text, never produce Infinity or huge ints.
    for exponent in re.findall(r"(?<=\d)[eE]([-+]?\d+)", raw):
        if len(exponent.lstrip("+-")) > 3 or abs(int(exponent)) > 100:
            return None
    # Never start matching inside a comma-separated number (1,000g -> 0g).
    for token in re.findall(r"\d[\d,]*,\d[\d,]*(?:\.\d+)?", raw):
        if not re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", token):
            return None
        raw = raw.replace(token, token.replace(",", ""))
    return raw


_BOUND_PREFIX = {
    "不小于": "≥", "不大于": "≤", "不得超过": "≤", "不能超过": "≤",
    "no more than": "≤", "not more than": "≤", "no less than": "≥", "not less than": "≥",
    "at least": "≥", "at most": "≤", "less than": "<", "greater than": ">", "up to": "≤",
    "不超过": "≤", "不高于": "≤", "至多": "≤", "最多": "≤",
    "不少于": "≥", "不低于": "≥", "至少": "≥",
    "小于": "<", "低于": "<", "大于": ">", "高于": ">",
}
_BOUND_SUFFIX = {"以下": "≤", "以内": "≤", "以上": "≥"}


def measurement_context_consumed(raw: str, spans: list[tuple[int, int]], family: str) -> bool:
    """Every non-formatting token must be accounted for by the parser.

    Unknown words can change a value just as much as unknown numbers do.
    Labels and table conditions are bound separately, never discarded here.
    """
    for _, end in spans:
        if re.match(r"\s*(?:(?:/|per\b|每|[·⋅])\s*[A-Za-z\u3400-\u9fff]|[²³^])", raw[end:], re.I):
            return False
    remainder = raw
    for start, end in reversed(spans):
        remainder = remainder[:start] + " " + remainder[end:]
    if family == "voltage":
        remainder = re.sub(rf"~?\s*{_NUMBER}(?:\s*[-~]\s*{_NUMBER})?\s*Hz\b", "", remainder, flags=re.I)
    if family == "length":
        remainder = re.sub(r"[(（]\s*L\s*[x×*]\s*W(?:\s*[x×*]\s*H)?\s*[)）]", "", remainder, flags=re.I)
    return bool(re.fullmatch(r"[\s()（）\[\]【】,，;；:：.。]*", remainder))


def normalize_number_with_unit(raw: str, family: str) -> NormalizedValue | None:
    raw = _numeric_text(raw)
    if raw is None:
        return None
    rules = UNIT_RULES.get(family)
    if rules is None:
        return None
    units = unit_pattern(family)
    raw = raw.strip()
    for word, operator in _BOUND_PREFIX.items():
        raw = re.sub("^" + re.escape(word) + r"\s*(?=[+\-]?(?:\d|\.\d))", operator, raw, flags=re.I)
    for word, operator in _BOUND_SUFFIX.items():
        raw = re.sub(rf"({_NUMBER}\s*(?:{units}))\s*{word}", operator + r"\1", raw, flags=re.I)
    # A tolerance may share its unit: 300±5g, or use mixed units: 0.3kg±5g.
    tolerance_pattern = re.compile(
        rf"(?<![A-Za-z0-9_.,])(?P<center>{_NUMBER})\s*(?P<unit>{units})?\s*"
        rf"(?:[(（]\s*)?(?:±|\+/-)\s*(?P<delta>{_NUMBER})\s*(?P<delta_unit>{units})?(?![A-Za-z0-9_.%])\s*[)）]?",
        re.I,
    )
    tolerance = tolerance_pattern.search(raw)
    if tolerance:
        center_unit = tolerance["unit"] or tolerance["delta_unit"]
        if not center_unit or not measurement_context_consumed(raw, [tolerance.span()], family):
            return None
        if not tolerance["delta_unit"] and re.match(r"\s*[A-Za-z]", raw[tolerance.end():]):
            return None
        center_rule = unit_rule(family, center_unit)
        delta_rule = unit_rule(family, tolerance["delta_unit"] or center_unit)
        if center_rule is None or delta_rule is None:
            return None
        center = Decimal(tolerance["center"]) * center_rule.scale + center_rule.offset
        delta = Decimal(tolerance["delta"]) * delta_rule.scale
        if delta < 0 or "%" in raw[tolerance.end():]:
            return None
        return NormalizedValue(f"{_clean_decimal(center)}±{_clean_decimal(delta)}", BASE_UNITS[family], ("qualifier_preserved",))
    range_pattern = re.compile(
        rf"(?<![A-Za-z0-9_.,])(?P<start>{_NUMBER})\s*"
        rf"(?P<start_unit>{units})?\s*"
        rf"(?:-|–|—|~|to|至|到)\s*"
        rf"(?P<end>{_NUMBER})\s*"
        rf"(?P<end_unit>{units})" + (r"(?:\s*(?:ac|dc))?" if family in {"voltage", "current"} else "") + r"(?![A-Za-z])",
        re.IGNORECASE,
    )
    range_match = range_pattern.search(raw)
    if range_match:
        all_ranges = list(range_pattern.finditer(raw))
        if not measurement_context_consumed(raw, [m.span() for m in all_ranges], family):
            return None
        if any(unit_rule(family, m["start_unit"] or m["end_unit"]) is None
               or unit_rule(family, m["end_unit"]) is None for m in all_ranges):
            return None
        converted_ranges = [
            [Decimal(m["start"]) * unit_rule(family, m["start_unit"] or m["end_unit"]).scale
             + unit_rule(family, m["start_unit"] or m["end_unit"]).offset,
             Decimal(m["end"]) * unit_rule(family, m["end_unit"]).scale + unit_rule(family, m["end_unit"]).offset]
            for m in all_ranges
        ]
        # Use the same precision as cross-document comparisons. A fixed
        # 1e-6 A threshold can erase an entire microamp from a repeated range.
        ranges = [[_clean_decimal(number) for number in pair] for pair in converted_ranges]
        if any(not values_equal(ranges[0], pair) for pair in ranges[1:]):
            return None
        if re.search(r"[≤≥<>±≈]|约|\+/-", raw):
            return None
        return NormalizedValue(ranges[0], BASE_UNITS[family], ("range_preserved",))

    pattern = re.compile(
        rf"(?<![A-Za-z0-9_.,])(?P<number>{_NUMBER})\s*(?P<unit>{units})"
        + (r"(?:\s*(?:ac|dc))?" if family in {"voltage", "current"} else "") + r"(?![A-Za-z])",
        re.IGNORECASE,
    )
    match = pattern.search(raw)
    if not match:
        return None
    try:
        number = Decimal(match.group("number"))
    except InvalidOperation:
        return None
    unit = match.group("unit")
    rule = unit_rule(family, unit)
    if rule is None:
        return None
    normalized = number * rule.scale + rule.offset
    prefix = raw[:match.start()]
    qualifier = re.search(r"(<=|>=|≤|≥|<|>|大?约(?:为)?|≈|~|about|approx(?:imately)?\.?)\s*$", prefix, re.I)
    context_start = qualifier.start() if qualifier else match.start()
    if not measurement_context_consumed(raw, [(context_start, match.end())], family):
        return None
    if len(list(pattern.finditer(raw))) > 1:
        return None  # alternatives must not silently become the first value
    if qualifier:
        operator = {"<=": "≤", ">=": "≥"}.get(qualifier[1], qualifier[1])
        if operator not in {"≤", "≥", "<", ">"}:
            operator = "≈"
        return NormalizedValue(f"{operator}{_clean_decimal(normalized)}", BASE_UNITS[family], ("qualifier_preserved",))
    return NormalizedValue(_clean_decimal(normalized), BASE_UNITS[family])


def normalize_count(raw: str) -> NormalizedValue | None:
    raw = _numeric_text(raw)
    if raw is None:
        return None
    match = re.fullmatch(rf"(?P<number>{_NUMBER})\s*(?:个|件|只|套|pcs?|pieces?|pack)?", raw.strip(), re.IGNORECASE)
    if not match:
        return None
    try:
        value = Decimal(match.group("number"))
    except InvalidOperation:
        return None
    if value != value.to_integral_value():
        return None
    return NormalizedValue(int(value), "count")


def normalize_dimensions(raw: str) -> NormalizedValue | None:
    raw = _numeric_text(raw)
    if raw is None or re.search(r"[≤≥<>±≈]|约", raw):
        return None  # preserve unsupported dimensional constraints as text
    pattern = re.compile(
        rf"(?P<a>{_NUMBER})\s*[x×*]\s*(?P<b>{_NUMBER})(?:\s*[x×*]\s*(?P<c>{_NUMBER}))?\s*"
        rf"(?P<unit>{unit_pattern('length')})(?![A-Za-z])",
        re.IGNORECASE,
    )
    match = pattern.search(raw)
    if not match:
        return None
    matches = list(pattern.finditer(raw))
    if not measurement_context_consumed(raw, [item.span() for item in matches], "length"):
        return None
    rule = unit_rule("length", match.group("unit"))
    if rule is None:
        return None
    values: list[int | float] = []
    for key in ("a", "b", "c"):
        text = match.group(key)
        if text is None:
            continue
        values.append(_clean_decimal(Decimal(text) * rule.scale + rule.offset))
    for alternative in matches[1:]:
        other_rule = unit_rule("length", alternative["unit"])
        if other_rule is None:
            return None
        other = [_clean_decimal(Decimal(alternative[key]) * other_rule.scale + other_rule.offset)
                 for key in ("a", "b", "c") if alternative[key] is not None]
        if not values_equal(values, other):
            return None
    return NormalizedValue(values, "mm", ("dimension_order_preserved",))


def normalize_value(field: str, raw: str) -> NormalizedValue:
    definition = field_definition(field)
    if field in {"sku", "model"}:
        # These are identifiers, not physical measurements; display still uses
        # the original label while the established case-insensitive key stays stable.
        return NormalizedValue(normalize_text(raw), None)
    if field.startswith("custom_"):
        text = normalize_fact_text(raw)
        # Spacing is cosmetic; unfamiliar units are retained, never converted.
        text = re.sub(r"(?<=\d)\s+(?=[A-Za-zµμΩω%°\u3400-\u9fff])", "", text)
        # Native text and OCR often differ only around a range/tolerance sign.
        # Preserve the operator, bounds, units and trailing conditions verbatim;
        # do not interpret a hyphen as a range or infer compatible expressions.
        text = re.sub(r"\s*([~±])\s*(?=[+\-]?(?:\d|\.\d))", r"\1", text)
        # Calendar periods are not fixed numbers of seconds. Only exact,
        # whole-year/month expressions are interchangeable here.
        period = re.fullmatch(r"(\d+)\s*(年|years?|个月|月|months?)", text, re.I)
        if period:
            months = int(period[1]) * (12 if period[2].lower() in {"年", "year", "years"} else 1)
            text = f"{months // 12}年" if months % 12 == 0 else f"{months}个月"
        return NormalizedValue(text, None)
    if field == "color":
        text = normalize_text(raw)
        colors = {"black": "黑色", "white": "白色", "red": "红色", "blue": "蓝色",
                  "green": "绿色", "yellow": "黄色", "orange": "橙色", "grey": "灰色", "gray": "灰色"}
        return NormalizedValue(colors.get(text, text), None)
    # Compatibility for complete labeled measurements (e.g. NET WT 8oz).
    # Only the registered field's own leading label is structural metadata.
    value_text = raw
    if definition and definition.value_type != "text":
        aliases = "|".join(re.escape(a) for a in sorted(definition.aliases, key=len, reverse=True))
        labeled = re.fullmatch(rf"\s*(?:{aliases})(?:\s*[:：=]\s*|\s+)(.+)", raw, re.I | re.S)
        if labeled:
            value_text = labeled[1]
    if field == "capacity":
        return (
            normalize_number_with_unit(value_text, "capacity_charge")
            or normalize_number_with_unit(value_text, "capacity_volume")
            or NormalizedValue(normalize_fact_text(raw), None, ("unparsed_capacity",))
        )
    if definition and definition.value_type == "dimensions":
        return normalize_dimensions(value_text) or NormalizedValue(normalize_fact_text(raw), None, ("unparsed_dimensions",))
    if definition and definition.value_type == "count":
        return normalize_count(value_text) or NormalizedValue(normalize_fact_text(raw), None, ("unparsed_count",))
    family = definition.unit_family if definition else None
    if family:
        return normalize_number_with_unit(value_text, family) or NormalizedValue(normalize_fact_text(raw), None, ("unparsed_unit",))
    return NormalizedValue(normalize_fact_text(raw), None)


def invalid_fact_value(field: str, raw: str, value: Any) -> bool:
    """Reject missing/physically impossible values, not unusual valid specs."""
    if normalize_text(raw) in {"待定", "待确认", "待补充", "未知", "未提供", "tbd", "tbc", "n/a", "-", "--", "暂无"}:
        return True
    spec = field_definition(field)
    nonnegative = field == "quantity" or bool(spec and spec.unit_family in {
        "mass", "length", "capacity_volume", "capacity_charge", "duration", "power"})
    values = value if isinstance(value, list) else [value]
    if spec and spec.value_type != "dimensions" and isinstance(value, list) and len(value) == 2:
        is_range = re.search(r"\d(?:\s*[A-Za-z°℃℉]+)?\s*(?:[-~–—]|to|至|到)\s*[+\-]?\d", _numeric_text(raw) or "", re.I)
        if is_range and all(isinstance(v, (int, float)) for v in value) and value[0] > value[1]:
            return True  # an inverted measurement range cannot be silently approved
    return nonnegative and any(isinstance(v, (int, float)) and v < 0 for v in values)


def value_review_reason(field: str, raw: str, value: Any, unit: str | None,
                        notes: list[str] | tuple[str, ...] = ()) -> str | None:
    """The same value contract for extracted, edited and reloaded facts."""
    if not raw.strip() or invalid_fact_value(field, raw, value):
        return "invalid_value"
    spec = field_definition(field)
    if (any(note.startswith("unparsed_") for note in notes)
            or (spec and spec.value_type != "text" and unit is None)):
        return "unclear_value"
    return None


def values_equal(a: Any, b: Any, tolerance: float = 1e-9) -> bool:
    """Computational rounding tolerance, never a product's allowed deviation.

    A blanket 1e-6 in base units merged distinct sub-microamp measurements.
    Reuse this comparison for graph, user decisions and content validation.
    """
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isfinite(a) and math.isfinite(b) and math.isclose(a, b, rel_tol=1e-12, abs_tol=tolerance)
    if isinstance(a, list) or isinstance(b, list):
        return (isinstance(a, list) and isinstance(b, list) and len(a) == len(b)
                and all(values_equal(left, right, tolerance) for left, right in zip(a, b)))
    if isinstance(a, dict) and isinstance(b, dict) and a.keys() == b.keys() == {"alternatives"}:
        return values_equal(a["alternatives"], b["alternatives"], tolerance)
    return a == b


def qualified_values_compatible(a: Any, b: Any) -> bool:
    """Detect non-contradictory bounds without claiming exact equivalence."""
    def bounds(value: Any) -> tuple[Decimal, Decimal, Decimal | None] | None:
        # Each supported expression excludes at most one endpoint. Decimal
        # keeps a tolerance such as 0.3±0.1 from rounding across a strict limit.
        if type(value) in (int, float) and math.isfinite(value):
            number = Decimal(str(value))
            return number, number, None
        text = str(value)
        match = re.fullmatch(rf"([≤≥<>≈])({_NUMBER})", text)
        if match:
            op, number = match[1], Decimal(match[2])
            if op == "≈":
                return None  # no invented tolerance for 'approximately'
            if op in {"≤", "<"}:
                return Decimal("-Infinity"), number, number if op == "<" else None
            return number, Decimal("Infinity"), number if op == ">" else None
        match = re.fullmatch(rf"({_NUMBER})±({_NUMBER})", text)
        if match:
            center, delta = Decimal(match[1]), Decimal(match[2])
            return center - delta, center + delta, None
        return None
    left, right = bounds(a), bounds(b)
    if not left or not right:
        return False
    lower, upper = max(left[0], right[0]), min(left[1], right[1])
    return lower < upper or (lower == upper and lower not in (left[2], right[2]))
