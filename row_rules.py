"""
row_rules.py — problems nobody wrote a rule for, proposed by Claude and tested by code.

Column rules catch a bad value in one column. They can't catch a check-out before its check-in,
a total that isn't quantity times price, or one email with two customer names. Claude reads a
summary of the file and proposes rules like these, plus believable limits for numbers that have
none (an age of 212). It only proposes. The code tests every proposal against every row and keeps
the ones most rows follow but some break, so each suggestion arrives with the rows that break it.
The person picks which to keep, and the agent's check_row_rules tool flags the rows that break them.
Nothing here changes a value: a broken rule doesn't say which of the values is wrong.
"""
from __future__ import annotations

import json
import math
import operator
from collections import Counter

import pandas as pd

from schema import DataSchema, RowRule
from tools import _try_coerce

MAX_SUGGESTIONS = 6
MAX_BREAK_SHARE = 0.2  # a rule more than this share of rows break is more likely wrong than the data
MIN_CHECKED = 5        # rows with readable values needed before a rule's test means anything
SAMPLE_ROWS = 25
EXAMPLES = 3
MAX_PARTS = 4
KINDS = ("compare", "sum", "product", "one_value_per", "range")

OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "=": operator.eq, "!=": operator.ne}
OP_WORDS = {
    "date": {"<": "before", "<=": "on or before", ">": "after", ">=": "on or after",
             "=": "the same as", "!=": "different from"},
    "number": {"<": "less than", "<=": "at most", ">": "more than", ">=": "at least",
               "=": "equal to", "!=": "different from"},
}


# ── Reading values ──

def _kind(schema: DataSchema, column: str) -> str:
    dtype = schema.columns[column].dtype
    return "date" if dtype == "date" else "number" if dtype in ("int", "float") else "text"


def _read(value, kind: str, date_format: str | None = None):
    """A value ready to compare, or None when it's blank or can't be read as its column's type.

    Values the column checks already flag are left to them: a rule only judges readable values."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    if kind == "date":
        if isinstance(value, pd.Timestamp):
            return value
        return _try_coerce(value, "date", date_format)
    if kind == "number":
        number = _try_coerce(value, "float")
        return number if number is not None and math.isfinite(number) else None
    text = str(value).strip()
    return text.casefold() if text else None


def _show(value) -> str:
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, float):
        return f"{value:.2f}".rstrip("0").rstrip(".") if value != int(value) else str(int(value))
    return str(value)


def _close(a: float, b: float) -> bool:
    """Equal give or take rounding: a cent, or a tenth of a percent on big numbers."""
    return abs(a - b) <= 0.01 + 0.001 * abs(b)


def _values(df: pd.DataFrame, schema: DataSchema, column: str, kind: str | None = None) -> list:
    kind = kind or _kind(schema, column)
    date_format = schema.columns[column].date_format
    return [_read(v, kind, date_format) for v in df[column]]


# ── Testing a rule ──

def check(df: pd.DataFrame, rule: RowRule, schema: DataSchema) -> tuple[int, list[tuple[int, str]]]:
    """(rows the rule could be checked on, [(row_index, issue)] for each row that breaks it)."""
    index = list(df.index)
    breaks: list[tuple[int, str]] = []
    checked = 0

    if rule.kind == "compare":
        kind = _kind(schema, rule.column)
        words = OP_WORDS[kind][rule.op]

        def test(a, b) -> bool:
            if kind == "number" and rule.op in ("=", "!="):
                return _close(a, b) == (rule.op == "=")
            return OPS[rule.op](a, b)

        for i, a, b in zip(index, _values(df, schema, rule.column), _values(df, schema, rule.other)):
            if a is None or b is None:
                continue
            checked += 1
            if not test(a, b):
                breaks.append((int(i), f"{rule.column} {_show(a)} is not {words} {rule.other} {_show(b)}"))

    elif rule.kind in ("sum", "product"):
        sign = " + " if rule.kind == "sum" else " × "
        parts = [_values(df, schema, p) for p in rule.parts]
        for row, (i, actual) in enumerate(zip(index, _values(df, schema, rule.column))):
            values = [p[row] for p in parts]
            if actual is None or any(v is None for v in values):
                continue
            checked += 1
            expected = sum(values) if rule.kind == "sum" else math.prod(values)
            if not _close(actual, expected):
                breaks.append((int(i), f"{rule.column} is {_show(actual)}, but {sign.join(rule.parts)} "
                                       f"is {_show(float(expected))}"))

    elif rule.kind == "one_value_per":
        shown = [str(v).strip() for v in df[rule.column]]
        groups: dict[str, list[tuple[int, str, str]]] = {}
        for i, key, value, text, key_text in zip(index, _values(df, schema, rule.other, "text"),
                                                 _values(df, schema, rule.column, "text"), shown,
                                                 [str(v).strip() for v in df[rule.other]]):
            if key is None or value is None:
                continue
            checked += 1
            groups.setdefault(key, []).append((int(i), value, text, key_text))
        for rows in groups.values():
            counts = Counter(value for _, value, _, _ in rows)
            if len(counts) < 2:
                continue
            (top, top_count), (_, second_count) = counts.most_common(2)
            usual = next(text for _, value, text, _ in rows if value == top) if top_count > second_count else None
            for i, value, text, key_text in rows:
                if usual is None:
                    breaks.append((i, f"{rule.column} '{text}' doesn't match other rows with "
                                      f"{rule.other} '{key_text}'"))
                elif value != top:
                    breaks.append((i, f"{rule.column} '{text}' differs from '{usual}' on other rows with "
                                      f"{rule.other} '{key_text}'"))
        breaks.sort()

    return checked, breaks


def check_range(df: pd.DataFrame, schema: DataSchema, column: str,
                low: float | None, high: float | None) -> tuple[int, list[tuple[int, str]]]:
    """The same test for a proposed limit on a number column, which becomes the column's min and max."""
    breaks, checked = [], 0
    for i, value in zip(df.index, _values(df, schema, column, "number")):
        if value is None:
            continue
        checked += 1
        if low is not None and value < low:
            breaks.append((int(i), f"{column} {_show(value)} is below {_show(float(low))}"))
        elif high is not None and value > high:
            breaks.append((int(i), f"{column} {_show(value)} is above {_show(float(high))}"))
    return checked, breaks


# ── Checking Claude's proposals ──

def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def to_rule(proposal: dict, schema: DataSchema) -> RowRule | None:
    """The proposal as a rule the code can test, or None if it names a missing column or doesn't fit the types."""
    kind, column = proposal.get("kind"), proposal.get("column")
    if kind not in ("compare", "sum", "product", "one_value_per") or column not in schema.columns:
        return None
    description = str(proposal.get("description") or "").strip()[:200]
    other = proposal.get("other")

    if kind == "compare":
        if other not in schema.columns or other == column or proposal.get("op") not in OPS:
            return None
        kind_a, kind_b = _kind(schema, column), _kind(schema, other)
        if kind_a != kind_b or kind_a == "text":
            return None
        return RowRule(kind=kind, column=column, op=proposal["op"], other=other,
                       description=description or f"{column} is {OP_WORDS[kind_a][proposal['op']]} {other}")

    if kind in ("sum", "product"):
        parts = proposal.get("parts")
        if not isinstance(parts, list) or not 2 <= len(parts) <= MAX_PARTS or len(set(parts)) != len(parts):
            return None
        if column in parts or any(p not in schema.columns for p in parts):
            return None
        if any(_kind(schema, c) != "number" for c in [column, *parts]):
            return None
        sign = " + " if kind == "sum" else " × "
        return RowRule(kind=kind, column=column, parts=parts,
                       description=description or f"{column} equals {sign.join(parts)}")

    if other not in schema.columns or other == column:
        return None
    return RowRule(kind=kind, column=column, other=other,
                   description=description or f"Each {other} has one {column}")


def test_proposals(df: pd.DataFrame, schema: DataSchema, proposals: list[dict]) -> list[dict]:
    """The proposals that hold for most rows but not all, each with how many rows break it and examples.

    A range becomes a column patch (min_value and max_value); every other kind is a row rule."""
    existing = {json.dumps(r.model_dump(), sort_keys=True) for r in schema.row_rules}
    seen: set[str] = set()
    suggestions = []
    for proposal in proposals:
        if len(suggestions) >= MAX_SUGGESTIONS:
            break
        if not isinstance(proposal, dict):
            continue
        why = str(proposal.get("why") or "").strip()[:300]

        if proposal.get("kind") == "range":
            column = proposal.get("column")
            low, high = _number(proposal.get("min")), _number(proposal.get("max"))
            if column not in schema.columns or _kind(schema, column) != "number" or (low is None and high is None):
                continue
            spec = schema.columns[column]
            if spec.min_value is not None or spec.max_value is not None:
                continue  # it already has limits; changing them is the person's call
            if low is not None and high is not None and low >= high:
                continue
            key = json.dumps(["range", column])
            patch = {k: v for k, v in (("min_value", low), ("max_value", high)) if v is not None}
            description = str(proposal.get("description") or "").strip()[:200] or (
                f"{column} between {_show(low)} and {_show(high)}" if low is not None and high is not None
                else f"{column} at least {_show(low)}" if low is not None else f"{column} at most {_show(high)}")
            checked, breaks = check_range(df, schema, column, low, high)
            entry = {"kind": "range", "column": column, "patch": patch, "rule": None}
        else:
            rule = to_rule(proposal, schema)
            if rule is None:
                continue
            key = json.dumps(rule.model_dump(exclude={"description"}), sort_keys=True)
            if json.dumps(rule.model_dump(), sort_keys=True) in existing:
                continue
            description = rule.description
            checked, breaks = check(df, rule, schema)
            entry = {"kind": rule.kind, "column": rule.column, "patch": None, "rule": rule.model_dump()}

        if key in seen or checked < MIN_CHECKED or not breaks or len(breaks) > checked * MAX_BREAK_SHARE:
            continue
        seen.add(key)
        suggestions.append({
            "id": f"rule{len(suggestions) + 1}",
            **entry,
            "description": description,
            "why": why,
            "checked": checked,
            "breaks": len(breaks),
            "examples": [f"Row {df.index.get_loc(i) + 1}: {issue}" for i, issue in breaks[:EXAMPLES]],
        })
    return suggestions


# ── Asking Claude ──

PROPOSE_TOOL = {
    "name": "propose_rules",
    "description": "Propose rules the column checks can't express. Code tests each one on every row.",
    "input_schema": {
        "type": "object",
        "properties": {
            "rules": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": list(KINDS)},
                        "column": {"type": "string", "description": "The column a broken rule is flagged on."},
                        "op": {"type": "string", "enum": list(OPS), "description": "compare only: column <op> other."},
                        "other": {"type": "string", "description": "compare: the column compared with. "
                                  "one_value_per: the column whose value should decide column's value."},
                        "parts": {"type": "array", "items": {"type": "string"},
                                  "description": "sum or product only: the columns that make up column."},
                        "min": {"type": "number", "description": "range only."},
                        "max": {"type": "number", "description": "range only."},
                        "description": {"type": "string", "description": "The rule in plain words, "
                                        "such as 'Check-out is after check-in'."},
                        "why": {"type": "string", "description": "One short sentence: why this should hold."},
                    },
                    "required": ["kind", "column", "description", "why"],
                },
            },
        },
        "required": ["rules"],
    },
}


def _column_summary(df: pd.DataFrame, schema: DataSchema) -> list[dict]:
    summary = []
    for column, spec in schema.columns.items():
        if column not in df.columns:
            continue
        raw = df[column]
        filled = raw[raw.astype(str).str.strip() != ""].dropna()
        entry = {"column": column, "type": spec.dtype, "blank": int(len(raw) - len(filled)),
                 "distinct": int(filled.nunique())}
        if spec.min_value is not None or spec.max_value is not None:
            entry["limits_already_set"] = [spec.min_value, spec.max_value]
        kind = _kind(schema, column)
        if kind in ("number", "date"):
            values = [v for v in _values(df, schema, column) if v is not None]
            if values:
                values.sort()
                entry.update(min=_show(values[0]), median=_show(values[len(values) // 2]), max=_show(values[-1]))
        entry["common"] = [str(v) for v, _ in Counter(filled.astype(str)).most_common(5)]
        summary.append(entry)
    return summary


def propose_rules(df: pd.DataFrame, schema: DataSchema, api_key: str | None = None) -> list[dict]:
    """One Claude call: rules this file probably follows that its column rules don't cover."""
    from agent import MAX_REPLY_TOKENS, MODEL, claude_client

    sample = df.sample(min(SAMPLE_ROWS, len(df)), random_state=0) if len(df) else df
    prompt = f"""Someone wants to clean this CSV ({len(df):,} rows). Each column already has checks for its
type, blanks, allowed values and any limits shown below. Find problems those checks can't catch.

Columns:
{json.dumps(_column_summary(df, schema), indent=1, default=str)}

Sample rows:
{sample.to_csv(index=False)}
Propose up to 8 rules that data like this should follow in nearly every row:
- compare: one date or number column against another in the same row (check-out after check-in,
  shipped on or after ordered, discount at most price).
- sum or product: a column that should be the sum or product of others (total = quantity × price).
- one_value_per: a column that should have one value for each value of another (one customer_name per
  customer_email, one city per postcode).
- range: believable limits for a number column with none set (an age between 0 and 120, a percentage
  between 0 and 100). Not for IDs, or amounts with no natural limit.

Only propose a rule that the column names and sample rows support. Skip any rule most sample rows break.
Code tests every rule on every row, so propose the rule, not the rows that break it. Write each description
for someone who doesn't read code, using the column names as they appear."""

    response = claude_client(api_key).messages.create(
        model=MODEL,
        max_tokens=MAX_REPLY_TOKENS,
        tools=[PROPOSE_TOOL],
        tool_choice={"type": "tool", "name": "propose_rules"},
        messages=[{"role": "user", "content": prompt}],
    )
    for block in response.content:
        if getattr(block, "type", "") == "tool_use" and block.name == "propose_rules":
            rules = block.input.get("rules", [])
            return rules if isinstance(rules, list) else []
    return []


def suggest_rules(df: pd.DataFrame, schema: DataSchema, api_key: str | None = None) -> list[dict]:
    return test_proposals(df, schema, propose_rules(df, schema, api_key))
