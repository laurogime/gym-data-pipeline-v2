"""Synthetic operational logging tests; all files live in temporary directories."""

import json
from datetime import datetime, timedelta
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import operational_logging as logs
from scripts import run_pipeline as pipeline
from test_run_pipeline import DEV, harness


@pytest.fixture(autouse=True)
def temporary_logs(monkeypatch, tmp_path):
    """Prevent these tests from touching the repository's private log directory."""
    monkeypatch.setattr(logs, 'LOG_DIR', tmp_path / 'data' / 'private' / 'logs')
    monkeypatch.setattr(pipeline.execution_lock, 'LOCK_FILE', tmp_path / 'data' / 'private' / 'locks' / 'pipeline.lock')
    monkeypatch.setattr(pipeline.local_notifications, 'notify', Mock())


def records():
    """Read retained events oldest first from the isolated test directory."""
    paths = [logs.LOG_DIR / (logs.LOG_NAME + '.' + str(i)) for i in range(logs.BACKUPS, 0, -1)]
    paths.append(logs.LOG_DIR / logs.LOG_NAME)
    return [json.loads(line) for path in paths if path.exists()
            for line in path.read_text(encoding='ascii').splitlines()]


def test_success_has_complete_ordered_events_and_independent_ids(harness):
    """Each invocation records one coherent timeline with its own random ID."""
    assert pipeline.run(pipeline.parse_arguments(DEV))[3] == 0
    first = records()
    assert [(e['event'], e.get('stage'), e['status']) for e in first] == [
        ('execution_start', None, 'STARTED'),
        *[(kind, stage, state) for stage in logs.STAGES
          for kind, state in (('stage_start', 'STARTED'), ('stage_end', 'SUCCESS'))],
        ('execution_end', None, 'SUCCESS')]
    assert len({e['execution_id'] for e in first}) == 1
    assert all(e['environment'] == 'dev' and e['elapsed_seconds'] >= 0 for e in first)
    assert all(datetime.fromisoformat(e['timestamp']).utcoffset() == timedelta(0) for e in first)
    assert all(set(e) <= {'timestamp', 'execution_id', 'environment', 'event', 'stage', 'status',
                          'elapsed_seconds', 'stage_elapsed_seconds', 'failure_category', 'exit_code'}
               for e in first)
    assert all(e['stage_elapsed_seconds'] >= 0 for e in first if e['event'] == 'stage_end')
    assert first[-1]['exit_code'] == 0
    assert pipeline.run(pipeline.parse_arguments(DEV))[3] == 0
    all_events = records()
    assert len(all_events) == 2 * len(first)
    assert len({e['execution_id'] for e in all_events}) == 2
    assert all_events[len(first)]['execution_id'] != first[0]['execution_id']


def test_failure_logs_skips_and_hides_exception(harness, monkeypatch, capsys):
    """Only fixed categories, never exception text, reach either output or logs."""
    monkeypatch.setattr(pipeline.bronze, 'persist_run', Mock(side_effect=RuntimeError('fictional-secret')))
    args = list(DEV)
    args[args.index('--config') + 1] = 'fictional-private-path'
    monkeypatch.setenv('NOTION_TOKEN', 'fictional-token')
    assert pipeline.main(args) == 1
    events = records()
    assert [(e['stage'], e['status']) for e in events if e['event'] == 'stage_end'] == [
        ('SCHEMA', 'SUCCESS'), ('EXTRACTION', 'SUCCESS'), ('BRONZE', 'FAILED'),
        ('SILVER', 'SKIPPED'), ('GOLD', 'SKIPPED')]
    assert events[-1]['status'] == 'FAILED' and events[-1]['exit_code'] == 1
    assert events[-1]['failure_category'] == 'STAGE_FAILURE'
    output = capsys.readouterr()
    combined = json.dumps(events) + output.out + output.err
    assert all(value not in combined for value in ('fictional-secret', 'fictional-private-path', 'fictional-token'))


def test_detection_is_conservative_and_excludes_current_execution():
    """An unmatched start is a candidate, not evidence of failure or rollback."""
    first = logs.OperationalLog('dev')
    candidates, uncertain = logs.detect_incomplete(exclude_id=first.execution_id)
    assert candidates == set() and not uncertain
    second = logs.OperationalLog('dev')
    assert first.execution_id in second.incomplete
    assert second.execution_id not in second.incomplete
    assert first.execution_id in logs.detect_incomplete()[0]
    assert first.execution_id in logs.detect_incomplete()[0]
    assert len(records()) == 2


def test_interruption_records_fixed_terminal_status(harness, monkeypatch):
    """An interrupted stage is not reported as an ordinary failure or success."""
    monkeypatch.setattr(pipeline.extractor, 'extract_workouts', Mock(side_effect=KeyboardInterrupt))
    states, _, _, code = pipeline.run(pipeline.parse_arguments(DEV))
    events = records()
    assert code == 130 and states['EXTRACTION'] == 'FAILED'
    assert events[-1]['status'] == 'INTERRUPTED' and events[-1]['exit_code'] == 130
    assert events[-1]['failure_category'] == 'INTERRUPTED'
    assert events[-1]['execution_id'] not in logs.detect_incomplete()[0]


def test_completed_execution_across_rotation_is_not_incomplete(monkeypatch):
    """A terminal event can be in a later file than its retained start event."""
    monkeypatch.setattr(logs, 'MAX_BYTES', 550)
    log = logs.OperationalLog('synthetic-test')
    log.emit('stage_start', 'STARTED', stage='SCHEMA')
    log.emit('stage_end', 'SUCCESS', stage='SCHEMA')
    log.emit('execution_end', 'SUCCESS', exit_code=0)
    assert (logs.LOG_DIR / (logs.LOG_NAME + '.1')).exists()
    assert log.execution_id not in logs.detect_incomplete()[0]


def test_rotation_is_bounded_and_sensitive_values_are_not_written(monkeypatch):
    """Repeated rotations retain only five size-limited files and allowlisted fields."""
    monkeypatch.setattr(logs, 'MAX_BYTES', 500)
    for _ in range(10):
        log = logs.OperationalLog('dev')
        log.emit('execution_end', 'SUCCESS', exit_code=0)
    files = list(logs.LOG_DIR.iterdir())
    assert len(files) <= 6 and all(path.stat().st_size <= 500 for path in files)
    assert logs.detect_incomplete()[1]
    with pytest.raises(logs.LoggingFailure):
        log.emit('fictional-secret', 'SUCCESS')
    assert 'fictional-secret' not in ''.join(path.read_text(encoding='ascii') for path in files)


def test_malformed_and_truncated_history_does_not_assert_failure():
    """Corrupt retained history is marked uncertain, and partial lines are ignored."""
    log = logs.OperationalLog('dev')
    backup = logs.LOG_DIR / (logs.LOG_NAME + '.1')
    backup.write_bytes(b'{"bad":\n')
    candidates, uncertain = logs.detect_incomplete()
    assert uncertain and log.execution_id in candidates
    active = logs.LOG_DIR / logs.LOG_NAME
    with active.open('ab') as handle:
        handle.write(b'{"truncated"')
    candidates, uncertain = logs.detect_incomplete()
    assert uncertain and log.execution_id in candidates
    with pytest.raises(logs.LoggingFailure):
        logs.OperationalLog('dev')


@pytest.mark.parametrize('case', [
    'terminal_before_start', 'duplicate_start', 'duplicate_terminal',
    'conflicting_terminal', 'environment_mismatch', 'stage_environment_mismatch',
])
def test_contradictory_execution_history_is_uncertain(case):
    """Order, duplicate boundaries and conflicting environments cannot appear trustworthy."""
    log = logs.OperationalLog('dev')
    log.emit('stage_start', 'STARTED', stage='SCHEMA')
    log.emit('execution_end', 'SUCCESS', exit_code=0)
    start, stage, terminal = records()
    if case == 'terminal_before_start':
        events = [terminal, start]
    elif case == 'duplicate_start':
        events = [start, start, terminal]
    elif case == 'duplicate_terminal':
        events = [start, terminal, terminal]
    elif case == 'conflicting_terminal':
        events = [start, terminal, {**terminal, 'status': 'FAILED', 'exit_code': 1,
                                   'failure_category': 'STAGE_FAILURE'}]
    elif case == 'environment_mismatch':
        events = [start, {**terminal, 'environment': 'synthetic-test'}]
    else:
        events = [start, {**stage, 'environment': 'synthetic-test'}, terminal]
    (logs.LOG_DIR / logs.LOG_NAME).write_text(
        ''.join(json.dumps(event) + '\n' for event in events), encoding='ascii')
    candidates, uncertain = logs.detect_incomplete()
    assert uncertain
    if case == 'terminal_before_start':
        assert log.execution_id in candidates


def test_terminal_without_retained_start_can_be_expired_history():
    """An older start may have expired, so a lone retained terminal is not corruption."""
    log = logs.OperationalLog('dev')
    log.emit('execution_end', 'SUCCESS', exit_code=0)
    terminal = records()[-1]
    (logs.LOG_DIR / logs.LOG_NAME).write_text(json.dumps(terminal) + '\n', encoding='ascii')
    assert logs.detect_incomplete() == (set(), False)


@pytest.mark.parametrize('event,status,category,exit_code', [
    ('execution_end', 'SUCCESS', 'STAGE_FAILURE', 0),
    ('execution_end', 'SUCCESS', 'INTERRUPTED', 0),
    ('execution_end', 'FAILED', None, 1),
    ('execution_end', 'FAILED', 'INTERRUPTED', 1),
    ('execution_end', 'INTERRUPTED', 'STAGE_FAILURE', 130),
    ('execution_end', 'INTERRUPTED', 'INTERRUPTED', 1),
    ('stage_end', 'FAILED', None, None),
    ('stage_end', 'SUCCESS', 'STAGE_FAILURE', None),
    ('stage_end', 'SKIPPED', 'INTERRUPTED', None),
])
def test_inconsistent_history_and_new_events_are_rejected(event, status, category, exit_code):
    """Status, category and exit code must describe the same outcome."""
    log = logs.OperationalLog('dev')
    kwargs = {'stage': 'SCHEMA'} if event == 'stage_end' else {'exit_code': exit_code}
    if category is not None:
        kwargs['failure_category'] = category
    with pytest.raises(logs.LoggingFailure):
        log.emit(event, status, **kwargs)
    base = records()[0]
    malformed = {**base, 'event': event, 'status': status}
    malformed.update(kwargs)
    if event == 'stage_end':
        malformed['stage_elapsed_seconds'] = 0
    assert not logs._valid_history_event(malformed)
    with (logs.LOG_DIR / logs.LOG_NAME).open('a', encoding='ascii') as handle:
        handle.write(json.dumps(malformed) + '\n')
    assert logs.detect_incomplete()[1]


def test_initialization_failure_stops_pipeline(harness, monkeypatch, capsys):
    """An unavailable log must stop before configuration or network access."""
    monkeypatch.setattr(logs, '_paths', Mock(side_effect=OSError('fictional-secret')))
    assert pipeline.main(DEV) == 1
    output = capsys.readouterr()
    assert harness == [] and 'Operational logging unavailable' in output.out
    assert 'fictional-secret' not in output.out + output.err


def test_initialization_interrupt_preserves_interrupt_exit(harness, monkeypatch, capsys):
    """Interrupting log setup does not start the pipeline or print a traceback."""
    monkeypatch.setattr(logs, 'OperationalLog', Mock(side_effect=KeyboardInterrupt))
    assert pipeline.main(DEV) == 130
    output = capsys.readouterr()
    assert harness == [] and 'Interrupted before pipeline processing.' in output.out
    assert output.err == ''


@pytest.mark.parametrize('method', ['is_symlink', 'is_junction'])
def test_linked_log_paths_are_rejected_before_pipeline(harness, monkeypatch, method):
    """Unsafe log-directory redirection must fail before any processing."""
    if not hasattr(Path, method):
        pytest.skip('This Python version does not expose junction checks.')
    original = getattr(Path, method)
    def redirected(path):
        return path == logs.LOG_DIR or original(path)
    monkeypatch.setattr(Path, method, redirected)
    states, _, guidance, code = pipeline.run(pipeline.parse_arguments(DEV))
    assert code == 1 and harness == []
    assert all(state == 'SKIPPED' for state in states.values())
    assert 'Operational logging unavailable' in guidance


@pytest.mark.parametrize('filename', ['pipeline.jsonl', 'pipeline.jsonl.1'])
def test_hardlinked_log_file_is_rejected_without_altering_target(harness, tmp_path, filename):
    """Existing hard links must not let logging alter an unrelated local file."""
    target = tmp_path / 'unrelated.txt'
    target.write_bytes(b'fictional evidence\n')
    logs.LOG_DIR.mkdir(parents=True)
    try:
        os.link(target, logs.LOG_DIR / filename)
    except (OSError, NotImplementedError):
        pytest.skip('Hard links are unavailable in this test environment.')
    states, _, guidance, code = pipeline.run(pipeline.parse_arguments(DEV))
    assert code == 1 and harness == [] and all(value == 'SKIPPED' for value in states.values())
    assert 'Operational logging unavailable' in guidance
    assert target.read_bytes() == b'fictional evidence\n'


@pytest.mark.parametrize('stage,fail_at', [('BRONZE', 7), ('GOLD', 11)])
def test_interrupt_during_stage_end_does_not_reclassify_success(harness, monkeypatch, stage, fail_at):
    """A flushed stage outcome can exist even if its synchronization is interrupted."""
    original = logs.os.fsync
    calls = []
    def interrupt(fd):
        calls.append(fd)
        if len(calls) == fail_at:
            raise KeyboardInterrupt
        return original(fd)
    monkeypatch.setattr(logs.os, 'fsync', interrupt)
    states, _, guidance, code = pipeline.run(pipeline.parse_arguments(DEV))
    assert code == 130 and states[stage] == 'SUCCESS'
    assert 'Interrupted during operational logging' in guidance
    assert all(states[name] == 'SKIPPED' for name in pipeline.STAGES[pipeline.STAGES.index(stage) + 1:])
    assert [(e['event'], e.get('stage'), e['status']) for e in records()
            if e.get('stage') == stage and e['event'] == 'stage_end'] == [('stage_end', stage, 'SUCCESS')]
    assert not any(e['event'] == 'execution_end' for e in records())
    if stage == 'BRONZE':
        assert 'persist' in harness and 'silver' not in harness and 'gold' not in harness


def test_interrupt_during_terminal_sync_does_not_append_another_terminal(harness, monkeypatch):
    """The terminal write may already be visible; do not add an opposing outcome."""
    original = logs.os.fsync
    calls = []
    def interrupt(fd):
        calls.append(fd)
        if len(calls) == 12:
            raise KeyboardInterrupt
        return original(fd)
    monkeypatch.setattr(logs.os, 'fsync', interrupt)
    states, _, guidance, code = pipeline.run(pipeline.parse_arguments(DEV))
    assert code == 130 and all(state == 'SUCCESS' for state in states.values())
    assert 'Interrupted during operational logging' in guidance
    terminals = [e for e in records() if e['event'] == 'execution_end']
    assert len(terminals) == 1 and terminals[0]['status'] == 'SUCCESS'


def test_interrupt_during_uncertain_commit_reporting_preserves_recovery_guidance(harness, monkeypatch):
    """A reporting interrupt must retain the original Bronze investigation reference."""
    monkeypatch.setattr(pipeline.bronze, 'persist_run',
                        Mock(side_effect=pipeline.bronze.UncertainCommitError('private')))
    original = logs.os.fsync
    calls = []
    def interrupt(fd):
        calls.append(fd)
        if len(calls) == 7:
            raise KeyboardInterrupt
        return original(fd)
    monkeypatch.setattr(logs.os, 'fsync', interrupt)
    states, _, guidance, code = pipeline.run(pipeline.parse_arguments(DEV))
    assert code == 130 and states['BRONZE'] == 'FAILED'
    assert 'Bronze commit unresolved' in guidance and 'Local run reference:' in guidance
    assert 'Interrupted during operational logging' in guidance and 'private' not in guidance
    assert not any(e['event'] == 'execution_end' for e in records())


def test_runtime_and_final_write_failures_prevent_success(harness, monkeypatch):
    """A stage or final-event write failure cannot become an overall success."""
    original = logs.OperationalLog.emit
    for failing_event in ('stage_start', 'execution_end'):
        def failing_emit(self, event, status, **kwargs):
            if event == failing_event:
                raise logs.LoggingFailure('fixed')
            return original(self, event, status, **kwargs)
        monkeypatch.setattr(logs.OperationalLog, 'emit', failing_emit)
        states, _, guidance, code = pipeline.run(pipeline.parse_arguments(DEV))
        assert code == 1 and 'Operational logging unavailable' in guidance
        if failing_event == 'stage_start':
            assert all(state == 'SKIPPED' for state in states.values())
        monkeypatch.setattr(logs.OperationalLog, 'emit', original)


@pytest.mark.parametrize('fail_at', [2, 12])
def test_real_fsync_failure_cannot_return_success(harness, monkeypatch, capsys, fail_at):
    """A real logging I/O error at stage start or the final event stops safely."""
    original = logs.os.fsync
    calls = []
    def fail_fsync(fd):
        calls.append(fd)
        if len(calls) == fail_at:
            raise OSError('fictional-secret')
        return original(fd)
    monkeypatch.setattr(logs.os, 'fsync', fail_fsync)
    assert pipeline.main(DEV) == 1
    output = capsys.readouterr()
    assert len(calls) == fail_at and 'Operational logging unavailable' in output.out
    assert 'fictional-secret' not in output.out + output.err
    if fail_at == 2:
        assert harness == []


def test_logging_failure_preserves_existing_uncertain_commit_guidance(harness, monkeypatch):
    """A secondary logging failure does not replace the original recovery guidance."""
    monkeypatch.setattr(pipeline.bronze, 'persist_run',
                        Mock(side_effect=pipeline.bronze.UncertainCommitError('private')))
    original = logs.OperationalLog.emit
    def failing_emit(self, event, status, **kwargs):
        if event == 'stage_end' and status == 'FAILED':
            raise logs.LoggingFailure('fixed')
        return original(self, event, status, **kwargs)
    monkeypatch.setattr(logs.OperationalLog, 'emit', failing_emit)
    states, _, guidance, code = pipeline.run(pipeline.parse_arguments(DEV))
    assert code == 1 and states['BRONZE'] == 'FAILED'
    assert 'Bronze commit unresolved' in guidance and 'Operational logging unavailable' in guidance
    assert 'private' not in guidance


def test_flush_and_rotation_failures_raise_safe_errors(monkeypatch):
    """Flush and rotation exceptions are observable, without leaking OS details."""
    original_open = Path.open
    class FlushFailure:
        def __init__(self, handle):
            self.handle = handle
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.handle.close()
        def write(self, data):
            return self.handle.write(data)
        def flush(self):
            raise OSError('fictional-secret')
    def faulty_open(path, mode='r', *args, **kwargs):
        handle = original_open(path, mode, *args, **kwargs)
        return FlushFailure(handle) if mode == 'ab' else handle
    monkeypatch.setattr(Path, 'open', faulty_open)
    with pytest.raises(logs.LoggingFailure, match='Operational logging unavailable'):
        logs.OperationalLog('dev')
    monkeypatch.setattr(Path, 'open', original_open)
    # Use a separate empty directory because the failed flush may leave a partial line.
    monkeypatch.setattr(logs, 'LOG_DIR', logs.LOG_DIR.parent / 'second')
    monkeypatch.setattr(logs, 'MAX_BYTES', 400)
    log = logs.OperationalLog('dev')
    monkeypatch.setattr(logs.os, 'replace', Mock(side_effect=OSError('fictional-secret')))
    with pytest.raises(logs.LoggingFailure, match='Operational logging unavailable'):
        log.emit('stage_start', 'STARTED', stage='SCHEMA')


def test_rejected_args_and_help_create_no_logs(monkeypatch):
    """Argument parsing must not initialize logging or pipeline processing."""
    assert pipeline.main(['--environment', 'fictional-secret']) == 2
    assert not logs.LOG_DIR.exists()
    with pytest.raises(SystemExit) as result:
        pipeline.main(['--help'])
    assert result.value.code == 0 and not logs.LOG_DIR.exists()
