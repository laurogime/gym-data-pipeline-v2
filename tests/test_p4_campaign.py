"""Opt-in synthetic P4 lineage campaign and offline exporter checks.

The campaign writes to the test database only when all three opt-ins are set.
It retains its inventory and exports for owner review and guarded cleanup.
"""

from copy import deepcopy
import csv
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import UUID, uuid4

import pytest

from scripts import ingest_bronze as bronze
from scripts import publish_gold as gold
from scripts import transform_silver as silver
from test_gold_integration import Campaign, clean_campaign, verified_connection
from test_ingest_bronze import fictional_data


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/powerbi/p4-incomplete-sets.json'
FLAGS = ('GYM_V2_RUN_POSTGRES_TESTS', 'GYM_V2_RUN_GOLD_TESTS', 'GYM_V2_RUN_P4_TESTS')
EXPORT_NAMES = ('daily_exercise_progression.csv', 'workout_duration.csv', 'publication_state.csv')


def enabled(environ):
    """Return whether all independent database opt-ins are explicitly enabled."""
    return all(environ.get(flag) == '1' for flag in FLAGS)


def reserve_export_dir(root, raw, ignored):
    """Reserve a fresh direct child of data/private; reject redirects and unsafe paths."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('A fresh absolute P4 export directory is required.')
    path = Path(raw)
    base = root / 'data' / 'private'
    # Refuse symlinks and junctions so a nominally private path cannot escape.
    for item in (root / 'data', base):
        if not item.is_dir() or item.is_symlink() or (hasattr(item, 'is_junction') and item.is_junction()):
            raise ValueError('The private export parent must be a real directory.')
    if (not path.is_absolute() or path.parent != base or path.name in ('.', '..')
            or not re.fullmatch(r'p4-[A-Za-z0-9-]+', path.name)):
        raise ValueError('Export must be a named direct child of data/private.')
    if not all(ignored(path / name) for name in (*EXPORT_NAMES, 'manifest.json', 'preflight.json', 'input.json')):
        raise ValueError('The export directory must be Git-ignored.')
    # Exclusive creation also refuses existing files, directories and symlinks.
    path.mkdir(exist_ok=False)
    write_exclusive(path / 'preflight.json', b'{"status":"reserved"}\n')
    return path


def git_ignored(path):
    """Check the exact proposed public-repository path without touching its contents."""
    relative = path.relative_to(ROOT).as_posix()
    result = subprocess.run(['git', '-C', str(ROOT), 'check-ignore', '--no-index', '-q', '--', relative],
                            check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return result.returncode == 0


def write_exclusive(path, content):
    """Write bytes once and sync them; keep partial files on failure for investigation."""
    with path.open('xb') as output:
        output.write(content)
        output.flush()
        os.fsync(output.fileno())


def csv_bytes(columns, rows):
    """Serialize ordered synthetic reporting rows as UTF-8 CSV with headers."""
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\n')
    writer.writerow(columns)
    writer.writerows(rows)
    return stream.getvalue().encode('utf-8')


def export_snapshot(directory, publication, progression, durations, identity, inventory_bytes):
    """Write one captured publication and evidence manifest without modifying source rows."""
    _, run_id, _, _, _, _, _, _, published_at = publication
    if not isinstance(published_at, datetime) or published_at.utcoffset() is None:
        raise ValueError('The publication timestamp must include a timezone.')
    stamp = published_at.astimezone(timezone.utc).isoformat()
    objects = {
        EXPORT_NAMES[0]: (('workout_session_id', 'exercise_id', 'session_name', 'exercise_name',
                           'session_created_at', 'reporting_date', 'week_start', 'weight_kg', 'reps',
                           'winning_entry_id', 'winning_set_number', 'measurement_version', 'measurement_run_id', 'relative_day'),
                          [tuple(row) + ('',) for row in progression]),
        EXPORT_NAMES[1]: (('workout_session_id', 'session_name', 'session_created_at', 'reporting_date', 'week_start',
                           'eligible_entry_count', 'timestamped_entry_count', 'earliest_entry_at', 'latest_entry_at',
                           'duration_seconds', 'duration_status', 'relative_day'),
                          [tuple(row) + ('',) for row in durations]),
        EXPORT_NAMES[2]: (('singleton', 'source_run_id', 'source_started_at', 'source_completed_at',
                           'silver_processed_at', 'processed_run_count', 'progression_row_count', 'duration_row_count',
                           'published_at'), [tuple(publication[:-1]) + (stamp,)]),
    }
    files = {}
    for name, (columns, rows) in objects.items():
        content = csv_bytes(columns, rows)
        write_exclusive(directory / name, content)
        files[name] = {'rows': len(rows), 'sha256': hashlib.sha256(content).hexdigest()}
    manifest = {'input': identity, 'source_run_id': str(run_id), 'published_at_utc': stamp,
                'inventory_sha256': hashlib.sha256(inventory_bytes).hexdigest(), 'files': files}
    write_exclusive(directory / 'manifest.json', (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode())
    return manifest


@pytest.fixture(scope='session')
def p4_export_dir():
    """Validate and reserve export storage before any database fixture can run."""
    return reserve_export_dir(ROOT, os.environ.get('GYM_V2_P4_EXPORT_DIR'), git_ignored)


@pytest.fixture(scope='session')
def checked_clean_campaign(p4_export_dir, request):
    """Reserve exports before requesting the existing database-backed session fixture."""
    return request.getfixturevalue('clean_campaign')


@pytest.fixture
def p4_campaign(checked_clean_campaign, fictional_data, monkeypatch):
    """Reuse the Gold inventory and verified runtime connections after export preflight."""
    monkeypatch.setattr(bronze, 'connect_database', lambda environment: verified_connection())
    monkeypatch.setattr(silver, 'connect_database', lambda environment: verified_connection())
    monkeypatch.setattr(gold, 'connect_database', lambda environment, role: verified_connection(role))
    return Campaign(checked_clean_campaign, fictional_data)


@pytest.mark.skipif(not enabled(os.environ), reason='P4 requires PostgreSQL, Gold and P4 opt-ins.')
def test_p4_source_to_dashboard_snapshot(p4_campaign, p4_export_dir):
    """Publish inventoried fictional sessions and export their exact reporting snapshot."""
    campaign = p4_campaign
    fixture = json.loads(FIXTURE.read_text(encoding='utf-8'))
    assert (fixture['set_1_weight'], fixture['set_1_reps'], fixture['set_2_weight'], fixture['set_2_reps']) == (70, None, None, 8)
    # Pick the previous complete Philippine week so both dates are selectable even after a week boundary.
    today = datetime.now(timezone(timedelta(hours=8))).date()
    later_week = today - timedelta(days=today.weekday() + 7)
    earlier_week = later_week - timedelta(days=7)
    earlier = datetime.combine(earlier_week + timedelta(days=2), time(12), timezone(timedelta(hours=8)))
    later = datetime.combine(later_week + timedelta(days=2), time(12), timezone(timedelta(hours=8)))
    session = campaign.extraction['sources']['workout_log']['records'][0]
    session['created_time'] = session['last_edited_time'] = earlier.isoformat()
    session['properties']['created_time']['value'] = earlier.isoformat()
    entry = campaign.entry
    entry['created_time'] = entry['last_edited_time'] = earlier.isoformat()
    entry['properties']['created_time']['value'] = earlier.isoformat()
    campaign.set_pair(60, 8)
    campaign.set_pair(None, None, 2)
    campaign.set_pair(None, None, 3)
    second_session = deepcopy(session)
    second_session['page_id'] = str(uuid4())
    second_session['created_time'] = second_session['last_edited_time'] = later.isoformat()
    second_session['properties']['created_time']['value'] = later.isoformat()
    second_entry = deepcopy(entry)
    second_entry['page_id'] = str(uuid4())
    second_entry['created_time'] = second_entry['last_edited_time'] = later.isoformat()
    second_entry['properties']['created_time']['value'] = later.isoformat()
    second_entry['properties']['workout_log']['value'] = [{'id': second_session['page_id']}]
    for key in ('set_1_weight', 'set_1_reps', 'set_2_weight', 'set_2_reps'):
        second_entry['properties'][key]['value'] = fixture[key]
    campaign.extraction['sources']['workout_log']['records'].append(second_session)
    campaign.extraction['sources']['exercise_entries']['records'].append(second_entry)
    input_bytes = json.dumps(campaign.extraction, sort_keys=True, separators=(',', ':')).encode('utf-8')
    write_exclusive(p4_export_dir / 'input.json', input_bytes)
    started = datetime.now(timezone.utc) - timedelta(minutes=2)
    run_id = campaign.persist(start=started, completed=started + timedelta(seconds=1))
    # Independently inspect both persisted source payloads and accepted Silver links and measurements.
    entries = [campaign.entry, second_entry]
    for record in entries:
        source = campaign.read('SELECT payload FROM bronze.source_records WHERE run_id = %s AND page_id = %s',
                               (run_id, UUID(record['page_id'])), role='runtime')
        assert source == [(record,)]
        links = campaign.read('SELECT accepted_exercise_id, accepted_workout_session_id, reporting_eligible '
                              'FROM silver.exercise_entries WHERE page_id = %s', (UUID(record['page_id']),), role='runtime')
        assert links == [(campaign.ids['exercise'], UUID(record['properties']['workout_log']['value'][0]['id']), True)]
    measurements = campaign.read('SELECT entry_id, set_1_weight, set_1_reps, set_2_weight, set_2_reps '
                                 'FROM silver.measurement_versions WHERE run_id = %s ORDER BY entry_id',
                                 (run_id,), role='runtime')
    expected = sorted([(campaign.ids['exercise_entries'], Decimal(60), Decimal(8), None, None),
                       (UUID(second_entry['page_id']), Decimal(70), None, None, Decimal(8))], key=lambda row: row[0])
    assert measurements == expected
    assert gold.publish('test') is True
    # One verified read-only repeatable-read snapshot binds all three exports to the same publication.
    connection = verified_connection('gold')
    try:
        connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        states = connection.execute('SELECT singleton, source_run_id, source_started_at, source_completed_at, '
            'silver_processed_at, processed_run_count, progression_row_count, duration_row_count, published_at '
            'FROM gold.publication_state').fetchall()
        assert len(states) == 1 and states[0][1] == run_id
        assert states[0][5:8] == (1, 1, 2)
        gold_rows = connection.execute('SELECT workout_session_id, exercise_id, weight_kg, reps, '
            'winning_entry_id, measurement_run_id FROM gold.exercise_progression').fetchall()
        assert gold_rows == [(campaign.ids['workout_log'], campaign.ids['exercise'], Decimal(60), Decimal(8),
                              campaign.ids['exercise_entries'], run_id)]
        progression = connection.execute('SELECT workout_session_id, exercise_id, session_name, exercise_name, '
            'session_created_at, reporting_date, week_start, weight_kg, reps, winning_entry_id, winning_set_number, '
            'measurement_version, measurement_run_id FROM gold.daily_exercise_progression ORDER BY reporting_date').fetchall()
        durations = connection.execute('SELECT workout_session_id, session_name, session_created_at, reporting_date, week_start, '
            'eligible_entry_count, timestamped_entry_count, earliest_entry_at, latest_entry_at, duration_seconds, '
            'duration_status FROM gold.workout_duration ORDER BY reporting_date').fetchall()
        assert len(progression) == 1
        assert (progression[0][0], progression[0][1], progression[0][6], progression[0][7], progression[0][8]) == (
            campaign.ids['workout_log'], campaign.ids['exercise'], earlier_week, Decimal(60), Decimal(8))
        assert {row[0] for row in durations} == {campaign.ids['workout_log'], UUID(second_session['page_id'])}
        assert {row[4] for row in durations} == {earlier_week, later_week}
        identity = {'exercise_id': str(campaign.ids['exercise']), 'earlier_session_id': str(campaign.ids['workout_log']),
                    'later_session_id': second_session['page_id'], 'earlier_entry_id': str(campaign.ids['exercise_entries']),
                    'later_entry_id': second_entry['page_id'], 'earlier_week': earlier_week.isoformat(),
                    'later_week': later_week.isoformat(), 'earlier_set': {'weight': 60, 'reps': 8},
                    'extraction_sha256': hashlib.sha256(input_bytes).hexdigest(),
                    'incomplete_sets': {key: fixture[key] for key in
                        ('set_1_weight', 'set_1_reps', 'set_2_weight', 'set_2_reps')}}
        export_snapshot(p4_export_dir, states[0], progression, durations, identity, campaign.inventory.read_bytes())
    finally:
        connection.rollback()
        connection.close()


def test_all_three_opt_ins_are_required():
    """Default and partial opt-ins cannot enable the database campaign."""
    assert not enabled({})
    for flag in FLAGS:
        settings = {name: '1' for name in FLAGS}
        del settings[flag]
        assert not enabled(settings)
    assert enabled({name: '1' for name in FLAGS})
    marker = next(mark for mark in test_p4_source_to_dashboard_snapshot.pytestmark if mark.name == 'skipif')
    assert marker.args[0] == (not enabled(os.environ))


def test_disabled_campaign_skips_before_database_fixtures():
    """A separate pytest process skips even with no inventory or export configuration."""
    import sys
    env = os.environ.copy()
    for name in (*FLAGS, 'GYM_V2_GOLD_TEST_INVENTORY', 'GYM_V2_P4_EXPORT_DIR'):
        env.pop(name, None)
    result = subprocess.run([sys.executable, '-B', '-m', 'pytest', '-p', 'no:cacheprovider',
                             str(Path(__file__)) + '::test_p4_source_to_dashboard_snapshot', '-q'],
                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0 and '1 skipped' in result.stdout


def test_export_directory_guards(tmp_path):
    """Only a fresh ignored direct child of a genuine private parent is accepted."""
    base = tmp_path / 'data' / 'private'
    base.mkdir(parents=True)
    dest = base / 'p4-fictional'
    with pytest.raises(ValueError):
        reserve_export_dir(tmp_path, None, lambda path: True)
    with pytest.raises(ValueError):
        reserve_export_dir(tmp_path, 'p4-relative', lambda path: True)
    with pytest.raises(ValueError):
        reserve_export_dir(tmp_path, str(dest), lambda path: False)
    with pytest.raises(ValueError):
        reserve_export_dir(tmp_path, str(base / '..' / 'p4-escape'), lambda path: True)
    with pytest.raises(ValueError):
        reserve_export_dir(tmp_path, str(base / 'nested' / 'p4-child'), lambda path: True)
    assert reserve_export_dir(tmp_path, str(dest), lambda path: True) == dest
    assert (dest / 'preflight.json').read_text() == '{"status":"reserved"}\n'
    with pytest.raises(FileExistsError):
        reserve_export_dir(tmp_path, str(dest), lambda path: True)


def test_export_directory_rejects_redirected_parent(tmp_path, monkeypatch):
    """A redirected private parent cannot authorize exports outside the repository."""
    base = tmp_path / 'data' / 'private'
    base.mkdir(parents=True)
    original = Path.is_symlink
    monkeypatch.setattr(Path, 'is_symlink', lambda path: path == base or original(path))
    with pytest.raises(ValueError, match='real directory'):
        reserve_export_dir(tmp_path, str(base / 'p4-fictional'), lambda path: True)


def test_export_snapshot_has_headers_offsets_and_verifiable_manifest(tmp_path):
    """Synthetic bytes retain dates, fractional values, empty rows and SHA-256 evidence."""
    stamp = datetime(2026, 1, 1, 4, tzinfo=timezone(timedelta(hours=8)))
    run = UUID('40000000-0000-4000-8000-000000000001')
    identity = {'exercise_id': 'fictional', 'earlier_week': '2025-12-22'}
    inventory = b'{"fictional":true}\n'
    progression = [('s', 'e', 'fictional session', 'fictional exercise', stamp, '2025-12-24',
                    '2025-12-22', Decimal('60.25'), 8, 'entry', 1, 1, run)]
    publication = (True, run, stamp, stamp, stamp, 1, 1, 0, stamp)
    result = export_snapshot(tmp_path, publication, progression, [], identity, inventory)
    assert result['published_at_utc'] == '2025-12-31T20:00:00+00:00'
    assert result['inventory_sha256'] == hashlib.sha256(inventory).hexdigest()
    assert json.loads((tmp_path / 'manifest.json').read_text()) == result
    for name in EXPORT_NAMES:
        data = (tmp_path / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == result['files'][name]['sha256']
    with (tmp_path / EXPORT_NAMES[0]).open(newline='', encoding='utf-8') as source:
        row = list(csv.DictReader(source))[0]
    assert (row['reporting_date'], row['week_start'], row['weight_kg'], row['relative_day']) == (
        '2025-12-24', '2025-12-22', '60.25', '')
    with (tmp_path / EXPORT_NAMES[1]).open(newline='', encoding='utf-8') as source:
        reader = csv.DictReader(source)
        assert 'relative_day' in reader.fieldnames and list(reader) == []
    assert result['files'][EXPORT_NAMES[1]]['rows'] == 0
    with pytest.raises(FileExistsError):
        export_snapshot(tmp_path, publication, progression, [], identity, inventory)


def test_export_rejects_naive_publication_before_writing(tmp_path):
    """A timezone-free publication is rejected before any output file is created."""
    with pytest.raises(ValueError, match='timezone'):
        export_snapshot(tmp_path, (True, uuid4(), None, None, None, 1, 0, 0, datetime(2026, 1, 1)), [], [], {}, b'')
    assert list(tmp_path.iterdir()) == []
