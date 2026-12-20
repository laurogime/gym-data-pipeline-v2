"""Offline checks of synthetic Power BI inputs and proposed definitions.

These checks do not open Power BI, validate rendering, or execute DAX or M.
"""

import csv
import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import re

import pytest


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "powerbi"
CANDIDATES = ROOT / "powerbi" / "visual-candidates"
TABLES = ROOT / "powerbi" / "GymDashboard.SemanticModel" / "definition" / "tables"
PROJECT = ROOT / "powerbi" / "GymDashboard.pbip"
REPORT = ROOT / "powerbi" / "GymDashboard.Report"
MODEL = ROOT / "powerbi" / "GymDashboard.SemanticModel"


def read_json(path):
    """Parse a public project definition, failing if it is absent or malformed."""
    return json.loads(path.read_text(encoding="utf-8-sig"))


def assembled_visuals():
    """Read the visuals in the declared report page, without opening Desktop."""
    pages_dir = REPORT / "definition" / "pages"
    pages = read_json(pages_dir / "pages.json")
    return [
        (visual_file, read_json(visual_file))
        for page_name in pages["pageOrder"]
        for visual_file in sorted((pages_dir / page_name / "visuals").glob("*/visual.json"))
    ]


def general_properties(slicer, name):
    """Return values for a named slicer property, or an empty list when absent."""
    return [entry["properties"][name]
            for entry in slicer.get("objects", {}).get("general", [])
            if name in entry.get("properties", {})]


def model_members():
    """Collect declared columns and measures for static visual-reference checks."""
    members = {}
    for path in TABLES.glob("*.tmdl"):
        definitions = re.findall(
            r"^\s*(column|measure)\s+(?:'([^']+)'|([^\s=]+))",
            path.read_text(encoding="utf-8-sig"), re.MULTILINE,
        )
        members[path.stem] = {(kind, quoted or plain) for kind, quoted, plain in definitions}
    return members


def test_project_links_the_report_to_the_local_semantic_model():
    """Check the PBIP-to-report-to-model chain without loading the model."""
    project = read_json(PROJECT)
    reports = [artifact["report"]["path"] for artifact in project["artifacts"] if "report" in artifact]
    assert reports == [REPORT.name]
    assert (PROJECT.parent / reports[0]).resolve() == REPORT.resolve()
    definition = read_json(REPORT / "definition.pbir")
    relative_model = definition["datasetReference"]["byPath"]["path"]
    assert (REPORT / relative_model).resolve() == MODEL.resolve()
    assert (MODEL / "definition.pbism").is_file()
    assert (MODEL / "definition" / "model.tmdl").is_file()


def test_report_pages_and_visual_containers_are_complete():
    """Check the scaffold's PBIR layout and page references, not Desktop compatibility."""
    definition = REPORT / "definition"
    assert read_json(definition / "version.json")
    assert read_json(definition / "report.json")
    pages_dir = definition / "pages"
    pages = read_json(pages_dir / "pages.json")
    assert pages["pageOrder"]
    assert len(pages["pageOrder"]) == len(set(pages["pageOrder"]))
    assert pages["activePageName"] in pages["pageOrder"]
    for name in pages["pageOrder"]:
        assert read_json(pages_dir / name / "page.json")["name"] == name

    visuals = assembled_visuals()
    assert len(visuals) == 11
    assert len({visual["name"] for _, visual in visuals}) == 11
    assert all(path.parent.name == visual["name"] for path, visual in visuals)
    assert Counter(visual["visual"]["visualType"] for _, visual in visuals) == {
        "slicer": 3, "lineChart": 1, "clusteredBarChart": 1, "cardVisual": 5, "textbox": 1
    }
    for _, visual in visuals:
        position = visual["position"]
        assert position["x"] >= 0 and position["y"] >= 0
        assert position["height"] > 0 and position["width"] > 0


def test_assembled_visual_bindings_reference_declared_model_members():
    """Check every projected column and measure against the public TMDL definitions."""
    members = model_members()
    bindings = set()
    for _, visual in assembled_visuals():
        # A native title textbox has no model query.
        for state in visual["visual"].get("query", {}).get("queryState", {}).values():
            for projection in state["projections"]:
                for kind in ("Column", "Measure"):
                    if kind in projection["field"]:
                        field = projection["field"][kind]
                        entity = field["Expression"]["SourceRef"]["Entity"]
                        name = field["Property"]
                        assert (kind.lower(), name) in members[entity]
                        assert projection["queryRef"] == f"{entity}.{name}"
                        bindings.add((entity, name))
    # These are the user-facing controls and evidence fields, not implementation constants.
    assert {
        ("Exercises", "Exercise"), ("Weeks", "Week"),
        ("Progression", "reporting_date"), ("Metrics", "Weight kg"),
        ("Durations", "Session"), ("Metrics", "Duration minutes"),
        ("Metrics", "Empty message"), ("Metrics", "Week Range"),
        ("Metrics", "Publication UTC"),
    } <= bindings


def test_progression_keeps_desktop_saved_paired_reps_label():
    """Keep Desktop's native detail binding on the same Gold-backed point."""
    visual = next(v["visual"] for _, v in assembled_visuals() if v["visual"]["visualType"] == "lineChart")
    labels = visual["objects"]["labels"]
    settings = [entry["properties"] for entry in labels]
    assert any(p.get("show", {}).get("expr", {}).get("Literal", {}).get("Value") == "true" for p in settings)
    assert any(p.get("enableDetailDataLabel", {}).get("expr", {}).get("Literal", {}).get("Value") == "true"
               for p in settings)
    details = [p["dynamicLabelDetail"]["expr"]["Measure"] for p in settings if "dynamicLabelDetail" in p]
    assert len(details) == 1
    assert details[0]["Expression"]["SourceRef"]["Entity"] == "Metrics"
    assert details[0]["Property"] == "Reps"


def test_progression_uses_categorical_underlying_dates():
    """A categorical real-date axis avoids intermediate hourly labels in Desktop."""
    visual = next(v["visual"] for _, v in assembled_visuals()
                  if v["visual"]["visualType"] == "lineChart")
    axis = visual["objects"]["categoryAxis"]
    assert any(item["properties"].get("axisType", {}).get("expr", {}).get("Literal", {}).get("Value")
               == "'Categorical'" for item in axis)
    categories = visual["query"]["queryState"]["Category"]["projections"]
    assert [item["queryRef"] for item in categories] == ["Progression.reporting_date"]
    sorting = visual["query"]["sortDefinition"]["sort"]
    assert len(sorting) == 1 and sorting[0]["direction"] == "Ascending"
    column = sorting[0]["field"]["Column"]
    assert column["Expression"]["SourceRef"]["Entity"] == "Progression"
    assert column["Property"] == "reporting_date"
    progression = (TABLES / "Progression.tmdl").read_text(encoding="utf-8-sig")
    date_column = re.search(r"^\s*column reporting_date\s*$([\s\S]*?)(?=^\s*column |^\s*partition )",
                            progression, re.MULTILINE).group(1)
    assert re.search(r"^\s*formatString: mmm d, yyyy\s*$", date_column, re.MULTILINE | re.IGNORECASE)


def test_exercise_slicer_does_not_save_a_fixture_selection():
    """A stale synthetic selection must not prevent choosing a real reporting exercise."""
    slicer = next(v["visual"] for _, v in assembled_visuals()
                  if v["visual"]["visualType"] == "slicer"
                  and v["visual"]["query"]["queryState"]["Values"]["projections"][0]["queryRef"]
                  == "Exercises.Exercise")
    assert general_properties(slicer, "filter") == []


def test_slicer_search_is_saved_for_both_selectors():
    """Desktop's self-filter setting keeps native search enabled for both selectors."""
    slicers = [v["visual"] for _, v in assembled_visuals() if v["visual"]["visualType"] == "slicer"]
    assert len(slicers) == 3
    for slicer in slicers:
        settings = general_properties(slicer, "selfFilterEnabled")
        assert len(settings) == 1
        assert settings[0]["expr"]["Literal"]["Value"] == "true"


def test_selectors_are_single_select_and_use_the_intended_fields():
    """Independent selectors prevent ambiguous exercise and historical-week contexts."""
    slicers = [v["visual"] for _, v in assembled_visuals() if v["visual"]["visualType"] == "slicer"]
    fields = set()
    for slicer in slicers:
        selection = slicer["objects"]["selection"][0]["properties"]["singleSelect"]
        assert selection["expr"]["Literal"]["Value"] == "true"
        projections = slicer["query"]["queryState"]["Values"]["projections"]
        fields.update(projection["queryRef"] for projection in projections)
    assert fields == {"Exercises.Exercise", "Weeks.Week", "Periods.Period"}


def test_week_selector_saves_the_explicit_current_week_choice():
    """A new report opens on Current week while allowing a user to select history."""
    slicers = [v["visual"] for _, v in assembled_visuals() if v["visual"]["visualType"] == "slicer"]
    slicer = next(s for s in slicers if s["query"]["queryState"]["Values"]["projections"][0]["queryRef"]
                  == "Weeks.Week")
    filters = general_properties(slicer, "filter")
    assert len(filters) == 1
    saved_filter = filters[0]["filter"]
    assert saved_filter["From"][0]["Entity"] == "Weeks"
    condition = saved_filter["Where"][0]["Condition"]["In"]
    assert condition["Expressions"][0]["Column"]["Property"] == "Week"
    assert condition["Values"] == [[{"Literal": {"Value": "'Current week'"}}]]


def test_period_selector_saves_weekly_as_the_visible_choice():
    """The initial slicer label should agree with the Weekly calculation default."""
    slicer = next(v['visual'] for _, v in assembled_visuals()
                  if v['visual']['visualType'] == 'slicer'
                  and v['visual']['query']['queryState']['Values']['projections'][0]['queryRef'] == 'Periods.Period')
    filters = general_properties(slicer, 'filter')
    assert len(filters) == 1
    saved = filters[0]['filter']
    assert saved['From'][0]['Entity'] == 'Periods'
    condition = saved['Where'][0]['Condition']['In']
    assert condition['Expressions'][0]['Column']['Property'] == 'Period'
    assert condition['Values'] == [[{'Literal': {'Value': "'Weekly'"}}]]


def test_card_titles_and_room_for_critical_text():
    """Keep card purposes distinct and allow room for full messages and dates."""
    visuals = {v['name']: v for _, v in assembled_visuals()}
    titles = {5: 'PROGRESSION STATUS', 6: 'DURATION WEEK  |  Philippine time',
              7: 'LAST GOLD PUBLICATION  |  UTC', 10: 'PROGRESSION PERIOD  |  Philippine time',
              11: 'Estimated daily workout duration'}
    for number, title in titles.items():
        card = visuals[f'{number:020}']
        props = card['visual']['visualContainerObjects']['title'][0]['properties']
        assert props['text']['expr']['Literal']['Value'] == f"'{title}'"
        assert card['position']['width'] >= (336 if number == 6 else 500)
        assert card['position']['y'] + card['position']['height'] <= 720
    assert visuals[f'{5:020}']['position']['x'] + visuals[f'{5:020}']['position']['width'] <= visuals[f'{10:020}']['position']['x']
    assert visuals[f'{11:020}']['position']['x'] + visuals[f'{11:020}']['position']['width'] <= visuals[f'{7:020}']['position']['x']


def test_kpi_format_distinguishes_integer_and_fractional_minutes():
    """A whole minute has no dangling decimal; fractions and N/A remain explicit."""
    metrics = (TABLES / 'Metrics.tmdl').read_text(encoding='utf-8-sig')
    measure = re.search(r"^\s*measure 'Average daily duration' = (.+)$", metrics, re.MULTILINE).group(1)
    assert 'ROUND(DIVIDE(seconds, days * 60), 2)' in measure
    assert 'IF(minutes = INT(minutes), FORMAT(minutes, "0"), FORMAT(minutes, "0.00"))' in measure
    assert '"N/A"' in measure
    assert f'{60:.0f} min' == '60 min'
    assert f'{60.25:.2f} min' == '60.25 min'


def test_week_order_puts_current_then_history_then_future():
    """Check the ordering expression and independent dates spanning New Year."""
    weeks = (TABLES / "Weeks.tmdl").read_text(encoding="utf-8-sig")
    assert "sortByColumn: sort_key" in weeks
    assert '"Week", "Current week", "sort_key", 0' in weeks
    assert "IF(weekDate = currentWeek, 1" in weeks
    assert "IF(weekDate < currentWeek, 1 + currentWeek - weekDate" in weeks
    assert "10000000 + weekDate - currentWeek" in weeks
    assert "WEEKDAY(localToday, 2)" in weeks

    # Compare explicit cases without executing or claiming to test the DAX engine.
    current = date(2025, 12, 29)
    dated = [date(2026, 1, 12), date(2025, 12, 15), date(2026, 1, 5),
             current, date(2025, 12, 22)]
    def sort_key(day):
        delta = (day - current).days
        return 1 if delta == 0 else 1 - delta if delta < 0 else 10_000_000 + delta
    assert sorted(dated, key=sort_key) == [
        date(2025, 12, 29), date(2025, 12, 22), date(2025, 12, 15),
        date(2026, 1, 5), date(2026, 1, 12),
    ]


def test_week_range_and_empty_messages_have_explicit_safe_definitions():
    """Static checks catch literal-format and misleading zero-message regressions."""
    metrics = (TABLES / "Metrics.tmdl").read_text(encoding="utf-8-sig")
    definitions = dict(re.findall(r"^\s*measure\s+'([^']+)'\s*=\s*(.+)$", metrics, re.MULTILINE))
    week = definitions["Selected Week"]
    assert 'choice = "Current week"' in week
    assert "UTCNOW() + TIME(8, 0, 0)" in week
    assert "WEEKDAY(localToday, 2)" in week
    assert "SELECTEDVALUE(Weeks[week_start])" in week
    week_range = definitions["Week Range"]
    assert 'FORMAT(weekDate, "mmm d, yyyy")' in week_range
    assert 'FORMAT(weekDate + 6, "mmm d, yyyy")' in week_range
    assert "yyyy-MM-dd" not in week_range
    empty = definitions["Empty message"]
    assert '"Select one exercise."' in empty
    assert '"No qualifying sessions for this exercise this week."' in empty
    assert empty.endswith(', "")')


def test_session_minutes_ignore_exercise_and_exclude_invalid_durations():
    """Duration is a week-level, valid-session measure rather than an exercise measure."""
    metrics = (TABLES / "Metrics.tmdl").read_text(encoding="utf-8-sig")
    duration = re.search(r"^\s*measure 'Duration minutes' = (.+)$", metrics, re.MULTILINE).group(1)
    assert 'Durations[duration_status] = "VALID"' in duration
    assert "SELECTEDVALUE(Durations[duration_seconds])" in duration
    assert "TREATAS({weekDate}, Durations[week_start])" in duration
    assert "Exercises[" not in duration
    assert re.search(r",\s*60\)", duration)


def test_registered_theme_file_resolves_from_report_definition():
    """The reusable theme is part of the public project, not a machine-local cache."""
    report = read_json(REPORT / "definition" / "report.json")
    theme_name = report["themeCollection"]["customTheme"]["name"]
    packages = [package for package in report["resourcePackages"] if package["name"] == "RegisteredResources"]
    items = [item for package in packages for item in package["items"] if item["name"] == theme_name]
    assert len(items) == 1
    theme = read_json(REPORT / "StaticResources" / "RegisteredResources" / items[0]["path"])
    assert theme["name"]


def test_duration_uses_one_bar_per_session_instead_of_day_or_uuid():
    """The session label keeps same-day workouts separate without exposing full IDs."""
    visual = next(v["visual"] for _, v in assembled_visuals()
                  if v["visual"]["visualType"] == "clusteredBarChart")
    states = visual["query"]["queryState"]
    category = [p["queryRef"] for p in states["Category"]["projections"]]
    values = [p["queryRef"] for p in states["Y"]["projections"]]
    assert category == ["Durations.Session"]
    assert values == ["Metrics.Duration minutes"]


def test_baseline_contains_the_owner_observed_historical_point():
    """The documented 57 kg, 6 reps result comes from the unchanged fixture pair."""
    rows = read_rows("baseline", "daily_exercise_progression")
    historical = [row for row in rows if row["reporting_date"] == "2026-01-05"
                  and not row["relative_day"] and row["exercise_name"] == "Bench press"]
    assert [(Decimal(row["weight_kg"]), int(row["reps"])) for row in historical] == [(Decimal("57"), 6)]


def test_project_uses_synthetic_mode_by_default():
    """A newly opened project must not default to a live database connection."""
    expressions = (MODEL / "definition" / "expressions.tmdl").read_text(encoding="utf-8-sig")
    assert re.search(r'^expression DataMode\s*=\s*"Synthetic"(?=\s|$)', expressions, re.MULTILINE)


def test_model_does_not_convert_refresh_errors_to_nulls():
    """Preserve explicit failures when publication time-zone information is absent."""
    model = (MODEL / "definition" / "model.tmdl").read_text(encoding="utf-8-sig")
    assert not re.search(r"^\s*returnErrorValuesAsNull\b", model, re.MULTILINE)


@pytest.mark.parametrize("table, expression, fixture", [
    ("Progression", "SyntheticBaselineProgression", "daily_exercise_progression"),
    ("Durations", "SyntheticBaselineDurations", "workout_duration"),
    ("Publication", "SyntheticBaselinePublication", "publication_state"),
])
def test_embedded_default_matches_public_synthetic_fixture(table, expression, fixture):
    """Keep the self-contained default consistent with its independently reviewable CSV."""
    definitions = (MODEL / "definition" / "expressions.tmdl").read_text(encoding="utf-8-sig")
    match = re.search(rf'^expression {expression} = "((?:""|[^"])*)"\s*$', definitions, re.MULTILINE)
    assert match is not None
    # Decode only the escapes used by these embedded M strings, not arbitrary M code.
    embedded = match.group(1).replace('""', '"').replace("#(lf)", "\n").replace("#(#)", "#")
    fixture_text = (FIXTURES / "baseline" / f"{fixture}.csv").read_text(encoding="utf-8-sig").rstrip("\n")
    assert embedded == fixture_text

    # Verify the safe branch is explicitly wired to the embedded fixture; no database is opened here.
    definition = (TABLES / f"{table}.tmdl").read_text(encoding="utf-8-sig")
    assert f'if DataMode = "Synthetic" then' in definition
    assert f'Text.ToBinary({expression})' in definition
    assert 'else if DataMode = "SyntheticFiles" then' in definition
    assert 'else if DataMode = "PostgreSQL" then' in definition


def read_rows(scenario, source):
    """Read the named public synthetic CSV; missing or malformed files fail the test."""
    with (FIXTURES / scenario / f"{source}.csv").open(encoding="utf-8-sig", newline="") as source_file:
        return list(csv.DictReader(source_file))


def candidate_definitions():
    """Load each proposed visual as JSON without launching Power BI Desktop."""
    return [json.loads(path.read_text(encoding="utf-8-sig")) for path in sorted(CANDIDATES.glob("*/visual.json"))]


def test_visual_candidates_are_json_and_have_distinct_names():
    """Catch missing, duplicate or malformed draft visuals before Desktop assembly."""
    visuals = candidate_definitions()
    assert len(visuals) == 7
    assert len({visual["name"] for visual in visuals}) == len(visuals)
    assert all(visual["$schema"].endswith("/visualContainer/2.0.0/schema.json") for visual in visuals)
    assert Counter(visual["visual"]["visualType"] for visual in visuals) == {
        "slicer": 2, "lineChart": 1, "tableEx": 1, "cardVisual": 3
    }


def test_progression_candidate_references_gold_weight_and_date():
    """The line candidate binds to the imported point and never a separate reps aggregate."""
    chart = next(v for v in candidate_definitions() if v["visual"]["visualType"] == "lineChart")
    query = chart["visual"]["query"]["queryState"]
    assert query["Category"]["projections"][0]["queryRef"] == "Progression.reporting_date"
    assert query["Y"]["projections"][0]["queryRef"] == "Metrics.Weight kg"


def test_candidate_field_references_exist_in_model_definitions():
    """Catch misspelled draft visual bindings without claiming TMDL validity."""
    members = {}
    for path in TABLES.glob("*.tmdl"):
        definitions = re.findall(r"^\s*(column|measure)\s+(?:'([^']+)'|([^\s=]+))", path.read_text(encoding="utf-8-sig"), re.MULTILINE)
        members[path.stem] = {(kind, quoted or plain) for kind, quoted, plain in definitions}

    for candidate in candidate_definitions():
        states = candidate["visual"]["query"]["queryState"]
        for state in states.values():
            for projection in state["projections"]:
                for kind in ("Column", "Measure"):
                    if kind in projection["field"]:
                        field = projection["field"][kind]
                        entity = field["Expression"]["SourceRef"]["Entity"]
                        assert (kind.lower(), field["Property"]) in members[entity]
                        assert projection["queryRef"] == f"{entity}.{field['Property']}"


@pytest.mark.parametrize("scenario", ["baseline", "corrected", "checkbox_only"])
def test_fixture_gold_rows_have_unique_session_and_daily_keys(scenario):
    """Daily progression and session durations must not silently duplicate source keys."""
    progression = read_rows(scenario, "daily_exercise_progression")
    durations = read_rows(scenario, "workout_duration")
    assert progression and durations
    daily_keys = [(row["exercise_id"], row["reporting_date"], row["relative_day"]) for row in progression]
    assert len(daily_keys) == len(set(daily_keys))
    session_keys = [row["workout_session_id"] for row in durations]
    assert len(session_keys) == len(set(session_keys))


@pytest.mark.parametrize("scenario", ["baseline", "corrected", "checkbox_only"])
def test_fixture_durations_preserve_nulls_for_non_valid_sessions(scenario):
    """Fixtures expose both valid duration and excluded quality classes without zero substitution."""
    durations = read_rows(scenario, "workout_duration")
    valid = [row for row in durations if row["duration_status"] == "VALID"]
    excluded = [row for row in durations if row["duration_status"] != "VALID"]
    assert len(valid) >= 2 and excluded
    assert all(row["duration_seconds"] and float(row["duration_seconds"]) > 0 for row in valid)
    assert all(not row["duration_seconds"] for row in excluded)


def test_fixture_data_uses_only_fictional_identifiers():
    """Limit shared UUIDs to the deliberately recognizable synthetic namespace."""
    # Synthetic fixtures are public; arbitrary real-looking IDs must not creep in.
    pattern = re.compile(r"^(?:00000000|10000000)-0000-4000-8000-0000000000[0-9]{2}$")
    for scenario in ("baseline", "corrected", "checkbox_only"):
        for source in ("daily_exercise_progression", "workout_duration"):
            for row in read_rows(scenario, source):
                for key in ("workout_session_id", "exercise_id"):
                    if key in row:
                        assert pattern.fullmatch(row[key]), f"Unexpected synthetic identifier in {scenario}/{source}"


def test_fixture_contains_distinct_exercises_with_the_same_name():
    """Name collisions must be available to expose an incorrect name-only slicer."""
    rows = read_rows("baseline", "daily_exercise_progression")
    bench = {row["exercise_id"] for row in rows if row["exercise_name"] == "Bench press"}
    assert len(bench) >= 2


def test_exercise_labels_keep_identity_and_only_disambiguate_namesakes():
    """Inspect the label safeguards without claiming to execute calculated-table DAX."""
    exercises = (TABLES / "Exercises.tmdl").read_text(encoding="utf-8-sig")
    assert "Progression[exercise_id]" in exercises
    assert "COUNTROWS(nameItems) > 1" in exercises
    assert "RIGHT(currentId, 8)" in exercises
    assert "FILTER(Items, COALESCE([DisplayName], \"Unnamed exercise\") = currentName)" in exercises
    assert "FILTER(nameItems, RIGHT(Progression[exercise_id], 8) = idSuffix)" in exercises
    assert "COUNTROWS(suffixItems) > 1" in exercises
    assert '"Exercise"' in exercises
    # The deterministic suffix is scoped to each namesake rather than a global rank.
    assert "FILTER(suffixItems, Progression[exercise_id] <= currentId)" in exercises
    assert "Progression[exercise_id] <= currentId" not in exercises.split("VAR suffixItems", 1)[0]
    # Check the explicit safeguards; DAX itself still needs Desktop execution.
    assert "VAR baseLabel" in exercises
    assert "VAR conflictsWithName" in exercises
    assert "VAR availableSuffix" in exercises
    assert "GENERATESERIES(1, COUNTROWS(Items) + 1)" in exercises
    assert 'COALESCE([DisplayName], "Unnamed exercise") = candidate' in exercises

    relationship = (MODEL / "definition" / "relationships.tmdl").read_text(encoding="utf-8-sig")
    assert "fromColumn: Progression.exercise_id" in relationship
    assert "toColumn: Exercises.exercise_id" in relationship


def test_exercise_label_collision_examples_are_unambiguous():
    """Independently spell out the required literal-name collision outcomes."""
    # These fictional values express expectations; this does not execute DAX.
    literal_names = {"Bench press", "Bench press · 00000001", "Bench press · 00000001 (1)"}
    duplicate_bases = ["Bench press · 00000001", "Bench press · 00000002"]
    def expected_label(base):
        """Return the expected fictional label after avoiding reserved names."""
        if base not in literal_names:
            return base
        return next(f"{base} ({n})" for n in range(1, len(literal_names) + 2)
                    if f"{base} ({n})" not in literal_names)
    labels = [expected_label(base) for base in duplicate_bases]
    assert labels == ["Bench press · 00000001 (2)", "Bench press · 00000002"]
    assert len(set(labels) | literal_names) == len(labels) + len(literal_names)
    literal_names.add("Unrelated exercise")
    assert [expected_label(base) for base in duplicate_bases] == labels


def test_fixture_keeps_daily_winning_weight_and_reps_together():
    """Use independently specified P3/P5 points, including the non-obvious reps winner."""
    rows = read_rows("baseline", "daily_exercise_progression")
    pairs = {(row["relative_day"], Decimal(row["weight_kg"]), int(row["reps"])) for row in rows}
    assert ("4", Decimal("60"), 10) in pairs
    assert ("5", Decimal("62.5"), 5) in pairs
    assert ("5", Decimal("62.5"), 10) not in pairs


def test_fixture_keeps_separate_sessions_on_one_day():
    """Two valid sessions on the same local day must remain distinct rows."""
    rows = read_rows("baseline", "workout_duration")
    same_day = [row for row in rows if row["relative_day"] == "0" and row["duration_status"] == "VALID"]
    assert {Decimal(row["duration_seconds"]) for row in same_day} >= {Decimal("1800"), Decimal("2400")}
    assert len({row["workout_session_id"] for row in same_day}) >= 2


def test_fixture_contains_sunday_and_monday_in_distinct_weeks():
    """Fixed Gold dates make the expected Philippine week boundary reviewable."""
    rows = read_rows("baseline", "daily_exercise_progression")
    fixed = {(date.fromisoformat(row["reporting_date"]), date.fromisoformat(row["week_start"]))
             for row in rows if not row["relative_day"]}
    sunday = date(2026, 1, 4)
    monday = date(2026, 1, 5)
    assert (sunday, date(2025, 12, 29)) in fixed
    assert (monday, monday) in fixed
    assert monday - sunday == timedelta(days=1)


def test_fixture_contains_historical_data_and_an_empty_exercise_week():
    """A historical-only exercise provides a current-week empty-state scenario."""
    rows = read_rows("baseline", "daily_exercise_progression")
    historical_ids = {row["exercise_id"] for row in rows if row["exercise_name"] == "Historical only"}
    assert len(historical_ids) == 1
    assert all(not row["relative_day"] for row in rows if row["exercise_id"] in historical_ids)


def test_synthetic_publication_timestamp_is_timezone_aware():
    """A publication timestamp is not the same evidence as an import refresh time."""
    rows = read_rows("baseline", "publication_state")
    assert len(rows) == 1
    published = datetime.fromisoformat(rows[0]["published_at"])
    assert published.utcoffset() == timedelta(0)


def test_publication_query_requests_explicit_utc_and_rejects_missing_zones():
    """Static guards prevent treating an unzoned connector timestamp as UTC."""
    publication = (TABLES / "Publication.tmdl").read_text(encoding="utf-8-sig")
    assert 'pg_typeof(published_at)' in publication
    assert "'timestamptz'::regtype" in publication
    assert "published_at AT TIME ZONE 'UTC'" in publication
    assert "|| '+00:00'" in publication
    assert "DateTimeZone.FromText" in publication
    assert "HasOffset or HasUtcMarker" in publication
    assert 'else error "Publication timestamp requires an explicit time zone."' in publication
    assert "DateTimeZone.SwitchZone(_, 0)" in publication
    assert 'if _ is datetimezone then' in publication
    assert 'else error' in publication
    # A real offset is eight hours ahead of UTC, including across the date boundary.
    local = datetime.fromisoformat("2026-01-05T00:00:00+08:00")
    assert local.astimezone(timezone.utc).isoformat() == "2026-01-04T16:00:00+00:00"


def test_recorded_source_instants_straddle_manila_week_boundary():
    """P2's source instants must actually map to consecutive Philippine weeks."""
    with (FIXTURES / "session_evidence.csv").open(encoding="utf-8-sig", newline="") as file:
        rows = [row for row in csv.DictReader(file) if row["case"] == "P2"]
    assert len(rows) == 2
    local = [datetime.fromisoformat(row["session_created_at_utc"].replace("Z", "+00:00"))
             .astimezone(timezone(timedelta(hours=8))) for row in rows]
    assert [value.isoformat() for value in local] == [
        "2026-01-04T23:59:00+08:00", "2026-01-05T00:00:00+08:00"
    ]
    assert [row["week_start"] for row in rows] == ["2025-12-29", "2026-01-05"]


@pytest.mark.parametrize("case, expected", [
    ("P3", (Decimal("60"), 10)),
    ("P5", (Decimal("62.5"), 5)),
])
def test_source_evidence_contains_correctly_paired_daily_winner(case, expected):
    """P3/P5 candidates include both sessions, so the winning pair is independently checkable."""
    with (FIXTURES / "session_evidence.csv").open(encoding="utf-8-sig", newline="") as file:
        rows = [row for row in csv.DictReader(file) if row["case"] == case]
    assert len(rows) == 2
    assert len({row["local_reporting_date"] for row in rows}) == 1
    pairs = [(Decimal(row["weight_kg"]), int(row["reps"])) for row in rows]
    assert max(pairs) == expected
    winner = [row for row in rows if row["expected_daily_winner"] == "true"]
    assert len(winner) == 1
    assert (Decimal(winner[0]["weight_kg"]), int(winner[0]["reps"])) == expected
    if case == "P5":
        # Independent maxima would fabricate 62.5 kg x 10 reps in this scenario.
        assert (max(weight for weight, _ in pairs), max(reps for _, reps in pairs)) not in pairs


def test_fixture_correction_and_checkbox_only_leave_expected_current_rows():
    """N1 changes one current pair; N4 changes no Gold progression or duration row."""
    before = read_rows("baseline", "daily_exercise_progression")
    corrected = read_rows("corrected", "daily_exercise_progression")
    checkbox = read_rows("checkbox_only", "daily_exercise_progression")
    assert len(before) == len(corrected) == len(checkbox)
    changed = [(old, new) for old, new in zip(before, corrected) if old != new]
    assert len(changed) == 1
    old, new = changed[0]
    assert (old["weight_kg"], old["reps"]) == ("100", "5")
    assert (new["weight_kg"], new["reps"]) == ("90", "5")
    assert {key: value for key, value in old.items() if key != "weight_kg"} == {
        key: value for key, value in new.items() if key != "weight_kg"
    }
    assert checkbox == corrected
    assert read_rows("checkbox_only", "workout_duration") == read_rows("corrected", "workout_duration")


def test_fixture_publication_changes_to_support_manual_refresh_check():
    """Known timestamps distinguish refresh after correction from unchanged checkbox data."""
    values = [read_rows(scenario, "publication_state")[0]["published_at"]
              for scenario in ("baseline", "corrected", "checkbox_only")]
    assert values == ["2026-01-07T01:00:00+00:00", "2026-01-07T02:00:00+00:00", "2026-01-07T02:00:00+00:00"]


APPROVED_POSTGRES_BRANCHES = {
    "Progression": 'PostgreSQL.Database(DatabaseServer, DatabaseName){[Schema="gold", Item="daily_exercise_progression"]}[Data]',
    "Durations": 'PostgreSQL.Database(DatabaseServer, DatabaseName){[Schema="gold", Item="workout_duration"]}[Data]',
    "Publication": '''Table.TransformColumns(
        PostgreSQL.Database(
            DatabaseServer,
            DatabaseName,
            [Query = "
                SELECT
                    CASE
                        WHEN pg_typeof(published_at) = 'timestamptz'::regtype
                        THEN to_char(
                            published_at AT TIME ZONE 'UTC',
                            'YYYY-MM-DD""T""HH24:MI:SS.US'
                        ) || '+00:00'
                    END AS published_at
                FROM gold.publication_state
            "]
        ),
        {{"published_at", DateTimeZone.FromText, type datetimezone}}
    )''',
}


def approved_postgres_contract(definitions):
    """Return whether named model definitions match the approved import branches.

    Missing branches, extra connectors, or changed text return False; this is not a SQL parser.
    """
    connector = re.compile(r"\b(?:PostgreSQL\.Database|Sql\.Database|Odbc\.(?:Query|DataSource)|Value\.NativeQuery)\s*\(", re.I)
    for name, definition in definitions.items():
        calls = connector.findall(definition)
        if name not in APPROVED_POSTGRES_BRANCHES:
            if calls:
                return False
            continue
        if len(calls) != 1 or not calls[0].lower().startswith("postgresql.database"):
            return False
        branches = re.findall(r'else if DataMode = "PostgreSQL" then\s*(.*?)\s*else error "DataMode must be Synthetic, SyntheticFiles, or PostgreSQL\."', definition, re.S)
        if len(branches) != 1:
            return False
        # Ignore indentation, but preserve line contents and whitespace in SQL literals.
        def normalize(text):
            """Return the branch with indentation removed from each line."""
            return "\n".join(line.strip() for line in text.strip().splitlines())
        if normalize(branches[0]) != normalize(APPROVED_POSTGRES_BRANCHES[name]):
            return False
    return set(APPROVED_POSTGRES_BRANCHES) <= set(definitions)


def test_import_tables_reference_only_the_three_approved_gold_objects():
    """Reject extra sources by matching each complete approved PostgreSQL branch."""
    definitions = {path.stem: path.read_text(encoding="utf-8-sig") for path in TABLES.glob("*.tmdl")}
    assert approved_postgres_contract(definitions)


@pytest.mark.parametrize("additional_sql", [
    " JOIN bronze.unapproved b ON true",
    " CROSS JOIN bronze.unapproved",
    ", bronze.unapproved",
    " WHERE EXISTS (SELECT 1 FROM bronze.unapproved)",
    "; SELECT * FROM bronze.unapproved",
])
def test_postgres_contract_rejects_additional_source_references(additional_sql):
    """Each query change is rejected, including forms missed by a FROM-only scan."""
    definitions = {path.stem: path.read_text(encoding="utf-8-sig") for path in TABLES.glob("*.tmdl")}
    original = "FROM gold.publication_state"
    assert original in definitions["Publication"]
    definitions["Publication"] = definitions["Publication"].replace(original, original + additional_sql)
    assert not approved_postgres_contract(definitions)


@pytest.mark.parametrize("extra", [
    'PostgreSQL.Database(DatabaseServer, DatabaseName)',
    'Sql.Database(DatabaseServer, DatabaseName)',
    'Value.NativeQuery(x, "SELECT * FROM bronze.unapproved")',
    'Odbc.Query(x, "SELECT * FROM bronze.unapproved")',
])
def test_postgres_contract_rejects_extra_connectors(extra):
    """An extra connector or native query must not bypass the approved branches."""
    definitions = {path.stem: path.read_text(encoding="utf-8-sig") for path in TABLES.glob("*.tmdl")}
    definitions["Publication"] += "\n" + extra
    assert not approved_postgres_contract(definitions)


def test_postgres_contract_preserves_spaces_inside_sql_literals():
    """Whitespace within a SQL literal changes the approved query's meaning."""
    definitions = {path.stem: path.read_text(encoding="utf-8-sig") for path in TABLES.glob("*.tmdl")}
    definitions["Publication"] = definitions["Publication"].replace("'UTC'", "'U TC'")
    assert not approved_postgres_contract(definitions)


@pytest.mark.parametrize("table", ["Progression", "Durations"])
def test_fixture_anchor_is_not_a_required_gold_column(table):
    """The synthetic date anchor must not become a field required from PostgreSQL."""
    definition = (TABLES / f"{table}.tmdl").read_text(encoding="utf-8-sig")
    assert not re.search(r"^\s*column\s+relative_day\b", definition, re.MULTILINE)
    assert '"relative_day"' in definition  # The fixture can still anchor synthetic dates.
    assert 'Table.RemoveColumns(Anchored, {"reporting_date", "week_start", "relative_day"})' in definition


def test_progression_controls_and_weekly_duration_are_separate():
    """Check disconnected controls and bindings; this does not execute DAX."""
    periods = (TABLES / "Periods.tmdl").read_text(encoding="utf-8-sig")
    metrics = (TABLES / "Metrics.tmdl").read_text(encoding="utf-8-sig")
    relationships = (MODEL / "definition" / "relationships.tmdl").read_text(encoding="utf-8-sig")
    for name in ("Weekly", "Monthly", "3 months", "6 months", "All time", "Latest exercise week"):
        assert f'"{name}"' in periods
    assert "Periods." not in relationships and "Weeks." not in relationships.replace("Weeks.week_start", "")
    assert 'SELECTEDVALUE(Periods[Period], "Weekly")' in metrics
    assert "UTCNOW() + TIME(8, 0, 0)" in metrics
    assert 'REMOVEFILTERS(Progression[reporting_date])' in metrics
    assert 'EDATE(DATE(YEAR(todayPH), MONTH(todayPH), 1), -2)' in metrics
    assert 'EDATE(DATE(YEAR(todayPH), MONTH(todayPH), 1), -5)' in metrics
    assert 'KEEPFILTERS(Progression[reporting_date] >= startDate)' in metrics
    assert 'KEEPFILTERS(Progression[reporting_date] <= endDate)' in metrics
    duration = re.search(r"^\s*measure 'Average daily duration' = (.+)$", metrics, re.MULTILINE).group(1)
    assert 'Durations[duration_status] = "VALID"' in duration
    assert 'NOT ISBLANK(Durations[reporting_date])' in duration
    assert 'NOT ISBLANK(Durations[duration_seconds])' in duration
    assert 'DISTINCT(SELECTCOLUMNS(validRows, "Training date", Durations[reporting_date]))' in duration
    assert 'DIVIDE(seconds, days * 60)' in duration and '"N/A"' in duration
    assert 'Periods[' not in duration and 'Exercises[' not in duration
    bindings = {p['queryRef'] for _, v in assembled_visuals()
                for state in v['visual'].get('query', {}).get('queryState', {}).values()
                for p in state['projections']}
    assert {'Periods.Period', 'Metrics.Progression range', 'Metrics.Average daily duration'} <= bindings


@pytest.mark.parametrize("today,expected", [
    (date(2026, 12, 18), (date(2026, 12, 14), date(2026, 12, 20), date(2026, 12, 1), date(2026, 10, 1), date(2026, 7, 1))),
    (date(2027, 1, 1), (date(2026, 12, 28), date(2027, 1, 3), date(2027, 1, 1), date(2026, 11, 1), date(2026, 8, 1))),
])
def test_simulated_calendar_periods(today, expected):
    """Calculate approved calendar examples independently; no DAX engine is used."""
    def month_start(months_back):
        month_index = today.year * 12 + today.month - 1 - months_back
        return date(month_index // 12, month_index % 12 + 1, 1)
    monday = today - timedelta(days=today.weekday())
    assert (monday, monday + timedelta(days=6), month_start(0), month_start(2), month_start(5)) == expected


def test_simulated_philippine_boundary():
    """UTC instants on either side of Philippine midnight belong to distinct weeks."""
    manila = timezone(timedelta(hours=8))
    sunday = datetime(2026, 12, 13, 15, 59, tzinfo=timezone.utc).astimezone(manila).date()
    monday = datetime(2026, 12, 13, 16, 0, tzinfo=timezone.utc).astimezone(manila).date()
    assert (sunday, monday) == (date(2026, 12, 13), date(2026, 12, 14))
    assert sunday - timedelta(days=sunday.weekday()) != monday - timedelta(days=monday.weekday())


def test_simulated_daily_average_excludes_invalid_and_undated():
    """Two workouts on one date contribute to one divisor, without rounding seconds."""
    rows = [(date(2026, 12, 14), 'VALID', 2400), (date(2026, 12, 14), 'VALID', 1800),
            (date(2026, 12, 15), 'VALID', 3000), (date(2026, 12, 16), 'INVALID', 9999),
            (None, 'VALID', 9999), (date(2026, 12, 17), 'INSUFFICIENT_DATA', None)]
    valid = [(day, seconds) for day, status, seconds in rows if day and status == 'VALID' and seconds is not None]
    assert sum(seconds for _, seconds in valid) / (len({day for day, _ in valid}) * 60) == 60
    assert not [(day, seconds) for day, status, seconds in rows if day and status == 'VALID' and seconds is None]


def test_simulated_latest_week_uses_identity_and_preserves_zero():
    """Same-name identities have separate latest weeks, including a zero-weight point."""
    points = [('fictional-a', 'Same name', date(2026, 12, 7), Decimal('0'), 8),
              ('fictional-b', 'Same name', date(2026, 12, 14), Decimal('20'), 4)]
    def latest(identity):
        dates = [day for key, _, day, _, _ in points if key == identity]
        return max(dates, default=None)
    assert latest('fictional-a') == date(2026, 12, 7)
    assert latest('fictional-b') == date(2026, 12, 14)
    assert latest('fictional-c') is None
    assert [(weight, reps) for key, _, _, weight, reps in points if key == 'fictional-a'] == [(Decimal('0'), 8)]
    metrics = (TABLES / 'Metrics.tmdl').read_text(encoding='utf-8-sig')
    weight = re.search(r"^\s*measure 'Weight kg' = (.+)$", metrics, re.MULTILINE).group(1)
    assert 'HASONEVALUE(Exercises[exercise_id])' in weight
    assert 'SELECTEDVALUE(Progression[weight_kg])' in weight
    assert 'COALESCE' not in weight and '> 0' not in weight


def test_simulated_empty_valid_duration_has_no_average():
    """An empty valid-date set yields N/A rather than a fabricated zero."""
    rows = [(None, 'VALID', 60), (date(2026, 12, 15), 'INVALID', 120)]
    valid = [(day, seconds) for day, status, seconds in rows if day and status == 'VALID' and seconds is not None]
    assert valid == []
    assert ('N/A' if not valid else 'numeric') == 'N/A'


def test_enhancement_desktop_fixture_has_zero_and_daily_average():
    """The optional Desktop snapshot independently encodes the requested examples."""
    progression = read_rows('enhancements', 'daily_exercise_progression')
    assert any(Decimal(row['weight_kg']) == 0 and row['reps'] == '8' for row in progression)
    durations = read_rows('enhancements', 'workout_duration')
    valid = [row for row in durations if row['duration_status'] == 'VALID' and row['relative_day']]
    assert [int(row['duration_seconds']) for row in valid] == [2400, 1800, 3000]
    assert sum(int(row['duration_seconds']) for row in valid) / (len({row['relative_day'] for row in valid}) * 60) == 60


def test_enhancement_fixed_history_distinguishes_calendar_periods():
    """Independent December 18 expectations separate month ranges and years."""
    rows = read_rows('enhancements', 'daily_exercise_progression')
    history = {row['session_name']: date.fromisoformat(row['reporting_date'])
               for row in rows if row['session_name'] in {
                   'Fictional monthly', 'Fictional three months',
                   'Fictional six months', 'Fictional earlier year'}}
    assert all(row['exercise_name'] == 'Bench press' and row['relative_day'] == ''
               for row in rows if row['session_name'] in history)
    assert history == {'Fictional monthly': date(2026, 12, 5),
                       'Fictional three months': date(2026, 11, 9),
                       'Fictional six months': date(2026, 8, 10),
                       'Fictional earlier year': date(2025, 12, 5)}
    end = date(2026, 12, 18)
    assert {name for name, day in history.items() if date(2026, 12, 1) <= day <= end} == {'Fictional monthly'}
    assert {name for name, day in history.items() if date(2026, 10, 1) <= day <= end} == {'Fictional monthly', 'Fictional three months'}
    assert {name for name, day in history.items() if date(2026, 7, 1) <= day <= end} == {'Fictional monthly', 'Fictional three months', 'Fictional six months'}


def test_simulated_duration_is_unrounded_and_independent_of_progression():
    """Exercise, period and latest-week choices do not alter the selected week's duration."""
    rows = [('2026-12-14', 'VALID', 61), ('2026-12-14', 'VALID', 60),
            ('2026-12-15', 'VALID', 60), ('2026-12-16', 'INVALID', 9999)]
    valid = [(day, seconds) for day, status, seconds in rows if status == 'VALID']
    expected = Decimal(181) / Decimal(120)
    for exercise in ('fictional-a', 'fictional-b'):
        for period in ('Weekly', 'Monthly', '3 months', '6 months', 'All time', 'Latest exercise week'):
            assert exercise and period
            actual = Decimal(sum(seconds for _, seconds in valid)) / Decimal(60 * len({day for day, _ in valid}))
            assert actual == expected


def test_p4_incomplete_sets_fixture_describes_upstream_boundary():
    """The source evidence and empty Gold week are synthetic, not Desktop execution."""
    fixture = read_json(FIXTURES / 'p4-incomplete-sets.json')
    assert fixture['set_1_weight'] is not None and fixture['set_1_reps'] is None
    assert fixture['set_2_weight'] is None and fixture['set_2_reps'] is not None
    rows = [row for row in read_rows('baseline', 'daily_exercise_progression')
            if row['exercise_id'] == fixture['exercise_id']]
    assert rows and all(not row['relative_day'] for row in rows)
    assert fixture['expected_current_week_progression_rows'] == 0
