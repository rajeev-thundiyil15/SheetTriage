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


def caught_check_in() -> tuple[pd.DataFrame, DataSchema]:
    """Row 20 checks in on a date the check_in column doesn't allow, so its column check catches it."""
    df = bookings()
    df.loc[19, "check_in"] = "2024-03-02"
    schema = SCHEMA.model_copy(deep=True)
    schema.columns["check_in"].allowed_values = ["2024-03-01"]
    return df, schema


def test_a_rule_counts_only_the_rows_the_column_checks_miss():
    df, schema = caught_check_in()
    [found] = row_rules.test_proposals(df, schema, [AFTER])
    assert (found["breaks"], found["already_caught"]) == (1, 1)
    assert found["examples"] == ["Row 19: check_out 2024-02-27 is not after check_in 2024-03-01"]


def test_a_rule_that_only_breaks_on_rows_the_column_checks_catch_adds_nothing():
    schema = SCHEMA.model_copy(deep=True)
    schema.columns["name"].allowed_values = ["Ann Lee"] + [f"Guest {i}" for i in range(17)]
    result = row_rules.evaluate(bookings(), schema, ONE_NAME)
    assert len(result["breaks"]) == 1 and result["new"] == []
    assert result["verdict"] == "every row that breaks it already fails a column check, so it adds nothing"
    assert row_rules.test_proposals(bookings(), schema, [ONE_NAME]) == []


def test_the_agent_is_told_how_many_rows_a_rule_adds():
    df, schema = caught_check_in()
    reply, line = row_rules._test_for_claude(df, schema, AFTER)
    assert (reply["rows_breaking_it"], reply["already_caught_by_column_checks"], reply["rows_it_adds"]) == (2, 1, 1)
    assert line == "Tested “Check-out is after check-in”: 2 rows of 20 break it, and the column checks already catch 1 of them."


# ── The rule agent: propose, test, revise, submit ──

def text(words):
    return SimpleNamespace(type="text", text=words)


def tool(name, inputs, call_id):
    return SimpleNamespace(type="tool_use", name=name, input=inputs, id=call_id)


def scripted_claude(monkeypatch, replies):
    """Stands in for Claude: each request gets the next scripted reply. Returns the requests made."""
    requests = []

    def client(api_key=None, max_retries=None):
        def create(**request):
            requests.append({**request, "messages": list(request["messages"]), "api_key": api_key})
            return SimpleNamespace(content=replies[len(requests) - 1])
        return SimpleNamespace(messages=SimpleNamespace(create=create))

    monkeypatch.setattr(agent, "claude_client", client)
    return requests


def results_sent(request) -> dict:
    """The tool results in the last message of a request, by call id."""
    return {r["tool_use_id"]: json.loads(r["content"]) for r in request["messages"][-1]["content"]}


BACKWARDS = {**AFTER, "column": "check_in", "other": "check_out", "description": "Check-in is after check-out"}
SAME_DAY_OK = {**AFTER, "op": ">=", "description": "Check-out is on or after check-in",
               "why": "Same-day check-outs look normal here, so it allows those."}


def test_the_agent_tests_its_guesses_reads_the_results_and_revises_before_submitting(monkeypatch):
    requests = scripted_claude(monkeypatch, [
        [SimpleNamespace(type="thinking"), text("Testing the date order and the total."),
         tool("test_rule", AFTER, "t1"), tool("test_rule", BACKWARDS, "t2"), tool("test_rule", TOTAL, "t3")],
        [text("One stay checks out the day it checks in; looking at it."), tool("look_at_rows", {"rows": [20]}, "l1"),
         tool("test_rule", SAME_DAY_OK, "t4")],
        [tool("submit_rules", {"rules": [SAME_DAY_OK, TOTAL]}, "s1")],
    ])
    steps = []
    rules = row_rules.find_rules(bookings(), SCHEMA, on_step=steps.append)

    assert rules == [SAME_DAY_OK, TOTAL]
    assert len(requests) == 3

    # Claude reads the code's verdicts, including that its backwards guess is wrong about this data.
    first = results_sent(requests[1])
    assert first["t1"]["rows_breaking_it"] == 2 and first["t1"]["verdict"] == "offered"
    assert first["t1"]["pattern"] == "1 of them have the same value in both columns"
    assert "probably wrong about this data" in first["t2"]["verdict"]
    assert first["t3"]["examples"] == ["Row 18: total is 250, but nights × rate is 300"]
    second = results_sent(requests[2])
    assert second["l1"] == [{"row": 20, **{c: str(v) for c, v in bookings().iloc[19].items()}}]
    assert second["t4"]["rows_breaking_it"] == 1

    # The person sees each step as it happens, in plain words.
    assert steps == [
        "Testing the date order and the total.",
        "Tested “Check-out is after check-in”: 2 rows of 20 break it; 1 of them have the same value in both columns.",
        "Tested “Check-in is after check-out”: 19 rows of 20 break it; 1 of them have the same value in both columns. "
        "More than 20% of rows break it, so it's probably wrong about this data.",
        "Tested “Total is nights × rate”: 1 row of 20 break it.",
        "One stay checks out the day it checks in; looking at it.",
        "Looked closely at row 20.",
        "Tested “Check-out is on or after check-in”: 1 row of 20 break it.",
        "Done: 2 rules held up.",
    ]
    # And what reaches the page is still decided by the code.
    offered = row_rules.test_proposals(bookings(), SCHEMA, rules)
    assert [s["why"] for s in offered] == ["Same-day check-outs look normal here, so it allows those.", "That's how it's charged."]


def test_claude_gets_a_summary_and_a_sample_never_the_whole_file(monkeypatch):
    requests = scripted_claude(monkeypatch, [[tool("submit_rules", {"rules": []}, "s1")]])
    df = pd.concat([bookings()] * 50, ignore_index=True)
    assert row_rules.find_rules(df, SCHEMA) == []
    brief = requests[0]["messages"][0]["content"]
    assert "1,000 rows" in brief
    assert brief.count("ann@x.com") < 40
    assert requests[0]["api_key"] is None
    assert [t["name"] for t in requests[0]["tools"]] == ["test_rule", "look_at_rows", "submit_rules"]


def test_the_last_round_has_to_submit(monkeypatch):
    keep_testing = [[tool("test_rule", AFTER, f"t{i}")] for i in range(row_rules.MAX_ROUNDS - 1)]
    requests = scripted_claude(monkeypatch, keep_testing + [[tool("submit_rules", {"rules": [AFTER]}, "s1")]])
    assert row_rules.find_rules(bookings(), SCHEMA) == [AFTER]
    assert len(requests) == row_rules.MAX_ROUNDS
    assert requests[-1]["tool_choice"] == {"type": "tool", "name": "submit_rules"}
    assert all(r["tool_choice"] == {"type": "auto"} for r in requests[:-1])


def test_tests_are_capped(monkeypatch):
    monkeypatch.setattr(row_rules, "MAX_TESTS", 3)
    requests = scripted_claude(monkeypatch, [
        [tool("test_rule", AFTER, f"t{i}") for i in range(5)],
        [tool("submit_rules", {"rules": []}, "s1")],
    ])
    row_rules.find_rules(bookings(), SCHEMA)
    sent = results_sent(requests[1])
    assert [("problem" in sent[f"t{i}"]) for i in range(5)] == [False, False, False, True, True]


def test_a_rule_that_cant_be_tested_says_why_so_claude_can_fix_it(monkeypatch):
    requests = scripted_claude(monkeypatch, [
        [tool("test_rule", {**AFTER, "other": "checkin"}, "t1"), tool("test_rule", {**AFTER, "other": "nights"}, "t2")],
        [tool("submit_rules", {"rules": []}, "s1")],
    ])
    steps = []
    row_rules.find_rules(bookings(), SCHEMA, on_step=steps.append)
    sent = results_sent(requests[1])
    assert sent["t1"] == {"problem": "no column named 'checkin'"}
    assert "two date columns or two number columns" in sent["t2"]["problem"]
    assert steps[0] == "Couldn't test “Check-out is after check-in”: no column named 'checkin'."


def test_rows_outside_the_file_arent_shown():
    shown, line = row_rules._look_at_rows(bookings(), [0, 21, "3", 2])
    assert [r["row"] for r in shown] == [2]
    assert line == "Looked closely at row 2."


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


def test_a_row_whose_other_column_is_already_flagged_is_left_to_that_flag():
    # Row 20 breaks the rule because its check_in is wrong, which the column check already flagged:
    # flagging its check_out too would point at the wrong cell.
    df, schema = caught_check_in()
    schema = schema.model_copy(update={"row_rules": [rule(AFTER)]})
    run_columns_clean(df, schema)
    tools.mark_remaining_violations("check_in", schema)
    result = json.loads(tools.check_row_rules(schema))
    assert (result["rules"][0]["rows_breaking_it"], result["marked"]) == (2, 1)
    assert {(e["row_index"], e["column"]) for e in tools.get_error_log()} == {(19, "check_in"), (18, "check_out")}
    assert tools.unreported_problems(schema) == {}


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


def stream(client, data) -> list[dict]:
    """The events the page reads from /suggest-rules, in order."""
    reply = client.post("/suggest-rules", data=data)
    assert reply.status_code == 200
    assert reply.headers["content-type"].startswith("text/event-stream")
    return [json.loads(chunk.removeprefix("data: ")) for chunk in reply.text.split("\n\n") if chunk.strip()]


def scripted_finder(calls):
    def find(df, schema, on_step=None, api_key=None):
        calls.append(len(df))
        on_step("Testing two rules.")
        on_step("Tested them.")
        return [AFTER, NIGHTS]
    return find


def test_the_page_gets_each_step_as_it_happens_then_the_rules_that_held_up(client, monkeypatch):
    calls = []
    monkeypatch.setattr(row_rules, "find_rules", scripted_finder(calls))
    events = stream(client, {"upload_id": upload(client), "schema_json": SCHEMA.model_dump_json()})
    assert events[:2] == [{"type": "step", "text": "Testing two rules."}, {"type": "step", "text": "Tested them."}]
    assert events[2]["type"] == "done"
    assert [s["description"] for s in events[2]["suggestions"]] == ["Check-out is after check-in", "Nights between 1 and 60"]
    assert len(events) == 3


def test_the_agent_runs_once_per_upload_and_opening_the_page_again_replays_it(client, monkeypatch):
    calls = []
    monkeypatch.setattr(row_rules, "find_rules", scripted_finder(calls))
    data = {"upload_id": upload(client), "schema_json": SCHEMA.model_dump_json()}
    stream(client, data)

    # Again, against the schema as it is now: the rules are tested again, the agent isn't asked again.
    schema = SCHEMA.model_copy(deep=True)
    schema.columns["nights"].max_value = 500
    again = stream(client, {**data, "schema_json": schema.model_dump_json()})
    assert [e["text"] for e in again if e["type"] == "step"] == ["Testing two rules.", "Tested them."]
    assert [s["description"] for s in again[-1]["suggestions"]] == ["Check-out is after check-in"]
    assert calls == [20]


def test_if_the_agent_fails_the_page_just_gets_no_suggestions(client, monkeypatch):
    def fail(df, schema, on_step=None, api_key=None):
        on_step("Testing a rule.")
        raise RuntimeError("overloaded")
    monkeypatch.setattr(row_rules, "find_rules", fail)
    events = stream(client, {"upload_id": upload(client), "schema_json": SCHEMA.model_dump_json()})
    assert events[-1]["suggestions"] == [] and "couldn't" in events[-1]["error"]
    # A failed attempt isn't kept, so opening the page again tries again.
    assert web._rule_proposals == {}


def test_someone_elses_upload_gets_not_found(client, monkeypatch):
    monkeypatch.setattr(row_rules, "find_rules", scripted_finder([]))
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
