"""Offline orchestration tests with synthetic inputs and no external access."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
import importlib
import json
import socket

import pytest

from scripts import run_pipeline as pipeline


@pytest.fixture(autouse=True)
def isolated_operational_logs(monkeypatch, tmp_path):
    """Keep every offline orchestration test away from private project logs."""
    monkeypatch.setattr(pipeline.operational_logging, 'LOG_DIR', tmp_path / 'data' / 'private' / 'logs')
    monkeypatch.setattr(pipeline.execution_lock, 'LOCK_FILE', tmp_path / 'data' / 'private' / 'locks' / 'pipeline.lock')
    monkeypatch.setattr(pipeline.local_notifications, 'notify', Mock())


@pytest.fixture
def harness(monkeypatch):
    """Replace each external stage and record ordering without using private data."""
    calls = []
    configuration = {'fictional': True}
    extraction = {'fictional': True}
    def stub(name, result=None):
        def call(*args, **kwargs):
            calls.append(name)
            return result
        return call
    monkeypatch.setattr(pipeline.schema, 'load_configuration', stub('load', configuration))
    monkeypatch.setattr(pipeline.schema, 'check_configuration', stub('preflight', []))
    monkeypatch.setattr(pipeline.schema, 'retrieve_metadata', stub('metadata', {}))
    monkeypatch.setattr(pipeline.schema, 'validate_schema', stub('schema', []))
    monkeypatch.setattr(pipeline.extractor, 'extract_workouts', stub('extract', extraction))
    monkeypatch.setattr(pipeline.bronze, 'prepare_extraction', stub('prepare', object()))
    monkeypatch.setattr(pipeline.bronze, 'persist_run', stub('persist', (False, 1)))
    monkeypatch.setattr(pipeline.silver, 'transform', stub('silver', 0))
    monkeypatch.setattr(pipeline.gold, 'publish', stub('gold', False))
    return calls


DEV = ['--environment', 'dev', '--config', 'fictional', '--allow-live-extraction', '--allow-live-processing']
SYNTHETIC = ['--environment', 'synthetic-test', '--allow-test-write']


def test_success_and_verified_noops(harness, capsys):
    """A zero Silver count and unchanged Gold are both successful outcomes."""
    assert pipeline.main(DEV) == 0
    assert harness == ['load', 'preflight', 'metadata', 'schema', 'extract', 'prepare', 'persist', 'silver', 'gold']
    output = capsys.readouterr()
    assert output.err == '' and 'Overall: SUCCESS' in output.out
    assert 'Silver runs processed: 0' in output.out and 'Gold: UNCHANGED' in output.out
    assert all(name + ': SUCCESS' in output.out for name in pipeline.STAGES)


@pytest.mark.parametrize('stage,attribute,owner,downstream', [
    ('SCHEMA', 'retrieve_metadata', 'schema', ['extract', 'prepare', 'persist', 'silver', 'gold']),
    ('EXTRACTION', 'extract_workouts', 'extractor', ['prepare', 'persist', 'silver', 'gold']),
    ('BRONZE', 'persist_run', 'bronze', ['silver', 'gold']),
    ('SILVER', 'transform', 'silver', ['gold']),
    ('GOLD', 'publish', 'gold', []),
])
def test_failures_stop_downstream_and_hide_sensitive_details(harness, monkeypatch, capsys, stage, attribute, owner, downstream):
    """A stage exception cannot leak text or allow downstream calls."""
    def fail(*args, **kwargs):
        raise RuntimeError('fictional-secret connection/path private-id')
    monkeypatch.setattr(getattr(pipeline, owner), attribute, fail)
    assert pipeline.main(DEV) == 1
    output = capsys.readouterr()
    assert 'fictional-secret' not in output.out + output.err
    assert stage + ': FAILED' in output.out and 'Overall: FAILED' in output.out
    assert all(name not in harness for name in downstream)


@pytest.mark.parametrize('args', [[], ['--environment', 'invalid'],
    ['--environment', 'dev', '--config', 'secret', '--allow-live-extraction'],
    ['--environment', 'synthetic-test', '--allow-test-write', '--config', 'secret'],
    ['--environment', 'synthetic-test', '--allow-test-write', '--allow-live-processing'],
    ['--env', 'dev'], DEV + ['--unknown-secret']])
def test_invalid_arguments_never_start_stages(args, monkeypatch, capsys):
    """Reject unsafe combinations without loading a path or reflecting input."""
    called = Mock(side_effect=AssertionError('must not run'))
    monkeypatch.setattr(pipeline, 'run', called)
    assert pipeline.main(args) == 2
    called.assert_not_called()
    output = capsys.readouterr()
    assert 'secret' not in output.out + output.err


@pytest.mark.parametrize('args', [
    DEV + ['--environment', 'dev'],
    DEV + ['--environment=dev'],
    DEV + ['--environment=synthetic-test'],
    DEV + ['--config', 'fictional'],
    DEV + ['--config=fictional-secret'],
    DEV + ['--allow-live-extraction'],
    DEV + ['--allow-live-processing'],
    SYNTHETIC + ['--allow-test-write'],
    SYNTHETIC + ['--allow-test-write=true'],
])
def test_repeated_arguments_fail_before_external_access(args, monkeypatch, capsys):
    """Repeated options, including equals forms, cannot select or authorize a run."""
    forbidden = Mock(side_effect=AssertionError('external access'))
    monkeypatch.setattr(pipeline, 'run', forbidden)
    assert pipeline.main(args) == 2
    forbidden.assert_not_called()
    output = capsys.readouterr()
    assert 'fictional-secret' not in output.out + output.err


def test_single_equals_form_is_accepted():
    """An equals form remains valid when each option occurs only once."""
    args = pipeline.parse_arguments(['--environment=dev', '--config=fictional',
                                     '--allow-live-extraction', '--allow-live-processing'])
    assert args.environment == 'dev' and args.config == 'fictional'


def test_synthetic_schema_fixtures_are_valid():
    """Independently stored synthetic configuration and metadata pass pure checks."""
    config = pipeline.load_fixture('configuration')
    metadata = pipeline.load_fixture('metadata')
    assert pipeline.schema.check_configuration(config) == []
    assert pipeline.schema.validate_schema(config, metadata) == []


def test_synthetic_never_calls_notion_or_development(monkeypatch, capsys):
    """The fixture path uses test-only controllers and no live Notion entry point."""
    forbidden = Mock(side_effect=AssertionError('live call'))
    original_get = pipeline.os.environ.get
    def guarded_get(key, *args):
        if key == 'NOTION_TOKEN':
            raise AssertionError('synthetic execution must not read a Notion token')
        return original_get(key, *args)
    monkeypatch.setattr(pipeline.os.environ, 'get', guarded_get)
    monkeypatch.setattr(pipeline.schema, 'retrieve_metadata', forbidden)
    monkeypatch.setattr(pipeline.schema, 'request_json', forbidden)
    monkeypatch.setattr(pipeline.extractor, 'extract_workouts', forbidden)
    monkeypatch.setattr(pipeline, 'inventory_path', lambda: object())
    monkeypatch.setattr(pipeline, 'campaign_inventory', lambda *args: ([], {}, []))
    monkeypatch.setattr(pipeline, 'guard_test_campaign', lambda *args: None)
    monkeypatch.setattr(pipeline, 'append_inventory', lambda *args: None)
    persist = Mock(return_value=(True, 1))
    silver = Mock(return_value=0)
    gold = Mock(return_value=False)
    monkeypatch.setattr(pipeline.bronze, 'persist_run', persist)
    monkeypatch.setattr(pipeline.silver, 'transform', silver)
    monkeypatch.setattr(pipeline.gold, 'publish', gold)
    assert pipeline.main(SYNTHETIC) == 0
    forbidden.assert_not_called()
    assert persist.call_args.args[0] == 'test'
    assert silver.call_args.args[0] == gold.call_args.args[0] == 'test'
    assert 'Overall: SUCCESS' in capsys.readouterr().out


def test_uncertain_bronze_reports_only_generated_reference(harness, monkeypatch, capsys):
    """An ambiguous commit stops once and exposes only the application run UUID."""
    generated = uuid4()
    monkeypatch.setattr(pipeline, 'uuid4', lambda: generated)
    fail = Mock(side_effect=pipeline.bronze.UncertainCommitError('fictional-secret'))
    monkeypatch.setattr(pipeline.bronze, 'persist_run', fail)
    assert pipeline.main(DEV) == 1
    output = capsys.readouterr().out
    assert str(generated) in output and 'fictional-secret' not in output
    assert 'SILVER: SKIPPED' in output and 'GOLD: SKIPPED' in output
    fail.assert_called_once()
    assert harness.count('extract') == 1


@pytest.mark.parametrize('owner,message', [
    ('silver', 'A Silver commit outcome is unresolved; stop and investigate.'),
    ('gold', 'The publication commit outcome is unresolved; stop and investigate.'),
])
def test_uncertain_downstream_commit_stops(harness, monkeypatch, capsys, owner, message):
    """Use fixed investigation guidance for known ambiguous commits."""
    module = getattr(pipeline, owner)
    kind = pipeline.silver.SilverTransformError if owner == 'silver' else pipeline.gold.GoldPublicationError
    fail = Mock(side_effect=kind(message))
    monkeypatch.setattr(module, 'transform' if owner == 'silver' else 'publish', fail)
    assert pipeline.main(DEV) == 1
    output = capsys.readouterr()
    assert 'Commit outcome unresolved' in output.out and output.err == ''
    fail.assert_called_once()
    if owner == 'silver':
        assert 'gold' not in harness


def test_unrelated_exception_cannot_spoof_uncertain_commit(harness, monkeypatch, capsys):
    """Only the controller's exception contract triggers commit-specific guidance."""
    message = 'A Silver commit outcome is unresolved; stop and investigate.'
    monkeypatch.setattr(pipeline.silver, 'transform', Mock(side_effect=RuntimeError(message)))
    assert pipeline.main(DEV) == 1
    output = capsys.readouterr()
    assert message not in output.out + output.err
    assert 'Commit outcome unresolved' not in output.out


def test_wrong_stage_cannot_spoof_uncertain_commit(harness, monkeypatch, capsys):
    """A valid controller exception is recognized only at its own stage."""
    message = 'The publication commit outcome is unresolved; stop and investigate.'
    monkeypatch.setattr(pipeline.silver, 'transform', Mock(side_effect=pipeline.gold.GoldPublicationError(message)))
    assert pipeline.main(DEV) == 1
    output = capsys.readouterr()
    assert 'SILVER: FAILED' in output.out and 'GOLD: SKIPPED' in output.out
    assert 'Commit outcome unresolved' not in output.out and message not in output.out + output.err


def test_unsafe_or_missing_inventory_never_connects(monkeypatch):
    """Inventory configuration must be present and safely located before database use."""
    monkeypatch.delenv('GYM_V2_ORCHESTRATION_INVENTORY', raising=False)
    with pytest.raises(pipeline.PipelineError):
        pipeline.inventory_path()
    monkeypatch.setenv('GYM_V2_ORCHESTRATION_INVENTORY', 'fictional-relative')
    with pytest.raises(pipeline.PipelineError):
        pipeline.inventory_path()


def test_missing_or_malformed_fixture_fails_closed(monkeypatch, tmp_path):
    """Fixed fixture loading never substitutes private configuration or network data."""
    monkeypatch.setattr(pipeline, 'FIXTURES', tmp_path)
    with pytest.raises(pipeline.PipelineError):
        pipeline.load_fixture('configuration')
    (tmp_path / 'configuration.json').write_text('{bad', encoding='utf-8')
    with pytest.raises(pipeline.PipelineError):
        pipeline.load_fixture('configuration')


def test_campaign_inventory_tracks_distinct_reruns(tmp_path):
    """Retain each fictional run and its payloads before any persistence."""
    extraction = pipeline.load_fixture('extraction')
    path = tmp_path / 'fictional.jsonl'
    inventory, pages, targets = pipeline.campaign_inventory(path, extraction)
    assert inventory == {}
    first = uuid4()
    pipeline.append_inventory(path, first, pages, targets, extraction)
    changed = pipeline.load_fixture('extraction')
    changed['sources']['exercise_entries']['records'][0]['properties']['set_1_weight']['value'] = 65
    inventory, pages, targets = pipeline.campaign_inventory(path, changed)
    assert list(inventory) == [str(first)]
    second = uuid4()
    pipeline.append_inventory(path, second, pages, targets, changed)
    inventory, _, _ = pipeline.campaign_inventory(path, changed)
    assert set(inventory) == {str(first), str(second)}
    assert inventory[str(first)] != inventory[str(second)]


def test_inventory_rejects_missing_final_newline_without_modification(tmp_path):
    """A complete-looking but unterminated record cannot be joined to a later run."""
    extraction = pipeline.load_fixture('extraction')
    path = tmp_path / 'fictional.jsonl'
    _, pages, targets = pipeline.campaign_inventory(path, extraction)
    pipeline.append_inventory(path, uuid4(), pages, targets, extraction)
    path.write_bytes(path.read_bytes().rstrip(b'\n'))
    original = path.read_bytes()
    with pytest.raises(pipeline.PipelineError):
        pipeline.append_inventory(path, uuid4(), pages, targets, extraction)
    assert path.read_bytes() == original


def test_inventory_size_limit_is_enforced_before_append(monkeypatch, tmp_path):
    """Reject an oversized next record before changing the preserved inventory."""
    extraction = pipeline.load_fixture('extraction')
    path = tmp_path / 'fictional.jsonl'
    _, pages, targets = pipeline.campaign_inventory(path, extraction)
    pipeline.append_inventory(path, uuid4(), pages, targets, extraction)
    original = path.read_bytes()
    monkeypatch.setattr(pipeline, 'INVENTORY_SIZE_LIMIT', len(original) + 1)
    with pytest.raises(pipeline.PipelineError):
        pipeline.append_inventory(path, uuid4(), pages, targets, extraction)
    assert path.read_bytes() == original


def test_post_append_revalidation_failure_stops_persistence(monkeypatch, tmp_path):
    """A flushed inventory that fails its complete recheck is retained without DB writes."""
    path = tmp_path / 'fictional.jsonl'
    real_inventory = pipeline.campaign_inventory
    calls = []
    def altered_recheck(*args, **kwargs):
        result = real_inventory(*args, **kwargs)
        calls.append(result)
        return ({}, result[1], result[2]) if len(calls) == 3 else result
    persist = Mock(side_effect=AssertionError('must not persist'))
    monkeypatch.setattr(pipeline, 'inventory_path', lambda: path)
    monkeypatch.setattr(pipeline, 'campaign_inventory', altered_recheck)
    monkeypatch.setattr(pipeline, 'guard_test_campaign', lambda *args: None)
    monkeypatch.setattr(pipeline.bronze, 'persist_run', persist)
    states, _, _, status = pipeline.run(pipeline.parse_arguments(SYNTHETIC))
    assert status == 1 and states['BRONZE'] == 'FAILED' and states['SILVER'] == 'SKIPPED'
    persist.assert_not_called()
    assert path.read_bytes().endswith(b'\n') and len(real_inventory(path, pipeline.load_fixture('extraction'))[0]) == 1


def test_unaccounted_database_rows_fail_before_persistence(monkeypatch):
    """A scope guard rejects unrelated rows using only the test runtime."""
    connection = Mock()
    connection.execute.return_value.fetchone.return_value = (True,)
    connect = Mock(return_value=connection)
    monkeypatch.setattr(pipeline, 'connect_database', connect)
    pages = {'exercise_entries': [str(uuid4())], 'workout_log': [str(uuid4())], 'exercise': [str(uuid4())]}
    with pytest.raises(pipeline.PipelineError, match='unaccounted'):
        pipeline.guard_test_campaign({}, pages)
    assert connect.call_args.args[0] == 'test'
    connection.rollback.assert_called_once()
    connection.close.assert_called_once()


def test_initial_campaign_requires_truly_empty_tables(monkeypatch):
    """A fixture-looking orphan still blocks a campaign with no inventoried runs."""
    upstream, downstream = Mock(), Mock()
    upstream.execute.return_value.fetchone.return_value = (False,)
    downstream.execute.return_value.fetchone.side_effect = [(False,), (True,)]
    monkeypatch.setattr(pipeline, 'connect_database', Mock(side_effect=[upstream, downstream]))
    pages = {'exercise_entries': [str(uuid4())], 'workout_log': [str(uuid4())], 'exercise': [str(uuid4())]}
    with pytest.raises(pipeline.PipelineError, match='unaccounted'):
        pipeline.guard_test_campaign({}, pages)
    assert all(' WHERE ' not in call.args[0] for call in downstream.execute.call_args_list[1:])
    downstream.rollback.assert_called_once()


@pytest.mark.parametrize('state,matches,accepted', [
    ((False, 0), [], True),
    ((True, 3), [True, True, True], True),
    ((False, 1), [], False),
    ((True, 0), [], False),
    ((True, 2), [], False),
    ((True, 4), [], False),
    ((True, 3), [True, False], False),
    ((None, 3), [], False),
])
def test_inventory_reconciles_complete_committed_runs(monkeypatch, tmp_path, state, matches, accepted):
    """Only absent attempts or complete observations with matching identities and payloads pass."""
    extraction = pipeline.load_fixture('extraction')
    path = tmp_path / 'fictional.jsonl'
    _, pages, targets = pipeline.campaign_inventory(path, extraction)
    pipeline.append_inventory(path, uuid4(), pages, targets, extraction)
    inventory, _, _ = pipeline.campaign_inventory(path, extraction)
    checked = []
    match_iter = iter(matches)
    def execute(query, params=()):
        if 'bronze.ingestion_runs WHERE run_id = %s), ' in query:
            return SimpleNamespace(fetchone=lambda: state)
        if 'AND source_name = %s AND payload = %s::jsonb' in query:
            checked.append(params)
            value = next(match_iter)
            return SimpleNamespace(fetchone=lambda: (value,))
        return SimpleNamespace(fetchone=lambda: (False,))
    upstream, downstream = Mock(), Mock()
    upstream.execute.side_effect = execute
    downstream.execute.side_effect = execute
    monkeypatch.setattr(pipeline, 'connect_database', Mock(side_effect=[upstream, downstream]))
    if accepted:
        pipeline.guard_test_campaign(inventory, pages)
        if state[0]:
            assert len(checked) == 3 and {item[2] for item in checked} == set(pipeline.SOURCES)
            for run, page, source, payload in checked:
                assert run in inventory and page in pages[source]
                assert json.loads(payload) == extraction['sources'][source]['records'][0]
    else:
        with pytest.raises(pipeline.PipelineError):
            pipeline.guard_test_campaign(inventory, pages)


@pytest.mark.parametrize('validator', ['check_configuration', 'validate_schema'])
def test_validation_errors_stop_before_extraction(harness, monkeypatch, validator):
    """Failed pure checks must stop before loading or persisting workout records."""
    monkeypatch.setattr(pipeline.schema, validator, lambda *args: ['fictional validation error'])
    states, _, _, status = pipeline.run(pipeline.parse_arguments(DEV))
    assert status == 1 and states['SCHEMA'] == 'FAILED'
    assert all(states[name] == 'SKIPPED' for name in pipeline.STAGES[1:])
    assert 'extract' not in harness and 'persist' not in harness


def test_extraction_internal_schema_failure_is_extraction_failure(harness, monkeypatch):
    """A schema failure inside the extractor remains an extraction-stage failure."""
    def fail(configuration):
        raise RuntimeError('fictional internal schema failure')
    monkeypatch.setattr(pipeline.extractor, 'extract_workouts', fail)
    states, _, _, status = pipeline.run(pipeline.parse_arguments(DEV))
    assert status == 1 and states['SCHEMA'] == 'SUCCESS' and states['EXTRACTION'] == 'FAILED'
    assert states['BRONZE'] == 'SKIPPED' and 'persist' not in harness


def test_bronze_replay_and_gold_rebuild_are_successful(harness, monkeypatch):
    """An existing identical prepared run and a rebuilt publication both succeed."""
    monkeypatch.setattr(pipeline.bronze, 'persist_run', lambda *args: (True, 1))
    monkeypatch.setattr(pipeline.gold, 'publish', lambda *args, **kwargs: True)
    states, details, _, status = pipeline.run(pipeline.parse_arguments(DEV))
    assert status == 0 and all(value == 'SUCCESS' for value in states.values())
    assert details['gold_outcome'] == 'REBUILT'


@pytest.mark.parametrize('result', [
    None, True, [], [False, 1], (False,), (False, 1, 2), (0, 1),
    (False, True), (False, 0), (False, -1), (False, 4), (False, 1.0),
])
def test_invalid_bronze_result_stops_without_claiming_rollback(harness, monkeypatch, capsys, result):
    """An invalid return can follow a commit, so downstream work must stop."""
    generated = uuid4()
    persist = Mock(return_value=result)
    monkeypatch.setattr(pipeline, 'uuid4', lambda: generated)
    monkeypatch.setattr(pipeline.bronze, 'persist_run', persist)
    assert pipeline.main(DEV) == 1
    output = capsys.readouterr()
    assert 'BRONZE: FAILED' in output.out and 'SILVER: SKIPPED' in output.out and 'GOLD: SKIPPED' in output.out
    assert 'a commit may have occurred' in output.out and str(generated) in output.out
    assert 'rollback' not in output.out.lower() and output.err == ''
    persist.assert_called_once()
    assert 'silver' not in harness and 'gold' not in harness


@pytest.mark.parametrize('stage,value', [('silver', -1), ('silver', True), ('gold', None)])
def test_invalid_controller_results_cannot_report_success(harness, monkeypatch, stage, value):
    """Unexpected return values fail closed instead of claiming completion."""
    owner = getattr(pipeline, stage)
    monkeypatch.setattr(owner, 'transform' if stage == 'silver' else 'publish', lambda *a, **k: value)
    states, _, _, status = pipeline.run(pipeline.parse_arguments(DEV))
    assert status == 1 and states[stage.upper()] == 'FAILED'
    if stage == 'silver':
        assert states['GOLD'] == 'SKIPPED'


def test_interruption_stops_without_traceback(harness, monkeypatch, capsys):
    """Interrupting a stage produces a non-success summary without exception details."""
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(pipeline.extractor, 'extract_workouts', interrupt)
    assert pipeline.main(DEV) == 130
    output = capsys.readouterr()
    assert output.err == '' and 'EXTRACTION: FAILED' in output.out
    assert 'BRONZE: SKIPPED' in output.out and 'Overall: FAILED' in output.out


def test_import_does_not_connect(monkeypatch):
    """Importing the CLI must not open a network or database connection."""
    import psycopg
    forbidden = Mock(side_effect=AssertionError('unexpected external access'))
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(psycopg, 'connect', forbidden)
    importlib.reload(pipeline)
    forbidden.assert_not_called()
