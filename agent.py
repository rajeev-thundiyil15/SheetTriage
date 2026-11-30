"""
agent.py — The agentic loop.

Tool philosophy (matches tools.py):
- Fix what can be safely auto-corrected: typos, dtype coercion, date formats.
- For violations that cannot be safely inferred (null required field, out-of-range
  with no correct substitute, invalid email) → call mark_row_error. Never drop rows.
- At the end, save_with_report writes the annotated CSV + a separate report CSV.
"""
from __future__ import annotations

import json
import os
import re
from typing import Callable
import anthropic
import pandas as pd

from schema import DataSchema
import tools as t


_EMOJI = re.compile("[☀-➿⬀-⯿\U0001f000-\U0001faff️‍]")


def plain_text(text: str) -> str:
    """The agent's words without markdown or emoji, as the live log shows plain text."""
    text = _EMOJI.sub("", text)
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^(\s*)[*+]\s+", r"\1- ", text, flags=re.MULTILINE)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def derive_report_path(output_path: str) -> str:
    """data/abc_clean.csv -> data/abc_report.csv; data/abc.csv -> data/abc_report.csv"""
    if output_path.endswith("_clean.csv"):
        return output_path[: -len("_clean.csv")] + "_report.csv"
    if output_path.endswith(".csv"):
        return output_path[: -len(".csv")] + "_report.csv"
    return output_path + "_report.csv"


MAX_SAVE_REMINDERS = 2
MARKING_TOOLS = ("bulk_mark_errors", "mark_remaining_violations", "check_row_rules")

TOOL_DEFINITIONS = [
    {
        "name": "inspect_data",
        "description": (
            "Get a snapshot of the current DataFrame: shape, column names, dtypes, "
            "null counts, and the first 5 rows. Always call this first."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "validate_column",
        "description": (
            "Validate one column against the schema. Returns violations GROUPED by "
            "the exact issue text — each group has 'issue', its true 'count', and up to "
            "5 'example_rows'. A typo repeated 40 times is one group with count 40, "
            "not 40 separate entries. 'total_violations' is the true total across all "
            "groups. If a 'note' says not every group is shown, handle these and "
            "validate again to see the rest. To mark rows, use "
            "mark_remaining_violations, which works the rows out itself."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "column_name": {"type": "string", "description": "Column to validate."},
            },
            "required": ["column_name"],
        },
    },
    {
        "name": "fix_dtype",
        "description": (
            "Coerce a column to the correct dtype (int, float, str, date). "
            "Values that cannot be converted become NaN. "
            "After calling this, re-validate the column — any NaN that violates "
            "nullable=false should then be handled with mark_row_error."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "column_name": {"type": "string"},
                "target_dtype": {"type": "string", "enum": ["int", "float", "str", "date"]},
            },
            "required": ["column_name", "target_dtype"],
        },
    },
    {
        "name": "fix_allowed_values",
        "description": (
            "Replace disallowed values with their correct counterparts. "
            "Use only for typos and casing errors where the correct value is obvious "
            "(e.g. 'Electronis' → 'Electronics', 'sports' → 'Sports'). "
            "Never map a value to a different allowed value it merely resembles in meaning "
            "(e.g. 'Early Bird' → 'General', 'U.S.' → 'USA'): those are refused and must be flagged. "
            "Pass replacements as a dict mapping bad_value → correct_value."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "column_name": {"type": "string"},
                "replacements": {
                    "type": "object",
                    "description": "e.g. {\"Electronis\": \"Electronics\", \"sports\": \"Sports\"}",
                    "additionalProperties": {"type": "string"},
                },
            },
            "required": ["column_name", "replacements"],
        },
    },
    {
        "name": "fill_null",
        "description": (
            "Fill null values in a column with a known correct value. "
            "Only use when you are certain of the correct fill value. "
            "If you cannot determine the correct value, use mark_row_error instead."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "column_name": {"type": "string"},
                "fill_value": {"type": "string", "description": "The value to fill nulls with."},
            },
            "required": ["column_name", "fill_value"],
        },
    },
    {
        "name": "bulk_mark_errors",
        "description": (
            "Mark multiple rows with errors in a single call. "
            "Use this instead of calling mark_row_error repeatedly. "
            "Pass all unfixable violations for a column at once as a list."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "violations": {
                    "type": "array",
                    "description": "List of violations to mark.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "row_index":   {"type": "integer"},
                            "column_name": {"type": "string"},
                            "issue":       {"type": "string", "description": "Plain-English sentence describing the problem."},
                            "id_column":   {"type": "string"},
                        },
                        "required": ["row_index", "column_name", "issue"],
                    },
                },
            },
            "required": ["violations"],
        },
    },
    {
        "name": "mark_remaining_violations",
        "description": (
            "Mark every row that still violates the schema in one column, keeping the rows "
            "in the dataset. The rows are worked out for you, so this handles any number of "
            "them: never list row indices for this. Fix what can be fixed first, then call "
            "this for what is left. Pass only_issue to mark just one validate_column group."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "column_name": {"type": "string", "description": "Column to mark."},
                "only_issue": {"type": "string", "description": "Optional: the exact 'issue' text of one group."},
                "id_column": {"type": "string", "description": "Column that identifies a row in the report."},
            },
            "required": ["column_name"],
        },
    },
    {
        "name": "check_row_rules",
        "description": (
            "Check the schema's row rules, which say how values in the same row fit together "
            "(such as check-out after check-in, or total = quantity x price), and flag every row "
            "that breaks one. Never changes a value. Call it once every column shows 0 remaining "
            "violations, and again if you fix anything after that: save_with_report is rejected "
            "until it has run on the latest data. Does nothing when the schema has no row rules."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "id_column": {"type": "string", "description": "Column that identifies a row in the report."},
            },
            "required": [],
        },
    },
    {
        "name": "save_with_report",
        "description": (
            "Save two files: "
            "1. A CSV output (all rows with _errors column, or only clean rows if exclude_error_rows=true). "
            "2. A report CSV listing every flagged row, field by field. "
            "This will be REJECTED unless every schema column has a validate_column call "
            "(after this round's fixes/marks) showing 0 remaining violations — call "
            "validate_column one final time per column to confirm before calling this."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "csv_path": {"type": "string", "description": "Path for the output CSV."},
                "report_path": {"type": "string", "description": "Path for the violations report CSV."},
                "id_column": {
                    "type": "string",
                    "description": "Column to use as the row identifier in the report (e.g. 'product_id'). Leave blank to use row index.",
                },
                "exclude_error_rows": {
                    "type": "boolean",
                    "description": "If true, only rows with no errors are written to the output CSV. Use for strict/clean-only mode.",
                },
            },
            "required": ["csv_path", "report_path"],
            "cache_control": {"type": "ephemeral"},
        },
    },
]


def _friendly_call(name: str, inputs: dict) -> str:
    """Plain-English description of a tool call, for the live log."""
    if name == "inspect_data":
        return "Taking a first look at the data"
    if name == "validate_column":
        return f"Checking '{inputs.get('column_name')}' for problems"
    if name == "fix_dtype":
        return f"Converting '{inputs.get('column_name')}' values to {inputs.get('target_dtype')}"
    if name == "fix_allowed_values":
        n = len(inputs.get("replacements", {}))
        return f"Fixing {n} misspelled/mis-cased value(s) in '{inputs.get('column_name')}'"
    if name == "fill_null":
        return f"Filling missing values in '{inputs.get('column_name')}' with '{inputs.get('fill_value')}'"
    if name == "bulk_mark_errors":
        n = len(inputs.get("violations", []))
        return f"Flagging {n} row(s) that can't be safely auto-fixed"
    if name == "mark_remaining_violations":
        return f"Flagging the remaining problems in '{inputs.get('column_name')}'"
    if name == "check_row_rules":
        return "Checking how the values in each row fit together"
    if name == "save_with_report":
        return "Saving the cleaned file and error report"
    return name


def _friendly_result(name: str, result_str: str) -> str:
    """Plain-English summary of a tool result, for the live log."""
    try:
        data = json.loads(result_str)
    except Exception:
        return result_str[:200]

    if isinstance(data, dict) and data.get("error"):
        return f"Could not complete that step: {data['error']}"

    if name == "inspect_data":
        rows = data["shape"]["rows"]
        cols = data["shape"]["columns"]
        return f"{rows:,} rows, {cols} columns detected"

    if name == "validate_column":
        col = data.get("column", "")
        total = data.get("total_violations", 0)
        groups = data.get("distinct_issue_groups", 0)
        if total == 0:
            return f"'{col}' is clean — no problems found"
        summary = f"Found {total:,} problem(s) in '{col}' ({groups} distinct type(s))"
        if data.get("note"):
            summary += " — more to review, will check again after handling these"
        return summary

    if name == "fix_dtype":
        ok = data.get("successfully_converted", 0)
        failed = data.get("failed_to_convert", 0)
        summary = f"Converted {ok:,} value(s)"
        if failed:
            summary += f", {failed:,} could not be converted and need review"
        return summary

    if name == "fix_allowed_values":
        n = data.get("total_cells_changed", 0)
        refused = len(data.get("refused", {}))
        summary = f"Corrected {n:,} value(s)"
        if refused:
            summary += f"; {refused} value(s) aren't simple typos, so they'll be flagged instead"
        return summary

    if name == "fill_null":
        return data.get("message", "Done")

    if name == "bulk_mark_errors":
        n = data.get("marked", 0)
        return f"Flagged {n:,} row(s) for review"

    if name == "mark_remaining_violations":
        n = data.get("marked", 0)
        return f"Flagged {n:,} problem(s) in '{data.get('column')}' for review"

    if name == "check_row_rules":
        rules = len(data.get("rules", []))
        if not rules:
            return "No row rules to check"
        n = data.get("marked", 0)
        return f"Checked {rules} row rule(s); flagged {n:,} row(s) that break one"

    if name == "save_with_report":
        clean = data.get("clean_rows", 0)
        flagged = data.get("rows_with_errors", 0)
        return f"Saved — {clean:,} clean row(s), {flagged:,} flagged for review"

    return result_str[:200]


def dispatch_tool(name: str, inputs: dict, schema: DataSchema) -> str:
    try:
        if name == "inspect_data":
            return t.inspect_data()
        if name == "validate_column":
            return t.validate_column(inputs["column_name"], schema)
        if name == "fix_dtype":
            col_schema = schema.columns.get(inputs["column_name"])
            return t.fix_dtype(
                inputs["column_name"],
                inputs["target_dtype"],
                col_schema.date_format if col_schema else None,
            )
        if name == "fix_allowed_values":
            col_schema = schema.columns.get(inputs["column_name"])
            return t.fix_allowed_values(
                inputs["column_name"],
                inputs["replacements"],
                (col_schema.allowed_values or []) if col_schema else [],
            )
        if name == "fill_null":
            return t.fill_null(inputs["column_name"], inputs["fill_value"])
        if name == "bulk_mark_errors":
            return t.bulk_mark_errors(inputs["violations"])
        if name == "mark_remaining_violations":
            return t.mark_remaining_violations(
                inputs["column_name"],
                schema,
                inputs.get("only_issue", ""),
                inputs.get("id_column", ""),
            )
        if name == "check_row_rules":
            return t.check_row_rules(schema, inputs.get("id_column", ""))
        if name == "save_with_report":
            return t.save_with_report(
                inputs["csv_path"],
                inputs["report_path"],
                inputs.get("id_column", ""),
                inputs.get("exclude_error_rows", False),
                schema,
            )
        return json.dumps({"error": f"Unknown tool: {name}"})
    except Exception as exc:
        return json.dumps({"error": str(exc)})


# Which Claude model does the work, set by CLAUDE_MODEL. Haiku 5.5 since Nov 23: it flagged the same
# rows as Haiku 4.5 on the test files for about a tenth of the cost. It thinks before it answers,
# which is why replies get room for 16,000 tokens. CLAUDE_MODEL=claude-haiku-4-5-20251001 switches back.
MODEL = os.getenv("CLAUDE_MODEL", "claude-haiku-5-5")
MAX_REPLY_TOKENS = 16000

# A visitor's own Anthropic key: sk-ant- then letters, digits, dashes and underscores.
OWN_KEY_SHAPE = re.compile(r"sk-ant-[A-Za-z0-9_-]{20,300}")


def claude_client(api_key: str | None = None, max_retries: int | None = None) -> anthropic.Anthropic:
    """The server's key by default. A visitor's own key gets more retries: new Anthropic accounts
    have low per-minute limits, and the SDK waits out a rate limit before retrying."""
    if api_key:
        return anthropic.Anthropic(api_key=api_key, max_retries=6 if max_retries is None else max_retries)
    return anthropic.Anthropic()


def own_key_problem(exc: Exception) -> str:
    """What to tell someone whose own key failed, in plain words and without the raw API error."""
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    if status == 401:
        return "Anthropic didn't accept that API key. Check you copied all of it, or create a new one."
    if status == 403:
        return "That API key isn't allowed to use Claude. Check its permissions in the Anthropic console."
    if status == 400 and "credit" in str(exc).lower():
        return "Your Anthropic account is out of credit. Add credit in the Anthropic console, then try again."
    if status == 429:
        return ("Your Anthropic account hit its rate limit, so the run stopped. "
                "New accounts have low limits: wait a minute and try again, or try a smaller file.")
    if status == 404:
        return "Your Anthropic account can't use the model this app runs on."
    if status in (529, 503) or "Overloaded" in name:
        return "Claude is overloaded right now. Please try again in a few minutes."
    if "Connection" in name or "Timeout" in name:
        return "The server couldn't reach Claude. Please try again in a few minutes."
    return "Your API key couldn't be used. Please check it and try again."


def check_own_key(api_key: str) -> str | None:
    """None when the key works; otherwise what's wrong. One tiny request (a tiny fraction of a cent
    on their account), so a bad key or an empty account fails now rather than halfway through a run."""
    try:
        claude_client(api_key, max_retries=1).messages.create(
            model=MODEL, max_tokens=1, messages=[{"role": "user", "content": "Hi"}])
    except Exception as exc:
        return own_key_problem(exc)
    return None


def usage_event(response) -> dict:
    """The tokens one Claude request used, so each run's real cost can be recorded."""
    usage = getattr(response, "usage", None)
    count = lambda name: int(getattr(usage, name, 0) or 0)  # noqa: E731
    return {
        "type": "usage",
        "model": MODEL,
        "input_tokens": count("input_tokens"),
        "output_tokens": count("output_tokens"),
        "cache_write_tokens": count("cache_creation_input_tokens"),
        "cache_read_tokens": count("cache_read_input_tokens"),
    }


def run_agent(
    df: pd.DataFrame,
    schema: DataSchema,
    output_path: str = "data/clean.csv",
    mode: str = "clean",
    max_iterations: int = 80,
    on_log: Callable[[dict], None] | None = None,
    api_key: str | None = None,
) -> pd.DataFrame:
    """
    api_key: a visitor's own Anthropic key; the server's key when None.
    mode:
      "audit"  — validate only, never fix. Returns error report + annotated CSV.
      "clean"  — fix what's safe, mark the rest. Returns annotated CSV + report.
      "strict" — fix what's safe, mark the rest, then strip error rows from output CSV.
    """

    def _log(msg: dict) -> None:
        if on_log:
            on_log(msg)
            return
        t_type = msg.get("type")
        if t_type == "start":
            print("\n" + "=" * 60 + "\nAGENT STARTED\n" + "=" * 60 + "\n")
        elif t_type == "iteration":
            print(f"--- Iteration {msg['n']} ---")
        elif t_type == "claude_text":
            print(f"\nClaude: {msg['text']}\n")
        elif t_type == "tool_call":
            print(f"  > {msg['input_summary']}")
        elif t_type == "tool_result":
            print(f"  < {msg['preview']}\n")
        elif t_type == "finish":
            print("\n" + "=" * 60 + "\nAGENT FINISHED\n" + "=" * 60)
        elif t_type == "warning":
            print(f"\nWARNING: {msg['message']}")

    t.set_dataframe(df)
    client = claude_client(api_key)

    report_path = derive_report_path(output_path)

    rules_step = (
        "4b. Then call check_row_rules once. It flags the rows that break the row rules; never try to fix those.\n"
        if schema.row_rules else ""
    )

    _base = f"""You are a data-quality agent. The dataset must conform to this schema:

{schema.to_description()}
"""

    if mode == "audit":
        system_prompt = _base + f"""
MODE: Audit Only — inspect and report, do NOT modify any data.

WORKFLOW:
1. Call inspect_data.
2. Call validate_column for every column.
3. For every column with violations, call mark_remaining_violations — record them exactly as found.
   Do NOT call fix_dtype, fix_allowed_values, or fill_null under any circumstances.
4. After marking a column's violations, call validate_column on it one more time to
   confirm 0 remain — save_with_report will reject the save otherwise.
{rules_step}5. When every column shows 0 remaining violations, call save_with_report:
   - csv_path="{output_path}"
   - report_path="{report_path}"
   - id_column= column that best identifies a row (e.g. "product_id")
   - exclude_error_rows=false (keep all rows, just annotate them)

Be brief. One sentence of reasoning per step. Always mark with mark_remaining_violations, whatever the row count. Never list row indices.
"""
    elif mode == "strict":
        system_prompt = _base + f"""
MODE: Strict Clean — fix what is safely fixable, drop everything else.

WORKFLOW:
1. Call inspect_data.
2. Call validate_column for every column.
3. For each violation:
   - Obvious typo/casing in allowed_values → fix_allowed_values
   - Wrong dtype that is clearly readable (e.g. a number stored as text) → fix_dtype, then re-validate
   - Anything ambiguous or unrecoverable → mark_remaining_violations, after the fixes
   - Null in a nullable field → leave it alone
4. After fixing or marking a column's violations, call validate_column on it one more
   time to confirm 0 remain — save_with_report will reject the save otherwise.
{rules_step}5. When every column shows 0 remaining violations, call save_with_report:
   - csv_path="{output_path}"
   - report_path="{report_path}"
   - id_column= column that best identifies a row (e.g. "product_id")
   - exclude_error_rows=true  ← this removes flagged rows from the output CSV

Be brief. One sentence of reasoning per step. Always mark with mark_remaining_violations, whatever the row count. Never list row indices.
"""
    else:  # "clean" — default
        system_prompt = _base + f"""
MODE: Clean + Report — fix what is safe, preserve everything else with error notes.

WORKFLOW:
1. Call inspect_data.
2. Call validate_column for every column.
3. For each violation:
   - Obvious typo/casing in allowed_values → fix_allowed_values
   - Wrong dtype that is clearly readable → fix_dtype, then re-validate
   - Unrecoverable value, unknown correct value, unfixable null → mark_remaining_violations, after the fixes (rows are kept)
   - Null in a nullable field → leave it alone
4. After fixing or marking a column's violations, call validate_column on it one more
   time to confirm 0 remain — save_with_report will reject the save otherwise.
{rules_step}5. When every column shows 0 remaining violations, call save_with_report:
   - csv_path="{output_path}"
   - report_path="{report_path}"
   - id_column= column that best identifies a row (e.g. "product_id")
   - exclude_error_rows=false (keep all rows)

Be brief. One sentence of reasoning per step. Always mark with mark_remaining_violations, whatever the row count. Never list row indices.
"""

    messages: list[dict] = [
        {"role": "user", "content": "Please clean the dataset. Start now."}
    ]

    column_status: dict[str, str] = {c: "pending" for c in schema.columns}
    stats = {"fixed": 0, "flagged": 0}
    saved = False
    save_reminders = 0

    def _emit_progress() -> None:
        _log({"type": "progress", "columns": dict(column_status), **stats})

    _log({"type": "start"})
    _emit_progress()

    for iteration in range(max_iterations):
        _log({"type": "iteration", "n": iteration + 1})

        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_REPLY_TOKENS,
            system=[{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
            tools=TOOL_DEFINITIONS,
            messages=messages,
        )

        _log(usage_event(response))

        agent_text, tool_calls_made = [], []
        for block in response.content:
            if block.type == "text":
                agent_text.append(block.text)
            elif block.type == "tool_use":
                tool_calls_made.append(block)

        if agent_text:
            _log({"type": "claude_text", "text": plain_text(" ".join(agent_text))})

        if tool_calls_made:
            tool_results = []
            for tb in tool_calls_made:
                input_summary = _friendly_call(tb.name, tb.input)
                _log({"type": "tool_call", "name": tb.name, "input_summary": input_summary})

                result_str = dispatch_tool(tb.name, tb.input, schema)

                # Backstop only — validate_column now self-limits its own payload size,
                # so this should rarely trigger in normal operation.
                MAX_RESULT = 4000
                claude_result = (
                    result_str[:MAX_RESULT] + f"\n...truncated ({len(result_str)} chars total)"
                    if len(result_str) > MAX_RESULT else result_str
                )

                preview = _friendly_result(tb.name, result_str)
                _log({"type": "tool_result", "preview": preview})

                try:
                    parsed = json.loads(result_str)
                except Exception:
                    parsed = {}

                if tb.name == "validate_column" and isinstance(parsed, dict) and parsed.get("column") in column_status:
                    col = parsed["column"]
                    column_status[col] = "clean" if parsed.get("total_violations", 0) == 0 else "checking"
                    _emit_progress()
                elif tb.name == "fix_allowed_values" and isinstance(parsed, dict):
                    stats["fixed"] += parsed.get("total_cells_changed", 0)
                    _emit_progress()
                elif tb.name == "fill_null" and isinstance(parsed, dict):
                    stats["fixed"] += parsed.get("affected", 0)
                    _emit_progress()
                elif tb.name in MARKING_TOOLS and isinstance(parsed, dict):
                    stats["flagged"] += parsed.get("marked", 0)
                    _emit_progress()
                elif tb.name == "save_with_report" and isinstance(parsed, dict) and "error" not in parsed:
                    saved = True
                    _log({"type": "summary", **parsed})

                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tb.id,
                    "content": claude_result,
                })

            messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user", "content": tool_results})
            continue

        if response.stop_reason == "end_turn":
            if not saved and save_reminders < MAX_SAVE_REMINDERS:
                save_reminders += 1
                messages.append({"role": "assistant", "content": response.content})
                messages.append({"role": "user", "content": (
                    "Nothing has been saved yet, so the job is not finished. Use "
                    "mark_remaining_violations for any column that still has violations, "
                    "validate each one again, then call save_with_report."
                )})
                continue
            if saved:
                _log(verification_event(schema))
                _log({"type": "finish"})
            break
    else:
        _log({"type": "warning", "message": f"Reached max_iterations ({max_iterations})."})

    if not saved:
        raise RuntimeError(
            "The agent stopped before saving, so no file was produced. Try again, or try a smaller file."
        )

    return t.get_dataframe()


def verification_event(schema: DataSchema) -> dict:
    """The run checking its own work: every check runs again on the finished data, and anything
    still wrong must be in the report. Code, not Claude, so it can't talk itself into a pass."""
    missing = t.unreported_problems(schema)
    if not missing:
        return {"type": "verified", "ok": True,
                "message": "Checked the result: every problem left in the file is in the error report."}
    where = ", ".join(f"{n:,} in '{column}'" for column, n in missing.items())
    return {"type": "verified", "ok": False,
            "message": f"Checked the result: some problems aren't in the error report ({where})."}
