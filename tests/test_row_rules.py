"""Rules nobody wrote: Claude proposes them, the code tests them, the agent flags what breaks them.
No API calls: Claude's proposals are written out here, or its client is faked."""
import json
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import agent
import app as web
import auth
import row_rules
import tools
from schema import DataSchema, RowRule
from storage import Store


def bookings() -> pd.DataFrame:
    """20 stays: row 19 checks out before it checks in, row 20 the day it checks in, row 18's total
    isn't nights times rate, row 3 spells the same guest's name differently, row 20 stays 300 nights."""
    return pd.DataFrame({
        "booking_id": [str(i) for i in range(1, 21)],
        "check_in": ["2024-03-01"] * 20,
        "check_out": ["2024-03-04"] * 18 + ["2024-02-27", "2024-03-01"],
        "nights": ["3"] * 19 + ["300"],
        "rate": ["100.00"] * 20,
        "total": ["300"] * 17 + ["250", "300", "30000"],
        "email": ["ann@x.com"] * 3 + [f"g{i}@x.com" for i in range(17)],
        "name": ["Ann Lee", "Ann Lee", "Anne Lee"] + [f"Guest {i}" for i in range(17)],
    })


SCHEMA = DataSchema.model_validate({"name": "bookings", "columns": {
    "booking_id": {"dtype": "int"}, "check_in": {"dtype": "date"}, "check_out": {"dtype": "date"},
    "nights": {"dtype": "int"}, "rate": {"dtype": "float"}, "total": {"dtype": "float"},
    "email": {"dtype": "str"}, "name": {"dtype": "str"},
}})

AFTER = {"kind": "compare", "column": "check_out", "op": ">", "other": "check_in",
         "description": "Check-out is after check-in", "why": "A stay can't end before it starts."}
TOTAL = {"kind": "product", "column": "total", "parts": ["nights", "rate"],
         "description": "Total is nights × rate", "why": "That's how it's charged."}
ONE_NAME = {"kind": "one_value_per", "column": "name", "other": "email",
            "description": "One name per email", "why": "An email belongs to one guest."}
NIGHTS = {"kind": "range", "column": "nights", "min": 1, "max": 60,
          "description": "Nights between 1 and 60", "why": "Hotel stays are short."}


def rule(proposal: dict) -> RowRule:
    return row_rules.to_rule(proposal, SCHEMA)


def with_rules(*proposals) -> DataSchema:
    return SCHEMA.model_copy(update={"row_rules": [rule(p) for p in proposals]})


# ── Testing a rule on every row ──

def test_a_date_comparison_finds_the_rows_that_break_it():
    checked, breaks = row_rules.check(bookings(), rule(AFTER), SCHEMA)
    assert checked == 20
    assert breaks == [(18, "check_out 2024-02-27 is not after check_in 2024-03-01"),
                      (19, "check_out 2024-03-01 is not after check_in 2024-03-01")]


def test_on_or_after_allows_the_same_day():
    _, breaks = row_rules.check(bookings(), rule({**AFTER, "op": ">="}), SCHEMA)
    assert [row for row, _ in breaks] == [18]


def test_a_total_must_match_its_parts_give_or_take_rounding():
    df = bookings()
    df.loc[0, "total"] = "300.004"
    _, breaks = row_rules.check(df, rule(TOTAL), SCHEMA)
    assert breaks == [(17, "total is 250, but nights × rate is 300")]


def test_a_sum_rule():
    df = pd.DataFrame({"a": ["1", "2"], "b": ["2", "2"], "c": ["3", "5"]})
    schema = DataSchema.model_validate({"name": "s", "columns": {c: {"dtype": "float"} for c in "abc"}})
    r = row_rules.to_rule({"kind": "sum", "column": "c", "parts": ["a", "b"]}, schema)
    assert row_rules.check(df, r, schema)[1] == [(1, "c is 5, but a + b is 4")]


def test_one_value_per_flags_the_odd_one_out_against_the_usual_value():
    _, breaks = row_rules.check(bookings(), rule(ONE_NAME), SCHEMA)
    assert breaks == [(2, "name 'Anne Lee' differs from 'Ann Lee' on other rows with email 'ann@x.com'")]


def test_one_value_per_ignores_case_and_spaces_and_flags_both_when_its_a_tie():
    df = pd.DataFrame({"email": ["A@x.com ", "a@x.com", "b@x.com", "b@x.com"],
                       "name": ["ann", "ANN", "Bo", "Bea"]})
    schema = DataSchema.model_validate({"name": "s", "columns": {"email": {"dtype": "str"}, "name": {"dtype": "str"}}})
    r = row_rules.to_rule({"kind": "one_value_per", "column": "name", "other": "email"}, schema)
    assert [row for row, _ in row_rules.check(df, r, schema)[1]] == [2, 3]


def test_values_the_column_checks_flag_are_left_to_them():
    df = bookings()
    df.loc[18, "check_out"] = "not a date"
    df.loc[19, "check_out"] = None
    checked, breaks = row_rules.check(df, rule(AFTER), SCHEMA)
    assert checked == 18 and breaks == []


def test_ambiguous_dates_follow_the_columns_date_order():
    df = pd.DataFrame({"start": ["03/04/2024"] * 6, "end": ["05/04/2024"] * 5 + ["02/04/2024"]})
    schema = DataSchema.model_validate({"name": "s", "columns": {
        "start": {"dtype": "date", "date_format": "DMY"}, "end": {"dtype": "date", "date_format": "DMY"}}})
    r = row_rules.to_rule({"kind": "compare", "column": "end", "op": ">", "other": "start"}, schema)
    assert row_rules.check(df, r, schema)[1] == [(5, "end 2024-04-02 is not after start 2024-04-03")]


def test_values_the_agent_already_converted_are_read_the_same():
    df = bookings()
    df["check_in"] = pd.to_datetime(df["check_in"])
    df["nights"] = df["nights"].astype(int)
    assert len(row_rules.check(df, rule(AFTER), SCHEMA)[1]) == 2
    assert len(row_rules.check(df, rule(TOTAL), SCHEMA)[1]) == 1


# ── Which proposals are offered ──

def test_proposals_that_hold_for_most_rows_but_not_all_are_offered_with_examples():
    found = row_rules.test_proposals(bookings(), SCHEMA, [AFTER, TOTAL, ONE_NAME, NIGHTS])
    assert [(s["description"], s["breaks"], s["checked"]) for s in found] == [
        ("Check-out is after check-in", 2, 20),
        ("Total is nights × rate", 1, 20),
        ("One name per email", 1, 20),
        ("Nights between 1 and 60", 1, 20),
    ]
    assert found[0]["examples"][0] == "Row 19: check_out 2024-02-27 is not after check_in 2024-03-01"
    assert found[0]["rule"]["other"] == "check_in" and found[0]["patch"] is None
    assert found[3]["patch"] == {"min_value": 1.0, "max_value": 60.0} and found[3]["rule"] is None
    assert found[0]["why"] == "A stay can't end before it starts."


def test_a_rule_most_rows_break_is_a_wrong_guess_and_isnt_offered():
    backwards = {**AFTER, "column": "check_in", "other": "check_out"}
    assert row_rules.test_proposals(bookings(), SCHEMA, [backwards]) == []


def test_a_rule_nothing_breaks_isnt_offered():
    assert row_rules.test_proposals(bookings(), SCHEMA, [{**NIGHTS, "max": 1000}]) == []


@pytest.mark.parametrize("proposal", [
    {**AFTER, "other": "no_such_column"},
    {**AFTER, "other": "check_out"},
    {**AFTER, "op": "~"},
    {**AFTER, "other": "nights"},  # a date against a number
    {**AFTER, "column": "name", "other": "email"},  # text can't be compared
    {**TOTAL, "parts": ["nights"]},
    {**TOTAL, "parts": ["nights", "name"]},
    {**TOTAL, "parts": ["total", "rate"]},
    {**ONE_NAME, "other": "name"},
    {**NIGHTS, "column": "name"},
    {**NIGHTS, "min": 60, "max": 1},
    {**NIGHTS, "min": None, "max": None},
    {"kind": "delete_rows", "column": "name"},
    "not a rule",
])
def test_proposals_that_dont_fit_the_file_are_dropped(proposal):
    assert row_rules.test_proposals(bookings(), SCHEMA, [proposal]) == []


def test_a_limit_isnt_suggested_for_a_column_that_already_has_one():
    schema = SCHEMA.model_copy(deep=True)
    schema.columns["nights"].max_value = 400
    assert row_rules.test_proposals(bookings(), schema, [NIGHTS]) == []


def test_rules_already_in_the_schema_and_repeats_arent_offered_again():
    assert row_rules.test_proposals(bookings(), with_rules(AFTER), [AFTER]) == []
    assert len(row_rules.test_proposals(bookings(), SCHEMA, [AFTER, {**AFTER, "description": "again"}])) == 1


def test_at_most_six_are_offered():
    many = [{**AFTER, "op": op, "description": op} for op in (">", ">=")] + [TOTAL, ONE_NAME, NIGHTS] * 3
    many += [{"kind": "compare", "column": "total", "op": "<=", "other": "rate"}] * 3
    assert len(row_rules.test_proposals(bookings(), SCHEMA, many)) <= row_rules.MAX_SUGGESTIONS


def test_too_few_readable_rows_and_the_test_means_nothing():
    assert row_rules.test_proposals(bookings().head(4), SCHEMA, [AFTER]) == []


# ── Asking Claude ──

def test_claude_is_asked_once_with_a_summary_and_sample_not_the_whole_file(monkeypatch):
    sent = {}

    def client(api_key=None, max_retries=None):
        def create(**request):
            sent.update(request, api_key=api_key)
            return SimpleNamespace(content=[
                SimpleNamespace(type="thinking"),
                SimpleNamespace(type="tool_use", name="propose_rules", input={"rules": [AFTER]}),
            ])
        return SimpleNamespace(messages=SimpleNamespace(create=create))

    monkeypatch.setattr(agent, "claude_client", client)
    df = pd.concat([bookings()] * 50, ignore_index=True)
    assert row_rules.propose_rules(df, SCHEMA) == [AFTER]
    prompt = sent["messages"][0]["content"]
    assert "1,000 rows" in prompt
    assert prompt.count("ann@x.com") < 40
    assert sent["tool_choice"] == {"type": "tool", "name": "propose_rules"}
    assert sent["api_key"] is None


# ── The agent flags what breaks the rules ──

def run_columns_clean(df, schema):
    tools.set_dataframe(df)
    for column in schema.columns:
        tools.validate_column(column, schema)


def test_check_row_rules_flags_each_break_on_the_rules_column_and_changes_nothing():
    schema = with_rules(AFTER, TOTAL, ONE_NAME)
    run_columns_clean(bookings(), schema)
    before = tools.get_dataframe().drop(columns=["_errors"], errors="ignore").copy()
    result = json.loads(tools.check_row_rules(schema, "booking_id"))
    assert result["marked"] == 4
    assert [r["rows_breaking_it"] for r in result["rules"]] == [2, 1, 1]
    log = tools.get_error_log()
    assert {(e["row_id"], e["column"]) for e in log} == {("19", "check_out"), ("20", "check_out"),
                                                         ("18", "total"), ("3", "name")}
    pd.testing.assert_frame_equal(tools.get_dataframe().drop(columns=["_errors"]), before)


def test_a_cell_the_column_checks_flagged_isnt_flagged_twice():
    schema = with_rules(AFTER)
    run_columns_clean(bookings(), schema)
    tools.mark_row_error(18, "check_out", "something else")
    assert json.loads(tools.check_row_rules(schema))["marked"] == 1
    assert len([e for e in tools.get_error_log() if e["row_index"] == 18]) == 1


def test_the_save_waits_for_the_row_rules_and_again_after_a_fix(tmp_path):
    schema = with_rules(AFTER)
    run_columns_clean(bookings(), schema)
    out, report = str(tmp_path / "o.csv"), str(tmp_path / "r.csv")
    assert "check_row_rules" in json.loads(tools.save_with_report(out, report, schema=schema))["error"]

    tools.check_row_rules(schema)
    tools.fill_null("name", "x")  # any fix changes the data, so the rules must be checked again
    tools.validate_column("name", schema)
    assert "check_row_rules" in json.loads(tools.save_with_report(out, report, schema=schema))["error"]

    tools.check_row_rules(schema)
    assert "error" not in json.loads(tools.save_with_report(out, report, schema=schema))


def test_without_row_rules_the_save_doesnt_wait(tmp_path):
    run_columns_clean(bookings(), SCHEMA)
    saved = json.loads(tools.save_with_report(str(tmp_path / "o.csv"), str(tmp_path / "r.csv"), schema=SCHEMA))
    assert "error" not in saved


def test_the_agent_is_told_to_check_row_rules_only_when_there_are_some():
    assert "Row rules" in with_rules(AFTER).to_description()
    assert "Check-out is after check-in" in with_rules(AFTER).to_description()
    assert "Row rules" not in SCHEMA.to_description()
    assert "check_row_rules" in [t["name"] for t in agent.TOOL_DEFINITIONS]
    tools.set_dataframe(bookings())
    assert json.loads(agent.dispatch_tool("check_row_rules", {}, SCHEMA)) == {"rules": [], "marked": 0}


# ── The run checks its own work ──

def test_after_the_save_the_run_confirms_every_problem_is_in_the_report():
    schema = with_rules(AFTER)
    run_columns_clean(bookings(), schema)
    tools.check_row_rules(schema)
    event = agent.verification_event(schema)
    assert event["ok"] is True
    assert "every problem left in the file is in the error report" in event["message"]


def test_a_problem_nothing_flagged_is_reported():
    schema = with_rules(AFTER)
    run_columns_clean(bookings(), schema)
    event = agent.verification_event(schema)
    assert event["ok"] is False
    assert "2 in 'check_out'" in event["message"]


def test_a_column_problem_left_unflagged_is_reported_too():
    schema = SCHEMA.model_copy(deep=True)
    schema.columns["nights"].max_value = 60
    tools.set_dataframe(bookings())
    assert tools.unreported_problems(schema) == {"nights": 1}


# ── The schema page asks the server ──

@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "store", Store(tmp_path))
    monkeypatch.setattr(auth, "AUTH_MODE", "off")
    web._rule_proposals.clear()
    return TestClient(web.app)


def upload(client) -> str:
    raw = bookings().to_csv(index=False).encode()
    return client.post("/upload", files={"csv_file": ("b.csv", raw, "text/csv")}).json()["upload_id"]


def test_suggestions_are_tested_on_the_file_and_claude_is_asked_once_per_upload(client, monkeypatch):
    calls = []
    monkeypatch.setattr(row_rules, "propose_rules", lambda df, schema, api_key=None: calls.append(len(df)) or [AFTER, NIGHTS])
    upload_id = upload(client)
    data = {"upload_id": upload_id, "schema_json": SCHEMA.model_dump_json()}

    first = client.post("/suggest-rules", data=data).json()["suggestions"]
    assert [s["description"] for s in first] == ["Check-out is after check-in", "Nights between 1 and 60"]

    # Opening the page again tests again, against the schema as it is now, without asking Claude.
    schema = SCHEMA.model_copy(deep=True)
    schema.columns["nights"].max_value = 500
    again = client.post("/suggest-rules", data={**data, "schema_json": schema.model_dump_json()}).json()
    assert [s["description"] for s in again["suggestions"]] == ["Check-out is after check-in"]
    assert calls == [20]


def test_if_claude_fails_the_page_just_gets_no_suggestions(client, monkeypatch):
    def fail(df, schema, api_key=None):
        raise RuntimeError("overloaded")
    monkeypatch.setattr(row_rules, "propose_rules", fail)
    reply = client.post("/suggest-rules", data={"upload_id": upload(client), "schema_json": SCHEMA.model_dump_json()})
    assert reply.status_code == 200
    assert reply.json()["suggestions"] == []


def test_someone_elses_upload_gets_not_found(client, monkeypatch):
    monkeypatch.setattr(row_rules, "propose_rules", lambda df, schema, api_key=None: [AFTER])
    upload_id = upload(client)
    other = TestClient(web.app)
    reply = other.post("/suggest-rules", data={"upload_id": upload_id, "schema_json": SCHEMA.model_dump_json()})
    assert reply.status_code == 404


def test_a_run_with_a_ticked_rule_flags_its_rows(client, monkeypatch):
    def scripted_run(df, schema, output_path, mode, on_log, api_key=None):
        run_columns_clean(df, schema)
        tools.check_row_rules(schema)
        tools.save_with_report(output_path, agent.derive_report_path(output_path), schema=schema)

    monkeypatch.setattr(web, "run_agent", scripted_run)
    monkeypatch.setattr(web.fixes, "rank_with_ai", lambda cells, on_log=None, api_key=None: {})
    job_id = client.post("/clean", data={"upload_id": upload(client),
                                         "schema_json": with_rules(AFTER).model_dump_json()}).json()["job_id"]
    from tests.test_own_key import finish
    assert finish(job_id)["flagged_rows"] == 2
