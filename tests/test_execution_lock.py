"""Windows lock tests using only isolated temporary files and fictional stages."""

import errno
import os
from pathlib import Path
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from scripts import execution_lock
from scripts import run_pipeline as pipeline
from test_run_pipeline import DEV, harness


pytestmark = pytest.mark.skipif(execution_lock.msvcrt is None, reason='Windows msvcrt locking is unavailable.')


@pytest.fixture(autouse=True)
def isolated_paths(monkeypatch, tmp_path):
    """Use one isolated lock and log destination for all tests in this module."""
    monkeypatch.setattr(execution_lock, 'LOCK_FILE', tmp_path / 'data' / 'private' / 'locks' / 'pipeline.lock')
    monkeypatch.setattr(pipeline.operational_logging, 'LOG_DIR', tmp_path / 'data' / 'private' / 'logs')
    monkeypatch.setattr(pipeline.local_notifications, 'notify', Mock())


def holder(path):
    """Start a child that announces acquisition and waits for a deterministic signal."""
    code = (
        'import sys; from pathlib import Path; from scripts import execution_lock as lock; '
        'lock.LOCK_FILE=Path(sys.argv[1]); '
        'guard=lock.ExecutionLock(); guard.__enter__(); '
        'print("READY", flush=True); sys.stdin.read(1); guard.__exit__(None,None,None)'
    )
    process = subprocess.Popen([sys.executable, '-B', '-u', '-c', code, str(path)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert pool.submit(process.stdout.readline).result(timeout=15).strip() == 'READY'
        except BaseException:
            process.kill()
            process.wait(timeout=10)
            raise
    return process


def test_existing_unlocked_file_allows_acquisition_and_release():
    """File existence alone is never treated as evidence of an active lock."""
    execution_lock.LOCK_FILE.parent.mkdir(parents=True)
    execution_lock.LOCK_FILE.write_bytes(b'')
    with execution_lock.ExecutionLock():
        assert execution_lock.LOCK_FILE.exists()
    with execution_lock.ExecutionLock():
        assert execution_lock.LOCK_FILE.exists()


def test_real_concurrent_child_rejects_pipeline_without_logging(tmp_path):
    """A second real process exits promptly with code 3 and never initializes logging."""
    path = execution_lock.LOCK_FILE
    process = holder(path)
    try:
        code = (
            'import sys; from pathlib import Path; from scripts import execution_lock as lock; '
            'from scripts import run_pipeline as pipeline; lock.LOCK_FILE=Path(sys.argv[1]); '
            'pipeline.operational_logging.OperationalLog=lambda *a: (_ for _ in ()).throw(RuntimeError("must not log")); '
            'sys.exit(pipeline.main(["--environment","synthetic-test","--allow-test-write"]))'
        )
        started = time.monotonic()
        result = subprocess.run([sys.executable, '-B', '-c', code, str(path)], capture_output=True,
                                text=True, timeout=15)
        assert result.returncode == 3 and time.monotonic() - started < 15
        assert 'already in progress' in result.stdout and result.stderr == ''
        assert not pipeline.operational_logging.LOG_DIR.exists()
    finally:
        process.stdin.write('x')
        process.stdin.flush()
        assert process.wait(timeout=15) == 0
    with execution_lock.ExecutionLock():
        pass


def test_forced_child_termination_releases_the_os_lock():
    """The operating system releases a terminated holder without deleting its file."""
    process = holder(execution_lock.LOCK_FILE)
    process.kill()
    process.wait(timeout=15)
    assert execution_lock.LOCK_FILE.exists()
    with execution_lock.ExecutionLock():
        pass


@pytest.mark.parametrize('failure', [RuntimeError('fictional-secret'), KeyboardInterrupt()])
def test_pipeline_releases_after_failure_and_interrupt(harness, monkeypatch, failure):
    """Failures and interrupts do not leave the lock held or expose exception text."""
    monkeypatch.setattr(pipeline.extractor, 'extract_workouts', Mock(side_effect=failure))
    states, _, _, status = pipeline.run(pipeline.parse_arguments(DEV))
    assert status in (1, 130) and states['EXTRACTION'] == 'FAILED'
    with execution_lock.ExecutionLock():
        pass


def test_lock_remains_held_until_terminal_logging_finishes(harness, monkeypatch):
    """A competing acquisition during terminal logging must not succeed."""
    original = pipeline.operational_logging.OperationalLog.emit
    checked = []
    def inspect(self, event, status, **kwargs):
        if event == 'execution_end':
            with pytest.raises(execution_lock.LockBusy):
                with execution_lock.ExecutionLock():
                    pass
            checked.append(True)
        return original(self, event, status, **kwargs)
    monkeypatch.setattr(pipeline.operational_logging.OperationalLog, 'emit', inspect)
    assert pipeline.run(pipeline.parse_arguments(DEV))[3] == 0
    assert checked == [True]


def test_logging_initializes_only_after_lock_acquisition(harness, monkeypatch):
    """Even initialization of the shared log occurs inside the lock lifetime."""
    original = pipeline.operational_logging.OperationalLog
    checked = []
    def inspect(*args):
        with pytest.raises(execution_lock.LockBusy):
            with execution_lock.ExecutionLock():
                pass
        checked.append(True)
        return original(*args)
    monkeypatch.setattr(pipeline.operational_logging, 'OperationalLog', inspect)
    assert pipeline.run(pipeline.parse_arguments(DEV))[3] == 0
    assert checked == [True]


def test_lock_failure_occurs_before_logging_or_pipeline(monkeypatch, capsys):
    """Lock initialization errors use fixed diagnostics and perform no later work."""
    monkeypatch.setattr(execution_lock, '_check_path', Mock(side_effect=OSError('fictional-secret')))
    forbidden = Mock(side_effect=AssertionError('logging must not begin'))
    monkeypatch.setattr(pipeline.operational_logging, 'OperationalLog', forbidden)
    assert pipeline.main(DEV) == 1
    forbidden.assert_not_called()
    output = capsys.readouterr()
    assert 'Pipeline lock unavailable' in output.out and 'fictional-secret' not in output.out + output.err


def test_unsupported_lock_platform_has_no_unlocked_fallback(monkeypatch):
    """Unavailable Windows locking must stop before creating the lock file."""
    monkeypatch.setattr(execution_lock, 'msvcrt', None)
    with pytest.raises(execution_lock.LockError):
        with execution_lock.ExecutionLock():
            pass
    assert not execution_lock.LOCK_FILE.exists()


@pytest.mark.parametrize('failure', [OSError(errno.EIO, 'fictional-secret'), PermissionError('fictional-secret')])
def test_lock_system_errors_are_not_contention(monkeypatch, failure):
    """Opening failures are operational errors, not evidence that a peer holds the lock."""
    monkeypatch.setattr(execution_lock.os, 'open', Mock(side_effect=failure))
    with pytest.raises(execution_lock.LockError) as error:
        with execution_lock.ExecutionLock():
            pass
    assert not isinstance(error.value, execution_lock.LockBusy)
    assert 'fictional-secret' not in str(error.value)


@pytest.mark.parametrize('error_number,windows_error,expected_code', [
    (errno.EACCES, None, 3),
    (errno.EACCES, 33, 3),
    (errno.EIO, 33, 3),
    (errno.EACCES, 36, 1),
    (errno.EACCES, 5, 1),
    (errno.EAGAIN, None, 1),
    (errno.EDEADLK, None, 1),
    (errno.EIO, None, 1),
])
def test_locking_error_classification_prefers_windows_code(monkeypatch, capsys, error_number, windows_error, expected_code):
    """Only an actual locking violation, or documented CRT fallback, is contention."""
    class FictionalLockError(OSError):
        def __init__(self):
            super().__init__(error_number, 'fictional-secret')
            self.winerror = windows_error
    monkeypatch.setattr(execution_lock.msvcrt, 'locking', Mock(side_effect=FictionalLockError()))
    forbidden = Mock(side_effect=AssertionError('logging must not start'))
    monkeypatch.setattr(pipeline.operational_logging, 'OperationalLog', forbidden)
    assert pipeline.main(DEV) == expected_code
    forbidden.assert_not_called()
    output = capsys.readouterr()
    assert 'fictional-secret' not in output.out + output.err
    assert ('already in progress' in output.out) == (expected_code == 3)


@pytest.mark.parametrize('unsafe', ['symlink', 'hardlink', 'directory', 'junction'])
def test_unsafe_existing_lock_paths_fail_closed(tmp_path, unsafe, monkeypatch):
    """Redirected, linked and nonregular lock destinations cannot be used."""
    path = execution_lock.LOCK_FILE
    path.parent.mkdir(parents=True)
    if unsafe == 'hardlink':
        target = tmp_path / 'unrelated'
        target.write_bytes(b'unchanged')
        try:
            os.link(target, path)
        except OSError:
            pytest.skip('Hard links are unavailable.')
    elif unsafe == 'symlink':
        target = tmp_path / 'unrelated'
        target.write_bytes(b'unchanged')
        try:
            path.symlink_to(target)
        except OSError:
            pytest.skip('Symbolic-link creation is unavailable.')
    elif unsafe == 'junction':
        if not hasattr(Path, 'is_junction'):
            pytest.skip('Junction detection is unavailable.')
        original = Path.is_junction
        monkeypatch.setattr(Path, 'is_junction', lambda p: p == path or original(p))
    else:
        path.mkdir()
    with pytest.raises(execution_lock.LockError):
        with execution_lock.ExecutionLock():
            pass
    if unsafe in ('hardlink', 'symlink'):
        assert target.read_bytes() == b'unchanged'


def test_symbolic_link_check_does_not_require_link_creation(monkeypatch):
    """Exercise link rejection even where Windows disallows creating test symlinks."""
    original = Path.is_symlink
    monkeypatch.setattr(Path, 'is_symlink',
                        lambda path: path == execution_lock.LOCK_FILE.parent or original(path))
    with pytest.raises(execution_lock.LockError):
        with execution_lock.ExecutionLock():
            pass


def test_invalid_args_and_help_never_acquire_lock(monkeypatch):
    """Argument rejection and help happen before any lock-file access."""
    forbidden = Mock(side_effect=AssertionError('lock was touched'))
    monkeypatch.setattr(execution_lock, 'ExecutionLock', forbidden)
    assert pipeline.main(['--environment', 'bad']) == 2
    with pytest.raises(SystemExit):
        pipeline.main(['--help'])
    assert pipeline.run(object())[3] == 2
    forbidden.assert_not_called()


def test_uncertain_recovery_guidance_survives_release_failure(harness, monkeypatch):
    """A secondary release failure cannot hide the original commit investigation."""
    monkeypatch.setattr(pipeline.bronze, 'persist_run',
                        Mock(side_effect=pipeline.bronze.UncertainCommitError('private')))
    original = execution_lock.ExecutionLock.__exit__
    def failing_release(self, *args):
        original(self, *args)
        raise OSError('private')
    monkeypatch.setattr(execution_lock.ExecutionLock, '__exit__', failing_release)
    _, _, guidance, status = pipeline.run(pipeline.parse_arguments(DEV))
    assert status == 1 and 'Bronze commit unresolved' in guidance and 'lock release failed' in guidance
    assert 'private' not in guidance
