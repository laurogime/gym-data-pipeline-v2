"""Exercise sanitized notifications and orchestration without Windows popups."""

import json
import subprocess
from unittest.mock import Mock

import pytest

from scripts import local_notifications as notices
from scripts import run_pipeline as pipeline
from test_run_pipeline import DEV, harness


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Keep all execution state temporary and intercept every notification."""
    monkeypatch.setattr(pipeline.execution_lock, 'LOCK_FILE', tmp_path / 'lock')
    monkeypatch.setattr(pipeline.operational_logging, 'LOG_DIR', tmp_path / 'logs')
    monkeypatch.setattr(notices, 'notify', Mock(return_value=False))


def test_success_and_invalid_arguments_do_not_notify(harness):
    """Success and rejected CLI input are not pipeline failure events."""
    assert pipeline.main(DEV) == 0
    assert pipeline.main(['--environment', 'bad']) == 2
    notices.notify.assert_not_called()


@pytest.mark.parametrize('owner,method,stage', [
    ('extractor', 'extract_workouts', 'EXTRACTION'),
    ('silver', 'transform', 'SILVER'),
    ('gold', 'publish', 'GOLD'),
])
def test_stage_failure_is_sanitized(harness, monkeypatch, owner, method, stage):
    """Failures retain their original result and supply only a fixed stage."""
    monkeypatch.setattr(getattr(pipeline, owner), method, Mock(side_effect=RuntimeError('secret-id')))
    states, _, _, code = pipeline.run(pipeline.parse_arguments(DEV))
    assert code == 1 and states[stage] == 'FAILED'
    assert notices.notify.call_args.args[:2] == ('failure', stage)
    assert 'secret-id' not in repr(notices.notify.call_args)


def test_logging_failure_and_lock_contention(harness, monkeypatch):
    """Initialization errors notify safely; contention must not alert."""
    monkeypatch.setattr(pipeline.operational_logging, 'OperationalLog', Mock(side_effect=RuntimeError('secret')))
    assert pipeline.run(pipeline.parse_arguments(DEV))[3] == 1
    assert notices.notify.call_args.args[:2] == ('failure', 'OPERATIONAL')
    notices.notify.reset_mock()
    monkeypatch.setattr(pipeline.execution_lock, 'ExecutionLock', Mock(side_effect=pipeline.execution_lock.LockBusy()))
    assert pipeline.run(pipeline.parse_arguments(DEV))[3] == 3
    notices.notify.assert_not_called()


@pytest.mark.parametrize('incomplete,uncertain,expected', [(True, False, True), (False, True, False), (True, True, True)])
def test_history_warning_requires_incomplete_candidate(harness, monkeypatch, incomplete, uncertain, expected):
    """Uncertain history alone is silent; a retained candidate still needs investigation."""
    monkeypatch.setattr(pipeline.operational_logging, 'detect_incomplete', lambda *args: ({'fictional'} if incomplete else set(), uncertain))
    assert pipeline.run(pipeline.parse_arguments(DEV))[3] == 0
    assert notices.notify.called == expected
    if expected:
        assert notices.notify.call_args.args[:2] == ('incomplete', 'OPERATIONAL')


def test_incomplete_candidate_with_all_rotated_backups_warns(harness):
    """Real history detection retains a recent candidate despite older expired history."""
    logs = pipeline.operational_logging
    logs.LOG_DIR.mkdir(parents=True)
    # The oldest retained backup makes history uncertain without invalidating a recent start.
    for number in range(1, logs.BACKUPS + 1):
        (logs.LOG_DIR / f'{logs.LOG_NAME}.{number}').write_text('', encoding='ascii')
    identifier = '00000000-0000-4000-8000-000000000001'
    event = {'timestamp': '2026-01-01T00:00:00+00:00', 'execution_id': identifier,
             'environment': 'dev', 'event': 'execution_start', 'status': 'STARTED',
             'elapsed_seconds': 0}
    (logs.LOG_DIR / logs.LOG_NAME).write_text(json.dumps(event) + '\n', encoding='ascii')
    assert logs.detect_incomplete() == ({identifier}, True)
    states, _, _, code = pipeline.run(pipeline.parse_arguments(DEV))
    assert code == 0 and all(state == 'SUCCESS' for state in states.values())
    notices.notify.assert_called_once()
    assert notices.notify.call_args.args[:2] == ('incomplete', 'OPERATIONAL')
    assert identifier not in repr(notices.notify.call_args)


@pytest.mark.parametrize('error', [RuntimeError('private'), TimeoutError(), KeyboardInterrupt()])
def test_notification_failure_preserves_uncertain_commit_guidance(harness, monkeypatch, error):
    """Delivery failures cannot erase the controller's recovery guidance."""
    monkeypatch.setattr(pipeline.bronze, 'persist_run', Mock(side_effect=pipeline.bronze.UncertainCommitError('secret')))
    notices.notify.side_effect = error
    states, _, guidance, code = pipeline.run(pipeline.parse_arguments(DEV))
    assert code == 1 and states['BRONZE'] == 'FAILED' and 'commit unresolved' in guidance
    assert notices.notify.call_args.args[:2] == ('unknown', 'BRONZE')


def test_delivery_occurs_after_lock_release(harness, monkeypatch):
    """A separate acquisition succeeds during the mocked delivery attempt."""
    monkeypatch.setattr(pipeline.extractor, 'extract_workouts', Mock(side_effect=RuntimeError()))
    def deliver(*args):
        with pipeline.execution_lock.ExecutionLock():
            return True
    notices.notify.side_effect = deliver
    assert pipeline.run(pipeline.parse_arguments(DEV))[3] == 1
    notices.notify.assert_called_once()


def test_native_transport_is_bounded_and_uses_fixed_json(monkeypatch):
    """No exception or identifier is interpolated into the PowerShell program."""
    # Restore the actual function from its module definition without making a popup.
    monkeypatch.undo()
    monkeypatch.setattr(notices.sys, 'platform', 'win32')
    send = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(notices.subprocess, 'run', send)
    assert notices.notify('failure', 'EXTRACTION', 2.5)
    args, kwargs = send.call_args
    assert kwargs['timeout'] == 8 and 'EXTRACTION' in json.loads(kwargs['input'])['text']
    assert 'EXTRACTION' not in args[0][-1]
    assert not notices.notify('secret', 'EXTRACTION', 1)
    send.side_effect = subprocess.TimeoutExpired('powershell', 8)
    assert not notices.notify('failure', 'GOLD', 1)
