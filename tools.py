"""
tools.py — pandas operations exposed to Claude as tools.

Design principle: never silently delete data.
- Fixable violations (typos, dtype coercion, date formats) → fix in place.
- Unfixable violations (can't infer correct value) → mark_row_error, keep the row.
- save_with_report writes two files: annotated CSV (_errors column) + report CSV.
"""
from __future__ import annotations

import csv
import re
import json
import threading
from collections.abc import MutableMapping
import pandas as pd
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from schema import DataSchema


NUMERIC_DATE = re.compile(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})(?:\s.*)?$")
YEAR_FIRST_DATE = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:[ T].*)?$")

def _fresh_state() -> dict[str, Any]:
    return {
        "df": None,
        "error_log": [],        # [{row_index, id_value, column, original_value, error}]
        "validated_clean": set(),  # columns confirmed 0 violations as of their last validate_column call
        "rules_checked": False,    # row rules checked since the last change to the data
    }


class _RunState(MutableMapping):
    """The working state of one run: its DataFrame, error log and checked columns.

    Each run happens on its own thread, and each thread sees its own copy, so two runs at
    once never touch each other's data. The tools use it like the plain dict it used to be."""

    def __init__(self) -> None:
        self._local = threading.local()

    def _current(self) -> dict[str, Any]:
        if not hasattr(self._local, "state"):
            self._local.state = _fresh_state()
        return self._local.state

    def __getitem__(self, key: str) -> Any:
        return self._current()[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._current()[key] = value

    def __delitem__(self, key: str) -> None:
        del self._current()[key]

    def __iter__(self):
        return iter(self._current())

    def __len__(self) -> int:
        return len(self._current())


_state = _RunState()


def reset_state() -> None:
    """Forgets this thread's run: its DataFrame, error log and checked columns."""
    _state._local.state = _fresh_state()


def set_dataframe(df: pd.DataFrame) -> None:
    _state["df"] = df.copy()
    _state["error_log"] = []
    _state["validated_clean"] = set()
    _state["rules_checked"] = False


def get_dataframe() -> pd.DataFrame:
    return _state["df"]


def get_error_log() -> list[dict]:
    return list(_state["error_log"])


# ---------------------------------------------------------------------------
# Inspection
# ---------------------------------------------------------------------------

def inspect_data() -> str:
    df: pd.DataFrame = _state["df"]
    info = {
        "shape": {"rows": len(df), "columns": len(df.columns)},
        "columns": list(df.columns),
        "dtypes": {col: str(df[col].dtype) for col in df.columns},
        "null_counts": {col: int(df[col].isna().sum()) for col in df.columns},
        "sample_rows": df.head(5).to_dict(orient="records"),
    }
    return json.dumps(info, indent=2, default=str)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

MAX_GROUPS_SHOWN = 40
MAX_EXAMPLE_ROWS = 5
MAX_GROUPS_CHARS = 3200  # leaves room for the rest of the result under the agent's 4,000


def validate_column(column_name: str, schema: DataSchema) -> str:
    """
    Returns violations grouped by the exact issue text, each with its true count and a
    few example row indices — e.g. one group for "cannot convert 'sixty five' to float"
    covering 40 rows, instead of 40 near-identical entries.

    The agent only sees the first 4,000 characters of a result, so the output is kept
    under that whatever the file size: full row lists on a 30,000-row file once pushed
    smaller groups past the cut-off, and the agent never saw them. Rows are marked on
    the server by mark_remaining_violations, so the agent never needs the full list.
    """
    df: pd.DataFrame = _state["df"]

    if column_name not in df.columns:
        return json.dumps({"error": f"Column '{column_name}' not in DataFrame"})
    if column_name not in schema.columns:
        return json.dumps({"error": f"Column '{column_name}' not in schema"})

    flat = _find_violations(column_name, schema)

    if not flat:
        _state["validated_clean"].add(column_name)
        return json.dumps({"column": column_name, "total_violations": 0, "groups": []})

    _state["validated_clean"].discard(column_name)

    groups: dict[str, dict] = {}
    for row_idx, issue in flat:
        g = groups.setdefault(issue, {"issue": issue, "count": 0, "example_rows": []})
        g["count"] += 1
        if len(g["example_rows"]) < MAX_EXAMPLE_ROWS:
            g["example_rows"].append(row_idx)

    group_list = sorted(groups.values(), key=lambda g: -g["count"])

    shown: list[dict] = []
    size = 0
    for g in group_list[:MAX_GROUPS_SHOWN]:
        g_size = len(json.dumps(g)) + 2
        if shown and size + g_size > MAX_GROUPS_CHARS:
            break
        shown.append(g)
        size += g_size

    result = {
        "column": column_name,
        "total_violations": len(flat),
        "distinct_issue_groups": len(group_list),
        "groups": shown,
    }
    if len(shown) < len(group_list):
        result["note"] = (
            f"Showing the {len(shown)} most common of {len(group_list)} distinct issue "
            "groups. After fixing or marking these, call validate_column again on this column — "
            "already-handled rows are skipped automatically, so the next-most-common remaining "
            "groups will surface."
        )

    return json.dumps(result)


# ---------------------------------------------------------------------------
# Marking — preferred over dropping for unfixable violations
# ---------------------------------------------------------------------------

def mark_row_error(row_index: int, column_name: str, issue: str, id_column: str = "") -> str:
    """
    Records a violation on a row without removing it.
    - Appends to the row's _errors cell so the human can see it in the output CSV.
    - Logs the violation for the report CSV.
    Use this whenever a violation cannot be safely auto-corrected.
    """
    df: pd.DataFrame = _state["df"]

    if row_index not in df.index:
        return json.dumps({"error": f"Row index {row_index} not in DataFrame"})

    # Ensure _errors column exists
    if "_errors" not in df.columns:
        df["_errors"] = ""

    # Append to the row's error string
    current = str(df.at[row_index, "_errors"]) if df.at[row_index, "_errors"] else ""
    df.at[row_index, "_errors"] = (current + "; " + issue).lstrip("; ")

    # Capture the original (current) value for the report
    if column_name not in df.columns:
        original_value = "(unknown)"
    elif pd.isna(df.at[row_index, column_name]):
        original_value = "(blank)"
    else:
        original_value = str(df.at[row_index, column_name])

    # Resolve a human-readable row identifier
    id_val = _resolve_id(df, row_index, id_column)

    _state["error_log"].append({
        "row_index": row_index,
        "row_id": id_val,
        "column": column_name,
        "original_value": original_value,
        "error": issue,
    })

    return json.dumps({
        "marked_row": row_index,
        "row_id": id_val,
        "column": column_name,
        "issue": issue,
        "note": "Row kept in dataset — flagged in _errors column and report.",
    })


# ---------------------------------------------------------------------------
# Bulk marking — use this for large files instead of mark_row_error N times
# ---------------------------------------------------------------------------

def bulk_mark_errors(violations: list[dict]) -> str:
    """
    Mark multiple rows in one call.
    violations: list of {row_index, column_name, issue, id_column (optional)}
    """
    marked, errors = 0, []
    for v in violations:
        try:
            outcome = json.loads(mark_row_error(
                int(v["row_index"]),
                v["column_name"],
                v["issue"],
                v.get("id_column", ""),
            ))
            if "error" in outcome:
                errors.append(outcome["error"])
            else:
                marked += 1
        except Exception as exc:
            errors.append(str(exc))
    result = {"marked": marked}
    if errors:
        result["errors"] = errors[:5]
    return json.dumps(result)


def mark_remaining_violations(column_name: str, schema: DataSchema, only_issue: str = "", id_column: str = "") -> str:
    """
    Marks every row that still violates the schema in this column, working the rows out
    here rather than asking Claude to list them. A tool call can't hold thousands of row
    indices, so this is what keeps large files saveable.
    only_issue limits marking to one validate_column group, matched on its exact 'issue' text.
    """
    df: pd.DataFrame = _state["df"]

    if column_name not in df.columns:
        return json.dumps({"error": f"Column '{column_name}' not in DataFrame"})
    if column_name not in schema.columns:
        return json.dumps({"error": f"Column '{column_name}' not in schema"})

    flat = _find_violations(column_name, schema)
    if only_issue:
        flat = [(row, issue) for row, issue in flat if issue == only_issue]

    for row_index, issue in flat:
        mark_row_error(row_index, column_name, issue, id_column)

    return json.dumps({"column": column_name, "marked": len(flat), "rows": len({row for row, _ in flat})})


# ---------------------------------------------------------------------------
# Fixes (for violations that CAN be auto-corrected)
# ---------------------------------------------------------------------------

def fix_dtype(column_name: str, target_dtype: str, date_format: str | None = None) -> str:
    """
    Coerce a column to the target dtype. Values that fail keep their original text, so
    validate_column still reports them and the report shows what the user actually had.
    """
    df: pd.DataFrame = _state["df"]
    original = df[column_name].copy()
    _state["validated_clean"].discard(column_name)
    _state["rules_checked"] = False

    parsed = pd.Series(
        [None if pd.isna(v) else _try_coerce(v, target_dtype, date_format) for v in original],
        index=original.index,
        dtype=object,
    )
    failed_mask = original.notna() & parsed.isna()
    failed = int(failed_mask.sum())
    converted = int(parsed.notna().sum())

    if failed:
        if target_dtype == "date":
            parsed = parsed.map(lambda v: v.strftime("%Y-%m-%d") if isinstance(v, pd.Timestamp) else v)
        df[column_name] = parsed.where(~failed_mask, original.astype(object))
    elif target_dtype == "int":
        df[column_name] = pd.array(parsed.where(parsed.notna(), None).tolist(), dtype="Int64")
    elif target_dtype == "float":
        df[column_name] = pd.to_numeric(parsed)
    elif target_dtype == "date":
        df[column_name] = pd.to_datetime(parsed)
    elif target_dtype == "str":
        df[column_name] = parsed

    return json.dumps({
        "column": column_name,
        "dtype_applied": target_dtype,
        "successfully_converted": converted,
        "failed_to_convert": failed,
        "note": (
            f"{failed} value(s) could not be converted and were left unchanged. "
            "Call validate_column again, then mark_remaining_violations for this column."
        ) if failed else "",
    })


TYPO_SIMILARITY = 0.8  # 'Studnet'/'Student' scores 0.86; 'U.S.'/'USA' 0.57, 'Early Bird'/'General' 0.35


def _is_typo_of(bad: str, good: str) -> bool:
    """True when bad is good with different casing or spacing, or a close misspelling of it."""
    a, b = " ".join(str(bad).casefold().split()), " ".join(str(good).casefold().split())
    return a == b or SequenceMatcher(None, a, b).ratio() >= TYPO_SIMILARITY


def fix_allowed_values(
    column_name: str,
    replacements: dict[str, str],
    allowed_values: list | None = None,
) -> str:
    """
    Replace disallowed values with correct ones (typos, casing, etc.).

    With allowed_values given, a replacement only goes through when the new value is allowed
    and the old one is a casing change or close misspelling of it. Anything else is a guess,
    so it is refused and the value stays as written, to be flagged.
    """
    df: pd.DataFrame = _state["df"]
    _state["validated_clean"].discard(column_name)
    _state["rules_checked"] = False
    applied: dict[str, str] = {}
    refused: dict[str, str] = {}
    total_replaced = 0
    for bad, good in replacements.items():
        if allowed_values is not None:
            if good not in allowed_values:
                refused[bad] = f"'{good}' is not an allowed value"
                continue
            if not _is_typo_of(bad, good):
                refused[bad] = f"'{bad}' is not a typo or casing change of '{good}'"
                continue
        applied[bad] = good
        mask = df[column_name] == bad
        count = int(mask.sum())
        if count:
            df.loc[mask, column_name] = good
            total_replaced += count

    result = {
        "column": column_name,
        "replacements_applied": applied,
        "total_cells_changed": total_replaced,
    }
    if refused:
        result["refused"] = refused
        result["note"] = "Refused values were left unchanged. Flag them with mark_remaining_violations."
    return json.dumps(result)


def fill_null(column_name: str, fill_value: str) -> str:
    """Fill null values with a known correct value (only use when the value is certain)."""
    df: pd.DataFrame = _state["df"]
    _state["validated_clean"].discard(column_name)
    _state["rules_checked"] = False
    null_mask = df[column_name].isna()
    count = int(null_mask.sum())
    if count == 0:
        return json.dumps({"message": "No nulls found", "affected": 0})
    df.loc[null_mask, column_name] = fill_value
    return json.dumps({"message": f"Filled {count} nulls in '{column_name}' with '{fill_value}'", "affected": count})


# ---------------------------------------------------------------------------
# Row rules — how the values in one row fit together, such as check-out after check-in
# ---------------------------------------------------------------------------

def check_row_rules(schema: DataSchema, id_column: str = "") -> str:
    """Flags every row that breaks one of the schema's row rules, on the rule's column. Never fixes:
    a broken rule doesn't say which value is wrong. A row is left alone when a cell the rule reads is
    already flagged: that flag already explains the row (a room type of 'single' breaks "one rate per
    room type" too, but the rate isn't the problem), and the report never lists one cell twice."""
    df: pd.DataFrame = _state["df"]
    flagged = {(e["row_index"], e["column"]) for e in _state["error_log"]}
    results, total = [], 0
    for rule in schema.row_rules:
        if rule.column not in df.columns or any(c not in df.columns for c in _rule_columns(rule)):
            results.append({"rule": rule.description, "error": "a column it uses isn't in the file"})
            continue
        breaks, unexplained = _rule_breaks(df, rule, schema, flagged)
        for row_index, issue in unexplained:
            mark_row_error(row_index, rule.column, issue, id_column)
            flagged.add((row_index, rule.column))
        results.append({"rule": rule.description, "rows_breaking_it": len(breaks), "marked": len(unexplained)})
        total += len(unexplained)
    _state["rules_checked"] = True
    return json.dumps({"rules": results, "marked": total})


def _rule_columns(rule) -> list[str]:
    """Every column a row rule reads."""
    return [rule.column, *([rule.other] if rule.other else []), *(rule.parts or [])]


def _rule_breaks(df: pd.DataFrame, rule, schema: DataSchema, flagged: set) -> tuple[list, list]:
    """(every row that breaks the rule, those whose cells in the rule's columns aren't flagged yet)."""
    from row_rules import check

    _, breaks = check(df, rule, schema)
    columns = _rule_columns(rule)
    unexplained = [(row, issue) for row, issue in breaks if not any((row, c) in flagged for c in columns)]
    return breaks, unexplained


def unreported_problems(schema: DataSchema) -> dict[str, int]:
    """Problems still in the data that nothing flagged, by column, after the save: the run checking
    its own work. Empty when every column check and row rule agrees with the report."""
    df: pd.DataFrame = _state["df"]
    missing: Counter = Counter()
    for column in schema.columns:
        if column in df.columns:
            missing[column] += len(_find_violations(column, schema))
    flagged = {(e["row_index"], e["column"]) for e in _state["error_log"]}
    for rule in schema.row_rules:
        if all(c in df.columns for c in _rule_columns(rule)):
            missing[rule.column] += len(_rule_breaks(df, rule, schema, flagged)[1])
    return {column: n for column, n in missing.items() if n}


# ---------------------------------------------------------------------------
# Save — always produces annotated CSV + report
# ---------------------------------------------------------------------------

def save_with_report(
    csv_path: str,
    report_path: str,
    id_column: str = "",
    exclude_error_rows: bool = False,
    schema: DataSchema | None = None,
) -> str:
    """
    Writes two files:
    1. CSV output — all rows (or only clean rows when exclude_error_rows=True), _errors column added.
    2. Report CSV — one row per violation: who, which field, what's wrong.

    exclude_error_rows=True → strict mode: only rows with no errors are saved to the CSV.

    Refuses to save until every schema column has a fresh validate_column call showing
    0 violations — prevents an early/incomplete save from being reported as "all clean".
    """
    df: pd.DataFrame = _state["df"]

    if schema is not None:
        missing = [c for c in schema.columns if c not in _state["validated_clean"]]
        if missing:
            return json.dumps({
                "error": (
                    "Not all columns confirmed clean yet. Still need a validate_column "
                    f"call (showing 0 remaining violations) for: {', '.join(missing)}. "
                    "Fix or flag anything it finds, then validate_column again until it "
                    "reports 0, then retry save_with_report."
                )
            })
        if schema.row_rules and not _state["rules_checked"]:
            return json.dumps({
                "error": (
                    "The schema has row rules that haven't been checked since the data last changed. "
                    "Call check_row_rules, then retry save_with_report."
                )
            })

    if "_errors" not in df.columns:
        df["_errors"] = ""
    df["_errors"] = df["_errors"].fillna("")

    clean_rows  = int((df["_errors"] == "").sum())
    flagged_rows = int((df["_errors"] != "").sum())

    # In strict mode, drop error rows from the output CSV
    output_df = df[df["_errors"] == ""].drop(columns=["_errors"]) if exclude_error_rows else df

    Path(csv_path).parent.mkdir(parents=True, exist_ok=True)
    output_df.to_csv(csv_path, index=False)

    # Report is always the full error log regardless of mode
    log = _state["error_log"]
    Path(report_path).parent.mkdir(parents=True, exist_ok=True)

    col_counts = Counter(e["column"] for e in log)
    # Leave the cell's own value out, so the same problem on different values counts as one issue.
    issue_counts = Counter(
        (e["column"], e["error"].replace(f"'{e['original_value']}'", "a value", 1)) for e in log
    )
    top_issues = [
        {"column": col, "issue": issue, "count": count}
        for (col, issue), count in issue_counts.most_common(15)
    ]

    with open(report_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)

        if log:
            # ── Summary block ──
            affected_rows = len(set(e["row_index"] for e in log))

            w.writerow(["SUMMARY"])
            w.writerow(["column", "error_count"])
            for col, count in sorted(col_counts.items(), key=lambda x: -x[1]):
                w.writerow([col, count])
            w.writerow([])
            w.writerow(["total_errors", len(log)])
            w.writerow(["rows_affected", affected_rows])
            w.writerow([])

            # ── Detail block ──
            w.writerow(["DETAILS"])
            w.writerow(["row_id", "column", "original_value", "error", "action_needed"])
            for e in log:
                w.writerow([e["row_id"], e["column"], e["original_value"], e["error"], "Review & correct manually"])
        else:
            w.writerow(["No errors found."])

    return json.dumps({
        "csv_saved": csv_path,
        "report_saved": report_path,
        "total_input_rows": len(df),
        "clean_rows": clean_rows,
        "rows_with_errors": flagged_rows,
        "rows_in_output_csv": len(output_df),
        "total_issues_logged": len(log),
        "issues_by_column": dict(col_counts),
        "top_issues": top_issues,
    })


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _find_violations(column_name: str, schema: DataSchema) -> list[tuple[int, str]]:
    """(row_index, issue_text) for every unmarked violation in a column."""
    df: pd.DataFrame = _state["df"]
    col_schema = schema.columns[column_name]
    flat: list[tuple[int, str]] = []  # (row_index, issue_text)

    for idx, val in df[column_name].items():
        # Skip rows already marked for this column
        if _already_marked(idx, column_name):
            continue
        flat.extend((int(idx), issue) for issue in cell_problems(val, col_schema))

    return flat


def cell_problems(val: Any, col_schema) -> list[str]:
    """What the column checks find wrong with one value: empty when it passes them all."""
    if pd.isna(val):
        return [] if col_schema.nullable else ["null value not allowed"]

    problems = []
    coerced = _try_coerce(val, col_schema.dtype, col_schema.date_format)
    if coerced is None and col_schema.dtype == "date" and not col_schema.date_format and _is_ambiguous_date(val):
        problems.append(f"date '{val}' could be day first or month first; no date format was chosen")
    elif coerced is None:
        problems.append(f"cannot convert '{val}' to {col_schema.dtype}")

    if coerced is not None and col_schema.dtype in ("int", "float"):
        if col_schema.min_value is not None and coerced < col_schema.min_value:
            problems.append(f"value {coerced} is below min {col_schema.min_value}")
        if col_schema.max_value is not None and coerced > col_schema.max_value:
            problems.append(f"value {coerced} is above max {col_schema.max_value}")

    if col_schema.allowed_values and str(val) not in col_schema.allowed_values:
        problems.append(f"'{val}' not in allowed values {col_schema.allowed_values}")

    if col_schema.pattern and not re.fullmatch(col_schema.pattern, str(val)):
        problems.append(f"'{val}' does not match pattern {col_schema.pattern}")
    return problems


def _is_ambiguous_date(value: Any) -> bool:
    match = NUMERIC_DATE.match(str(value).strip())
    if not match:
        return False
    first, second = int(match.group(1)), int(match.group(2))
    return first != second and first <= 12 and second <= 12


def _parse_date(value: Any, date_format: str | None = None) -> pd.Timestamp:
    """
    Year-first and named-month dates can't be misread. A date like 03/04/2024 can, so it
    follows date_format, and with none chosen only an unambiguous one is accepted.
    """
    text = str(value).strip()
    if YEAR_FIRST_DATE.match(text):
        return pd.to_datetime(text)

    match = NUMERIC_DATE.match(text)
    if not match:
        return pd.to_datetime(text)

    first, second, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
    year = year + 2000 if year < 100 else year
    if date_format == "YMD" or (date_format is None and _is_ambiguous_date(text)):
        raise ValueError(f"cannot read {text} with date format {date_format}")
    day_first = date_format == "DMY" or (date_format is None and first > 12)
    return pd.Timestamp(year=year, month=second if day_first else first, day=first if day_first else second)


def _try_coerce(value: Any, dtype: str, date_format: str | None = None) -> Any:
    try:
        if dtype == "int":
            number = float(str(value))
            return int(number) if number == int(number) else None
        if dtype == "float": return float(str(value))
        if dtype == "str":   return str(value)
        if dtype == "date":  return _parse_date(value, date_format)
    except Exception:
        return None
    return None


def _resolve_id(df: pd.DataFrame, row_index: int, id_column: str) -> str:
    """Returns a human-readable identifier for a row."""
    if id_column and id_column in df.columns:
        return str(df.at[row_index, id_column])
    # Auto-detect: use first int column or first column
    for col in df.columns:
        if pd.api.types.is_integer_dtype(df[col]):
            return str(df.at[row_index, col])
    return f"row_{row_index}"


def _already_marked(row_index: int, column_name: str) -> bool:
    """True if this row+column combo is already in the error log."""
    return any(
        e["row_index"] == row_index and e["column"] == column_name
        for e in _state["error_log"]
    )
