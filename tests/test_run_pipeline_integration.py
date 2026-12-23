"""Opt-in synthetic PostgreSQL orchestration campaign; no live Notion access."""

from copy import deepcopy
from decimal import Decimal
import os

import pytest

from scripts import run_pipeline as pipeline
from test_gold_integration import clean_campaign, verified_connection


pytestmark = pytest.mark.skipif(
    any(os.environ.get(name) != '1' for name in (
        'GYM_V2_RUN_POSTGRES_TESTS', 'GYM_V2_RUN_GOLD_TESTS', 'GYM_V2_RUN_ORCHESTRATION_TESTS')),
    reason='Explicit PostgreSQL, Gold and orchestration opt-ins are required.',
)


@pytest.fixture(autouse=True)
def isolated_operational_logs(monkeypatch, tmp_path):
    """Keep the optional synthetic campaign's operational logs in its temporary area."""
    monkeypatch.setattr(pipeline.operational_logging, 'LOG_DIR', tmp_path / 'data' / 'private' / 'logs')
    monkeypatch.setattr(pipeline.execution_lock, 'LOCK_FILE', tmp_path / 'data' / 'private' / 'locks' / 'pipeline.lock')
    monkeypatch.setattr(pipeline.local_notifications, 'notify', lambda *args: False)


def read(query, role='pipeline'):
    """Inspect committed synthetic state through an independently verified connection."""
    connection = verified_connection('gold' if role == 'gold' else 'runtime')
    try:
        return connection.execute(query).fetchall()
    finally:
        connection.rollback()
        connection.close()


def snapshot():
    """Capture complete Gold state independently for transactional rollback checks."""
    return {table: sorted(read('SELECT * FROM gold.' + table, role='gold'), key=repr)
            for table in ('exercise_progression', 'workout_duration', 'publication_state')}


def assert_publication_lineage():
    """Compare committed Gold lineage with the latest independently read Bronze run."""
    latest = read('SELECT run_id FROM bronze.ingestion_runs '
                  'ORDER BY extraction_completed_at DESC, started_at DESC, run_id DESC LIMIT 1')[0][0]
    publication = read('SELECT source_run_id FROM gold.publication_state', role='gold')
    assert publication == [(latest,)]


def test_synthetic_campaign_rerun_correction_quarantine_and_recovery(clean_campaign, monkeypatch):
    """Exercise actual controllers on one inventoried, isolated fictional campaign."""
    monkeypatch.setenv('GYM_V2_ORCHESTRATION_INVENTORY', str(clean_campaign))
    real_load = pipeline.load_fixture
    extraction = deepcopy(real_load('extraction'))
    props = extraction['sources']['exercise_entries']['records'][0]['properties']
    props['set_1_weight']['value'], props['set_1_reps']['value'] = 60, 8
    props['set_2_weight']['value'] = props['set_2_reps']['value'] = None
    props['set_3_weight']['value'] = props['set_3_reps']['value'] = None
    monkeypatch.setattr(pipeline, 'load_fixture', lambda name: deepcopy(extraction) if name == 'extraction' else real_load(name))
    def forbidden(*args, **kwargs):
        raise AssertionError('Synthetic execution must not contact Notion.')
    monkeypatch.setattr(pipeline.schema, 'request_json', forbidden)
    args = pipeline.parse_arguments(['--environment', 'synthetic-test', '--allow-test-write'])

    # Fresh publication followed by an identical new Bronze observation.
    assert pipeline.run(args)[3] == 0
    first_gold = snapshot()
    assert read('SELECT set_1_weight, set_1_reps FROM silver.measurement_versions') == [(Decimal(60), Decimal(8))]
    assert read('SELECT weight_kg, reps FROM gold.exercise_progression', role='gold') == [(Decimal(60), Decimal(8))]
    assert_publication_lineage()
    assert pipeline.run(args)[3] == 0
    assert read('SELECT count(*) FROM bronze.ingestion_runs') == [(2,)]
    assert read('SELECT count(*) FROM silver.measurement_versions') == [(1,)]
    identical_gold = snapshot()
    assert identical_gold['exercise_progression'] == first_gold['exercise_progression']
    assert identical_gold['workout_duration'] == first_gold['workout_duration']
    assert_publication_lineage()

    # An accepted correction creates history; an invalid correction is quarantined.
    props['set_1_weight']['value'] = 62.5
    assert pipeline.run(args)[3] == 0
    assert read('SELECT set_1_weight FROM silver.measurement_versions ORDER BY version_number') == [(Decimal(60),), (Decimal('62.5'),)]
    assert read('SELECT weight_kg, reps FROM gold.exercise_progression', role='gold') == [(Decimal('62.5'), Decimal(8))]
    assert_publication_lineage()
    props['set_1_weight']['value'] = -1
    assert pipeline.run(args)[3] == 0
    assert ('invalid_measurement',) in read('SELECT reason FROM silver.validation_issues')
    assert read('SELECT count(*) FROM silver.measurement_versions') == [(2,)]
    assert read('SELECT weight_kg, reps FROM gold.exercise_progression', role='gold') == [(Decimal('62.5'), Decimal(8))]
    assert_publication_lineage()
    prior = snapshot()

    # Inject an error after real Gold writes, then compare complete committed state.
    props['set_1_weight']['value'] = 65
    real_connect = pipeline.gold.connect_database
    hit = []
    class FailAfterWrites:
        """Abort the actual Gold transaction only after its publication SQL runs."""
        def __init__(self, connection):
            self.connection = connection
        def execute(self, query, *args, **kwargs):
            result = self.connection.execute(query, *args, **kwargs)
            if isinstance(query, str) and 'gold.exercise_progression' in query and 'DELETE FROM' in query.upper():
                # Inspect the publisher's uncommitted rows after its actual SQL completed.
                progression = self.connection.execute('SELECT weight_kg, reps FROM gold.exercise_progression').fetchall()
                duration = self.connection.execute('SELECT count(*) FROM gold.workout_duration').fetchone()
                publication = self.connection.execute('SELECT source_run_id FROM gold.publication_state').fetchone()
                hit.append((progression, duration, publication))
                self.connection.execute('SELECT 1 / 0')
            return result
        def __getattr__(self, name):
            return getattr(self.connection, name)
    monkeypatch.setattr(pipeline.gold, 'connect_database', lambda *a, **kw: FailAfterWrites(real_connect(*a, **kw)))
    states, _, _, status = pipeline.run(args)
    assert status == 1 and states['GOLD'] == 'FAILED' and len(hit) == 1
    failed_run = read('SELECT run_id FROM bronze.ingestion_runs '
                      'ORDER BY extraction_completed_at DESC, started_at DESC, run_id DESC LIMIT 1')[0][0]
    assert hit[0] == ([(Decimal(65), Decimal(8))], (1,), (failed_run,))
    assert snapshot() == prior
    assert read('SELECT count(*) FROM bronze.ingestion_runs') == [(5,)]
    assert read('SELECT count(*) FROM silver.processed_runs') == [(5,)]
    monkeypatch.setattr(pipeline.gold, 'connect_database', real_connect)
    assert pipeline.run(args)[3] == 0
    assert read('SELECT set_1_weight FROM silver.measurement_versions ORDER BY version_number') == [
        (Decimal(60),), (Decimal('62.5'),), (Decimal(65),)]
    assert read('SELECT weight_kg, reps FROM gold.exercise_progression', role='gold') == [(Decimal(65), Decimal(8))]
    assert read('SELECT count(*) FROM gold.publication_state', role='gold') == [(1,)]
    assert_publication_lineage()

    # Fail after Silver SQL runs: Bronze stays committed, while Silver rolls back.
    prior = snapshot()
    props['set_1_weight']['value'] = 67
    real_load_transform = pipeline.silver._load_transform
    monkeypatch.setattr(pipeline.silver, '_load_transform',
                        lambda: real_load_transform() + '\nSELECT 1 / 0;')
    states, _, _, status = pipeline.run(args)
    assert status == 1 and states['SILVER'] == 'FAILED' and states['GOLD'] == 'SKIPPED'
    assert read('SELECT count(*) FROM bronze.ingestion_runs') == [(7,)]
    assert read('SELECT count(*) FROM silver.processed_runs') == [(6,)]
    assert read('SELECT count(*) FROM silver.measurement_versions') == [(3,)]
    assert snapshot() == prior

    # The next authorized invocation processes the pending run without duplicating history.
    monkeypatch.setattr(pipeline.silver, '_load_transform', real_load_transform)
    assert pipeline.run(args)[3] == 0
    assert read('SELECT count(*) FROM silver.processed_runs') == [(8,)]
    assert read('SELECT set_1_weight FROM silver.measurement_versions ORDER BY version_number') == [
        (Decimal(60),), (Decimal('62.5'),), (Decimal(65),), (Decimal(67),)]
    assert read('SELECT weight_kg, reps FROM gold.exercise_progression', role='gold') == [(Decimal(67), Decimal(8))]
    assert_publication_lineage()
