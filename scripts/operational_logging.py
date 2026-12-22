"""Write bounded, sanitized operational events without global logging handlers."""

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import time
from uuid import UUID, uuid4


LOG_DIR = Path(__file__).resolve().parent.parent / 'data' / 'private' / 'logs'
LOG_NAME = 'pipeline.jsonl'
MAX_BYTES = 5 * 1024 * 1024
BACKUPS = 5
STAGES = ('SCHEMA', 'EXTRACTION', 'BRONZE', 'SILVER', 'GOLD')


class LoggingFailure(RuntimeError):
    """A fixed logging failure that does not expose filesystem details."""


def _unsafe(path):
    """Reject links and junctions before accessing a log directory or file."""
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def _paths():
    """Return fixed log paths after checking that none redirect elsewhere."""
    # Check each component below the repository; tests substitute a temporary root.
    root = LOG_DIR
    for path in (root.parent.parent, root.parent, root):
        if _unsafe(path):
            raise LoggingFailure('Operational logging unavailable.')
    paths = [root / LOG_NAME] + [root / (LOG_NAME + '.' + str(i)) for i in range(1, BACKUPS + 1)]
    if any(_unsafe(path) or (path.exists() and path.stat().st_nlink > 1) for path in paths):
        raise LoggingFailure('Operational logging unavailable.')
    return paths


def _valid_history_event(event):
    """Accept only complete events with the expected safe fields and values."""
    if not isinstance(event, dict):
        return False
    required = {'timestamp', 'execution_id', 'environment', 'event', 'status', 'elapsed_seconds'}
    if not required <= event.keys() or event.keys() - required - {
            'stage', 'stage_elapsed_seconds', 'failure_category', 'exit_code'}:
        return False
    try:
        stamp = datetime.fromisoformat(event['timestamp'])
        identifier = event['execution_id']
        if stamp.utcoffset() is None or stamp.utcoffset().total_seconds() != 0:
            return False
        if not isinstance(identifier, str) or str(UUID(identifier)) != identifier:
            return False
        elapsed = event['elapsed_seconds']
        if type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0:
            return False
        if event['environment'] not in ('dev', 'synthetic-test'):
            return False
        kind, status = event['event'], event['status']
        if kind == 'execution_start':
            return status == 'STARTED' and set(event) == required
        if kind == 'execution_end':
            expected = {'SUCCESS': (0, None), 'FAILED': (1, 'STAGE_FAILURE'),
                        'INTERRUPTED': (130, 'INTERRUPTED')}
            return (status in expected and type(event.get('exit_code')) is int
                    and (event['exit_code'], event.get('failure_category')) == expected[status]
                    and set(event) <= required | {'exit_code', 'failure_category'}
                    and ('failure_category' not in event if status == 'SUCCESS' else True))
        if kind not in ('stage_start', 'stage_end') or event.get('stage') not in STAGES:
            return False
        if kind == 'stage_start':
            return status == 'STARTED' and set(event) == required | {'stage'}
        duration = event.get('stage_elapsed_seconds')
        category = event.get('failure_category')
        return (status in ('SUCCESS', 'FAILED', 'SKIPPED') and type(duration) in (int, float)
                and math.isfinite(duration) and duration >= 0
                and set(event) <= required | {'stage', 'stage_elapsed_seconds', 'failure_category'}
                and (category in ('STAGE_FAILURE', 'INTERRUPTED') if status == 'FAILED'
                     else 'failure_category' not in event))
    except (TypeError, ValueError, OverflowError):
        return False


def detect_incomplete(exclude_id=None):
    """Return candidate IDs and a history-warning flag without asserting failure.

    Only valid execution boundaries are used. Corrupt or expired history makes
    the retained evidence incomplete, so no candidate is classified as failed.
    """
    try:
        paths = _paths()
        executions = {}
        uncertain = paths[-1].exists()
        existing_backups = [i for i in range(1, len(paths)) if paths[i].exists()]
        if existing_backups and existing_backups != list(range(1, max(existing_backups) + 1)):
            uncertain = True
        for path in reversed(paths):
            if not path.exists():
                continue
            if not path.is_file() or path.stat().st_size > MAX_BYTES:
                raise LoggingFailure('Operational logging unavailable.')
            data = path.read_bytes()
            if len(data) > MAX_BYTES:
                raise LoggingFailure('Operational logging unavailable.')
            terminated = not data or data.endswith(b'\n')
            if not terminated:
                uncertain = True
            lines = data.splitlines()
            if not terminated:
                lines = lines[:-1]
            for line in lines:
                try:
                    event = json.loads(line)
                    if not _valid_history_event(event):
                        raise ValueError
                    identifier = event['execution_id']
                    kind = event['event']
                    state = executions.setdefault(identifier, {
                        'environment': event['environment'], 'start': False,
                        'end': False, 'end_after_start': False,
                    })
                    if state['environment'] != event['environment']:
                        uncertain = True
                    if kind == 'execution_start':
                        # A terminal without a retained start can be old history,
                        # but it cannot legitimately precede a later retained start.
                        if state['start'] or state['end']:
                            uncertain = True
                        state['start'] = True
                        state['end_after_start'] = False
                    elif kind == 'execution_end':
                        if state['end']:
                            uncertain = True
                        state['end'] = True
                        if state['start']:
                            state['end_after_start'] = True
                except (ValueError, TypeError, KeyError, UnicodeError):
                    uncertain = True
        candidates = {identifier for identifier, state in executions.items()
                      if state['start'] and not state['end_after_start']}
        candidates.discard(exclude_id)
        return candidates, uncertain
    except LoggingFailure:
        raise
    except Exception:
        raise LoggingFailure('Operational logging unavailable.') from None


class OperationalLog:
    """Persist allowlisted events for one validated execution."""

    def __init__(self, environment):
        """Initialize the fixed destination and capture a monotonic start time."""
        if environment not in ('dev', 'synthetic-test'):
            raise LoggingFailure('Operational logging unavailable.')
        self.environment = environment
        self.execution_id = str(uuid4())
        self.started = time.monotonic()
        self.stage_started = {}
        try:
            _paths()
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            _paths()
            self.incomplete, self.history_uncertain = detect_incomplete(self.execution_id)
            self.emit('execution_start', 'STARTED')
        except Exception:
            raise LoggingFailure('Operational logging unavailable.') from None

    def emit(self, event, status, *, stage=None, failure_category=None, exit_code=None):
        """Validate fixed event fields, then rotate and flush one JSON line."""
        allowed = {
            'execution_start': ('STARTED',),
            'stage_start': ('STARTED',),
            'stage_end': ('SUCCESS', 'FAILED', 'SKIPPED'),
            'execution_end': ('SUCCESS', 'FAILED', 'INTERRUPTED'),
        }
        if (event not in allowed or status not in allowed[event]
                or (event.startswith('stage_') and stage not in STAGES)
                or (not event.startswith('stage_') and stage is not None)
                or (failure_category is not None and failure_category not in ('STAGE_FAILURE', 'INTERRUPTED'))
                or (event == 'execution_end' and
                    (type(exit_code) is not int or (exit_code, failure_category) != {
                        'SUCCESS': (0, None), 'FAILED': (1, 'STAGE_FAILURE'),
                        'INTERRUPTED': (130, 'INTERRUPTED')}[status]))
                or (event != 'execution_end' and exit_code is not None)
                or (event == 'stage_end' and
                    (failure_category not in ('STAGE_FAILURE', 'INTERRUPTED') if status == 'FAILED'
                     else failure_category is not None))
                or (event in ('execution_start', 'stage_start') and failure_category is not None)):
            raise LoggingFailure('Operational logging unavailable.')
        try:
            elapsed = time.monotonic() - self.started
            if not math.isfinite(elapsed) or elapsed < 0:
                raise ValueError
            now = time.monotonic()
            if event == 'stage_start':
                self.stage_started[stage] = now
            record = {
                'timestamp': datetime.now(timezone.utc).isoformat(),
                'execution_id': self.execution_id,
                'environment': self.environment,
                'event': event,
                'status': status,
                'elapsed_seconds': round(elapsed, 6),
            }
            if stage is not None:
                record['stage'] = stage
            if event == 'stage_end':
                duration = 0.0 if status == 'SKIPPED' else now - self.stage_started[stage]
                if not math.isfinite(duration) or duration < 0:
                    raise ValueError
                record['stage_elapsed_seconds'] = round(duration, 6)
            if failure_category is not None:
                record['failure_category'] = failure_category
            if exit_code is not None:
                record['exit_code'] = exit_code
            encoded = (json.dumps(record, separators=(',', ':'), allow_nan=False) + '\n').encode('ascii')
            paths = _paths()
            active = paths[0]
            if active.exists() and (not active.is_file() or active.stat().st_size > MAX_BYTES):
                raise ValueError
            if active.exists() and active.stat().st_size:
                # Do not append a new event to an interrupted, unterminated record.
                with active.open('rb') as handle:
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b'\n':
                        raise ValueError
            if (active.stat().st_size if active.exists() else 0) + len(encoded) > MAX_BYTES:
                # Descending moves preserve five bounded backup files.
                if paths[-1].exists():
                    paths[-1].unlink()
                for i in range(BACKUPS - 1, -1, -1):
                    if paths[i].exists():
                        os.replace(paths[i], paths[i + 1])
            if len(encoded) > MAX_BYTES:
                raise ValueError
            with active.open('ab') as handle:
                if handle.write(encoded) != len(encoded):
                    raise OSError
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            raise LoggingFailure('Operational logging unavailable.') from None
