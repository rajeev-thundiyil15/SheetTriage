"""
row_rules.py — problems nobody wrote a rule for, proposed by Claude and tested by code.

Column rules catch a bad value in one column. They can't catch a check-out before its check-in,
a total that isn't quantity times price, or one email with two customer names. An agent finds
rules like these, plus believable limits for numbers that have none (an age of 212): Claude reads
a summary of the file, proposes rules, has the code test each one on every row, reads the results,
and revises or drops the ones the data shows are wrong before submitting the rest. The code then
tests the submitted rules once more and keeps only those most rows follow but some break, so each
suggestion arrives with the rows that break it. The person picks which to keep, and the cleaning
agent's check_row_rules tool flags the rows that break them.
Nothing here changes a value: a broken rule doesn't say which of the values is wrong.
"""
from __future__ import annotations

import json
import math
import operator
from collections import Counter

import pandas as pd

from schema import DataSchema, RowRule
from tools import _rule_columns, _try_coerce, cell_problems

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


# ── Judging a proposal ──

def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _problem(proposal: dict, schema: DataSchema) -> str:
    """Why a proposal can't be tested, in words Claude can act on."""
    names = [proposal.get("column"), proposal.get("other"), *(proposal.get("parts") or [])]
    missing = [n for n in names if isinstance(n, str) and n and n not in schema.columns]
    if missing:
        return f"no column named {', '.join(repr(m) for m in missing)}"
    kind = proposal.get("kind")
    if kind == "compare":
        return "compare needs op and other, and two date columns or two number columns"
    if kind in ("sum", "product"):
        return f"{kind} needs 2 to {MAX_PARTS} different number columns in parts, and a number column"
    if kind == "one_value_per":
        return "one_value_per needs other, a different column"
    if kind == "range":
        return "range needs a number column, and min below max"
    return f"kind must be one of {', '.join(KINDS)}"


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


def caught_rows(df: pd.DataFrame, schema: DataSchema, columns: list[str], cache: dict | None = None) -> set[int]:
    """Rows where one of these columns already fails a column check. cache holds each column's rows
    between calls on the same file and schema, since every test reads them again."""
    cache = {} if cache is None else cache
    rows: set[int] = set()
    for column in columns:
        if column not in cache:
            spec = schema.columns.get(column)
            cache[column] = set() if spec is None or column not in df.columns else \
                {int(i) for i, value in df[column].items() if cell_problems(value, spec)}
        rows |= cache[column]
    return rows


def evaluate(df: pd.DataFrame, schema: DataSchema, proposal: dict, caught: dict | None = None) -> dict:
    """Tests one proposal on every row: {"problem": ...} if it can't be tested, otherwise what it is,
    the rows checked, the rows that break it, those of them no column check catches ("new"), and the
    verdict on whether it would be offered. caught is caught_rows' cache."""
    if not isinstance(proposal, dict):
        return {"problem": "a rule must be an object"}

    if proposal.get("kind") == "range":
        column = proposal.get("column")
        low, high = _number(proposal.get("min")), _number(proposal.get("max"))
        if column not in schema.columns or _kind(schema, column) != "number" or (low is None and high is None) \
                or (low is not None and high is not None and low >= high):
            return {"problem": _problem(proposal, schema)}
        spec = schema.columns[column]
        if spec.min_value is not None or spec.max_value is not None:
            return {"problem": f"{column} already has limits; changing them is the person's call"}
        description = str(proposal.get("description") or "").strip()[:200] or (
            f"{column} between {_show(low)} and {_show(high)}" if low is not None and high is not None
            else f"{column} at least {_show(low)}" if low is not None else f"{column} at most {_show(high)}")
        checked, breaks = check_range(df, schema, column, low, high)
        columns = [column]
        entry = {"kind": "range", "column": column,
                 "patch": {k: v for k, v in (("min_value", low), ("max_value", high)) if v is not None}, "rule": None}
        key = json.dumps(["range", column])
    else:
        rule = to_rule(proposal, schema)
        if rule is None:
            return {"problem": _problem(proposal, schema)}
        existing = {json.dumps(r.model_dump(), sort_keys=True) for r in schema.row_rules}
        if json.dumps(rule.model_dump(), sort_keys=True) in existing:
            return {"problem": "that rule is already in the schema"}
        description = rule.description
        checked, breaks = check(df, rule, schema)
        columns = _rule_columns(rule)
        entry = {"kind": rule.kind, "column": rule.column, "patch": None, "rule": rule.model_dump()}
        key = json.dumps(rule.model_dump(exclude={"description"}), sort_keys=True)

    explained = caught_rows(df, schema, columns, caught) if breaks else set()
    new = [(row, issue) for row, issue in breaks if row not in explained]

    if checked < MIN_CHECKED:
        verdict = "too few rows have readable values to tell"
    elif not breaks:
        verdict = "no row breaks it, so there's nothing to flag"
    elif len(breaks) > checked * MAX_BREAK_SHARE:
        verdict = f"more than {MAX_BREAK_SHARE:.0%} of rows break it, so it's probably wrong about this data"
    elif not new:
        verdict = "every row that breaks it already fails a column check, so it adds nothing"
    else:
        verdict = "offered"
    return {"entry": entry, "key": key, "description": description, "checked": checked,
            "breaks": breaks, "new": new, "offered": verdict == "offered", "verdict": verdict}


def test_proposals(df: pd.DataFrame, schema: DataSchema, proposals: list[dict]) -> list[dict]:
    """The proposals that hold for most rows but not all, each with how many rows break it and examples.

    A range becomes a column patch (min_value and max_value); every other kind is a row rule.
    Whatever Claude concluded, this is the last word: a rule only reaches the page if it passes here."""
    seen: set[str] = set()
    suggestions = []
    caught: dict = {}
    for proposal in proposals:
        if len(suggestions) >= MAX_SUGGESTIONS:
            break
        result = evaluate(df, schema, proposal, caught)
        if not result.get("offered") or result["key"] in seen:
            continue
        seen.add(result["key"])
        new = result["new"]
        suggestions.append({
            "id": f"rule{len(suggestions) + 1}",
            **result["entry"],
            "description": result["description"],
            "why": str(proposal.get("why") or "").strip()[:300],
            "checked": result["checked"],
            # Only the rows it adds: the others already fail a column check, and the run won't flag them twice.
            "breaks": len(new),
            "already_caught": len(result["breaks"]) - len(new),
            "examples": [f"Row {df.index.get_loc(i) + 1}: {issue}" for i, issue in new[:EXAMPLES]],
        })
    return suggestions


# ── The agent that finds them ──
# Claude proposes rules, tests each on every row with test_rule, looks at the rows that break them
# with look_at_rows, and revises or drops what the results show is wrong about this data, before
# submitting the rules it would keep. Code runs every test; Claude never sees the whole file.

MAX_ROUNDS = 6      # requests to Claude, the last of which has to submit
MAX_TESTS = 24      # test_rule calls in all
LOOK_ROWS = 10      # rows look_at_rows shows at once
TEST_EXAMPLES = 5

RULE_FIELDS = {
    "kind": {"type": "string", "enum": list(KINDS)},
    "column": {"type": "string", "description": "The column a broken rule is flagged on."},
    "op": {"type": "string", "enum": list(OPS), "description": "compare only: column <op> other."},
    "other": {"type": "string", "description": "compare: the column compared with. "
              "one_value_per: the column whose value should decide column's value."},
    "parts": {"type": "array", "items": {"type": "string"},
              "description": "sum or product only: the columns that make up column."},
    "min": {"type": "number", "description": "range only."},
    "max": {"type": "number", "description": "range only."},
    "description": {"type": "string", "description": "The rule in plain words, such as 'Check-out is after check-in'."},
}

AGENT_TOOLS = [
    {
        "name": "test_rule",
        "description": (
            "Test one rule on every row of the file. Returns how many rows could be checked, how many "
            "break it, examples, a pattern among the rows that break it where there is one, and the "
            "verdict: a rule is only offered if some rows break it but no more than 20%. Call it for "
            "several rules at once."),
        "input_schema": {"type": "object", "properties": RULE_FIELDS, "required": ["kind", "column", "description"]},
    },
    {
        "name": "look_at_rows",
        "description": f"Show up to {LOOK_ROWS} whole rows, by row number, to see why they break a rule.",
        "input_schema": {
            "type": "object",
            "properties": {"rows": {"type": "array", "items": {"type": "integer"}, "description": "Row numbers, from 1."}},
            "required": ["rows"],
        },
    },
    {
        "name": "submit_rules",
        "description": (
            f"Finish: the rules to offer the person, at most {MAX_SUGGESTIONS}, each tested with an "
            "'offered' verdict. Submit an empty list if none held up."),
        "input_schema": {
            "type": "object",
            "properties": {
                "rules": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {**RULE_FIELDS, "why": {"type": "string", "description": (
                            "One or two short sentences for the person: why it should hold, and what testing "
                            "changed, such as 'Same-day check-outs are normal here, so it allows those.'")}},
                        "required": ["kind", "column", "description", "why"],
                    },
                },
            },
            "required": ["rules"],
        },
    },
]


def rows_text(n: int) -> str:
    return f"{n:,} row" if n == 1 else f"{n:,} rows"


def _pattern(df: pd.DataFrame, schema: DataSchema, proposal: dict, breaks: list[tuple[int, str]]) -> str | None:
    """Something the rows that break a rule have in common, for Claude to reason about."""
    if not breaks:
        return None
    kind = proposal.get("kind")
    rows = [i for i, _ in breaks]
    if kind == "compare":
        column, other = proposal["column"], proposal["other"]
        value_kind = _kind(schema, column)
        fmt_a, fmt_b = schema.columns[column].date_format, schema.columns[other].date_format
        same = sum(_read(df.at[i, column], value_kind, fmt_a) == _read(df.at[i, other], value_kind, fmt_b) for i in rows)
        if same:
            return f"{same:,} of them have the same value in both columns"
    elif kind == "range":
        values = sorted(v for v in (_read(df.at[i, proposal["column"]], "number") for i in rows) if v is not None)
        if values:
            return f"their values run from {_show(values[0])} to {_show(values[-1])}"
    elif kind == "one_value_per":
        keys = {str(df.at[i, proposal["other"]]).strip().casefold() for i in rows}
        return f"they share {len(keys):,} value(s) of {proposal['other']}"
    elif kind in ("sum", "product"):
        ratios = []
        for i in rows:
            actual = _read(df.at[i, proposal["column"]], "number")
            parts = [_read(df.at[i, p], "number") for p in proposal["parts"]]
            if actual is not None and all(p is not None for p in parts):
                expected = sum(parts) if kind == "sum" else math.prod(parts)
                if expected:
                    ratios.append(round(actual / expected, 2))
        common = Counter(ratios).most_common(1)
        # Only a ratio most of them share says something (a price entered in pence, a total doubled).
        if common and common[0][1] > 1 and common[0][1] * 2 >= len(rows):
            return f"{common[0][1]:,} of them are exactly {_show(float(common[0][0]))} times what the rule expects"
    return None


def _test_for_claude(df: pd.DataFrame, schema: DataSchema, proposal: dict,
                     caught: dict | None = None) -> tuple[dict, str]:
    """The tool result for Claude, and the line the person sees."""
    result = evaluate(df, schema, proposal, caught)
    label = str(proposal.get("description") or proposal.get("kind") or "a rule")[:120]
    if "problem" in result:
        return {"problem": result["problem"]}, f"Couldn't test “{label}”: {result['problem']}."
    breaks, new = result["breaks"], result["new"]
    # Examples and the pattern come from the rows the rule adds, when it adds any: those are what it's for.
    shown = new or breaks
    reply = {
        "rule": result["description"],
        "rows_checked": result["checked"],
        "rows_breaking_it": len(breaks),
        "share": f"{len(breaks) / result['checked']:.1%}" if result["checked"] else "n/a",
        "already_caught_by_column_checks": len(breaks) - len(new),
        "rows_it_adds": len(new),
        "verdict": result["verdict"],
        "examples": [f"Row {df.index.get_loc(i) + 1}: {issue}" for i, issue in shown[:TEST_EXAMPLES]],
    }
    pattern = _pattern(df, schema, proposal, shown)
    if pattern:
        reply["pattern"] = pattern
    line = f"Tested “{result['description']}”: {rows_text(len(breaks))} of {result['checked']:,} break it"
    if len(new) < len(breaks):
        line += f", and the column checks already catch {len(breaks) - len(new):,} of them"
    if pattern:
        line += f"; {pattern}"
    if not result["offered"]:
        line += f". {result['verdict'][0].upper()}{result['verdict'][1:]}"
    return reply, line + "."


def _look_at_rows(df: pd.DataFrame, rows) -> tuple[list[dict], str]:
    rows = rows if isinstance(rows, list) else []
    wanted = [r for r in rows if isinstance(r, int) and 1 <= r <= len(df)][:LOOK_ROWS]
    shown = [{"row": r, **{str(k): str(v)[:80] for k, v in df.iloc[r - 1].items()}} for r in wanted]
    if not wanted:
        return shown, "Looked for rows that aren't in the file."
    return shown, f"Looked closely at row{'s' if len(wanted) > 1 else ''} {', '.join(map(str, wanted))}."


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


def _brief(df: pd.DataFrame, schema: DataSchema) -> str:
    sample = df.sample(min(SAMPLE_ROWS, len(df)), random_state=0) if len(df) else df
    return f"""Someone wants to clean this CSV ({len(df):,} rows). Each column already has checks for its
type, blanks, allowed values and any limits shown below. Find problems those checks can't catch.

Columns:
{json.dumps(_column_summary(df, schema), indent=1, default=str)}

Sample rows:
{sample.to_csv(index=False)}
Rules you can test:
- compare: one date or number column against another in the same row (check-out after check-in,
  shipped on or after ordered, discount at most price).
- sum or product: a column that should be the sum or product of others (total = quantity × price).
- one_value_per: a column that should have one value for each value of another (one customer_name per
  customer_email, one city per postcode).
- range: believable limits for a number column with none set (an age between 0 and 120, a percentage
  between 0 and 100). Not for IDs, or amounts with no natural limit.

How to work:
1. Propose the rules the column names and sample rows suggest, and test them all at once with test_rule.
   Only these four kinds can be tested; don't propose anything else.
2. Read each result. A rule is worth offering when it adds rows (rows_it_adds): rows that break it while
   every cell it reads passes the column checks, and that look like mistakes. Rows the column checks
   already catch (a typo in a room type, "TBD" as a price, a placeholder email) will be flagged anyway, and
   a rule over them flags the wrong cell.
   - Many rows break it: your guess about this data is wrong. Drop it, or test a corrected version: the
     other direction, "on or after" when many breaking rows share a value, or a wider range.
   - No row breaks it: drop it, there's nothing to flag.
   - It adds no rows, or the rows it adds look normal: drop it.
   - Use look_at_rows when you can't tell whether the breaking rows are mistakes or normal for this data.
3. Submit the rules that held up with submit_rules, saying in why what the testing changed, if anything.
You have {MAX_ROUNDS - 1} rounds of tool calls before you must submit. Before each round, say in one short
sentence what you're doing, for the person watching. Write descriptions for someone who doesn't read code,
using the column names as they appear."""


def find_rules(df: pd.DataFrame, schema: DataSchema, on_step=None, api_key: str | None = None) -> list[dict]:
    """The agent loop. Returns the rules Claude submitted; test_proposals still decides what's offered.
    on_step gets one plain sentence per thing it does, for the page to show as it happens."""
    from agent import MAX_REPLY_TOKENS, MODEL, claude_client, plain_text

    say = on_step or (lambda text: None)
    client = claude_client(api_key)
    messages = [{"role": "user", "content": _brief(df, schema)}]
    tests = 0
    caught: dict = {}

    for round_number in range(1, MAX_ROUNDS + 1):
        last = round_number == MAX_ROUNDS
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_REPLY_TOKENS,
            tools=AGENT_TOOLS,
            tool_choice={"type": "tool", "name": "submit_rules"} if last else {"type": "auto"},
            messages=messages,
        )
        results = []
        for block in response.content:
            kind = getattr(block, "type", "")
            if kind == "text" and block.text.strip():
                say(plain_text(block.text)[:240])
            elif kind == "tool_use" and block.name == "submit_rules":
                rules = block.input.get("rules", [])
                rules = rules if isinstance(rules, list) else []
                kept = len(test_proposals(df, schema, rules))
                say(f"Done: {kept} rule{'' if kept == 1 else 's'} held up." if kept
                    else "Done: none of the rules held up, so there's nothing to suggest.")
                return rules
            elif kind == "tool_use" and block.name == "test_rule":
                if tests >= MAX_TESTS:
                    reply = {"problem": f"the limit of {MAX_TESTS} tests is used up; submit now"}
                else:
                    tests += 1
                    reply, line = _test_for_claude(df, schema, block.input, caught)
                    say(line)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(reply, default=str)})
            elif kind == "tool_use":
                shown, line = _look_at_rows(df, block.input.get("rows"))
                say(line)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(shown)})

        messages.append({"role": "assistant", "content": response.content})
        messages.append({"role": "user", "content": results or "Test rules with test_rule, or finish with submit_rules."})
    return []


def suggest_rules(df: pd.DataFrame, schema: DataSchema, api_key: str | None = None) -> list[dict]:
    return test_proposals(df, schema, find_rules(df, schema, api_key=api_key))
