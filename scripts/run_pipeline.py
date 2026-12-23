"""Coordinate the existing pipeline with explicit environment authorization."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import time
from uuid import UUID, uuid4

from scripts import extract_notion_workouts as extractor
from scripts import ingest_bronze as bronze
from scripts import publish_gold as gold
from scripts import transform_silver as silver
from scripts import verify_notion_schema as schema
from scripts import operational_logging
from scripts import execution_lock
from scripts import local_notifications
from scripts.database import connect_database


FIXTURES = Path(__file__).resolve().parent.parent / 'tests' / 'fixtures' / 'orchestration'
STAGES = ('SCHEMA', 'EXTRACTION', 'BRONZE', 'SILVER', 'GOLD')
SOURCES = ('exercise_entries', 'workout_log', 'exercise')
INVENTORY_SIZE_LIMIT = 2_000_000


class PipelineError(RuntimeError):
    """Represent a fixed, safe orchestration failure."""


class InvalidPersistenceResult(PipelineError):
    """Indicate that persistence returned an unusable result after a possible commit."""


class LoggingInterrupted(KeyboardInterrupt):
    """Distinguish interruption while recording events from interruption in a stage."""


def _emit_event(log, *args, **kwargs):
    """Stop recording after an interrupt, since the event may already be on disk."""
    try:
        log.emit(*args, **kwargs)
    except KeyboardInterrupt:
        raise LoggingInterrupted from None


class SafeParser(argparse.ArgumentParser):
    """Prevent argument errors from reflecting untrusted values."""

    def error(self, message):
        """Raise a fixed error without displaying invalid arguments."""
        raise PipelineError('Invalid arguments.')


class SingleOccurrence(argparse.Action):
    """Store an option once, rejecting repeated values without reflecting input."""

    def __call__(self, parser, namespace, values, option_string=None):
        """Record one parsed option or raise a safe error on repetition."""
        seen = getattr(namespace, '_seen_options', set())
        if self.dest in seen:
            parser.error('Repeated option.')
        seen.add(self.dest)
        namespace._seen_options = seen
        setattr(namespace, self.dest, True if self.nargs == 0 else values)


def parse_arguments(argv=None):
    """Validate environment and authorizations before any external access."""
    parser = SafeParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--environment', required=True, choices=('dev', 'synthetic-test'), action=SingleOccurrence)
    parser.add_argument('--config', action=SingleOccurrence)
    parser.add_argument('--allow-live-extraction', action=SingleOccurrence, nargs=0, default=False)
    parser.add_argument('--allow-live-processing', action=SingleOccurrence, nargs=0, default=False)
    parser.add_argument('--allow-test-write', action=SingleOccurrence, nargs=0, default=False)
    args = parser.parse_args(argv)
    _validate_arguments(args)
    return args


def _validate_arguments(args):
    """Check authorization before a direct or CLI invocation can acquire the lock."""
    try:
        if any(type(value) is not bool for value in (
                args.allow_live_extraction, args.allow_live_processing, args.allow_test_write)):
            raise PipelineError('Invalid authorization.')
        if args.environment == 'dev':
            if (not isinstance(args.config, str) or not args.config
                    or not args.allow_live_extraction or not args.allow_live_processing or args.allow_test_write):
                raise PipelineError('Invalid authorization.')
        elif (args.environment != 'synthetic-test' or args.config is not None
              or args.allow_live_extraction or args.allow_live_processing or not args.allow_test_write):
            raise PipelineError('Invalid authorization.')
    except AttributeError:
        raise PipelineError('Invalid authorization.')


def load_fixture(name):
    """Read one fixed fictional fixture, failing without exposing local paths."""
    if name not in ('configuration', 'metadata', 'extraction'):
        raise PipelineError('Invalid synthetic fixture.')
    try:
        return schema.decode_json((FIXTURES / (name + '.json')).read_text(encoding='utf-8'))
    except Exception:
        raise PipelineError('Synthetic fixture could not be loaded.') from None


def _canonical(value):
    """Require a canonical version-four UUID for inventoried synthetic identities."""
    if not isinstance(value, str):
        raise PipelineError('Invalid campaign inventory.')
    try:
        result = UUID(value)
    except ValueError:
        raise PipelineError('Invalid campaign inventory.') from None
    if result.version != 4 or str(result) != value:
        raise PipelineError('Invalid campaign inventory.')
    return value


def inventory_path():
    """Validate the protected, explicit temporary inventory path without opening it."""
    raw = os.environ.get('GYM_V2_ORCHESTRATION_INVENTORY')
    if not raw:
        raise PipelineError('Synthetic campaign inventory is required.')
    path = Path(raw)
    parent = path.parent
    if (not path.is_absolute() or not parent.is_dir() or parent.is_symlink()
            or (hasattr(parent, 'is_junction') and parent.is_junction())
            or parent.resolve() != Path(tempfile.gettempdir()).resolve()
            or not re.fullmatch(r'gym-v2-orchestration-[0-9a-f-]{36}\.jsonl', path.name)
            or path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())):
        raise PipelineError('Synthetic campaign inventory is invalid.')
    _canonical(path.name[len('gym-v2-orchestration-'):-len('.jsonl')])
    return path


def campaign_inventory(path, extraction, *, create=True):
    """Create or validate an inventory and return its known runs and fixed fixture pages."""
    pages = {name: sorted(_canonical(record['page_id']) for record in extraction['sources'][name]['records'])
             for name in SOURCES}
    if any(not pages[name] or len(pages[name]) != len(set(pages[name])) for name in SOURCES):
        raise PipelineError('Invalid synthetic fixture identities.')
    if len({item for group in pages.values() for item in group}) != sum(map(len, pages.values())):
        raise PipelineError('Invalid synthetic fixture identities.')
    targets = sorted({_canonical(target['id']) for record in extraction['sources']['exercise_entries']['records']
                      for field in ('exercise', 'workout_log') for target in record['properties'][field]['value']})
    if set(targets) != set(pages['exercise'] + pages['workout_log']):
        raise PipelineError('Invalid synthetic fixture relations.')
    try:
        # First use reserves an empty file. Existing files represent a resumable campaign.
        if create:
            try:
                with path.open('x', encoding='ascii') as handle:
                    handle.flush()
                    os.fsync(handle.fileno())
            except FileExistsError:
                pass
        if not path.is_file() or path.is_symlink() or path.stat().st_size > INVENTORY_SIZE_LIMIT:
            raise PipelineError('Invalid campaign inventory.')
        data = path.read_bytes()
        if len(data) > INVENTORY_SIZE_LIMIT or (data and not data.endswith(b'\n')):
            raise PipelineError('Invalid campaign inventory.')
        rows = [json.loads(line) for line in data.decode('ascii').splitlines()]
        rows_by_run = {}
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'run_id', 'pages', 'targets', 'payloads'}:
                raise PipelineError('Invalid campaign inventory.')
            run = _canonical(row['run_id'])
            if (run in rows_by_run or row['pages'] != pages or row['targets'] != targets
                    or not isinstance(row['payloads'], dict)
                    or set(row['payloads']) != {item for group in pages.values() for item in group}
                    or any(not isinstance(value, str) for value in row['payloads'].values())):
                raise PipelineError('Invalid campaign inventory.')
            rows_by_run[run] = row['payloads']
        return rows_by_run, pages, targets
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        raise PipelineError('Invalid campaign inventory.') from None


def guard_test_campaign(inventory, pages):
    """Reject non-inventoried rows in all twelve test tables before any write.

    A single writer is an operational prerequisite; these read checks do not lock
    the independent controller transactions against another process.
    """
    runs = list(inventory)
    all_pages = pages['exercise_entries'] + pages['workout_log'] + pages['exercise']
    checks = [
        ('bronze.ingestion_runs', 'run_id', runs),
        ('bronze.source_records', 'run_id', runs),
        ('bronze.source_records', 'page_id', all_pages),
        ('silver.exercises', 'page_id', pages['exercise']),
        ('silver.workout_sessions', 'page_id', pages['workout_log']),
        ('silver.exercise_entries', 'page_id', pages['exercise_entries']),
        ('silver.measurement_versions', 'entry_id', pages['exercise_entries']),
        ('silver.measurement_versions', 'run_id', runs),
        ('silver.relationship_history', 'entry_id', pages['exercise_entries']),
        ('silver.relationship_history', 'run_id', runs),
        ('silver.validation_issues', 'page_id', all_pages),
        ('silver.validation_issues', 'run_id', runs),
        ('silver.processed_runs', 'run_id', runs),
    ]
    gold_checks = [('gold.exercise_progression', 'workout_session_id', pages['workout_log']),
                   ('gold.exercise_progression', 'exercise_id', pages['exercise']),
                   ('gold.exercise_progression', 'winning_entry_id', pages['exercise_entries']),
                   ('gold.exercise_progression', 'measurement_run_id', runs),
                   ('gold.workout_duration', 'workout_session_id', pages['workout_log']),
                   ('gold.publication_state', 'source_run_id', runs)]
    for role, group in (('pipeline', checks), ('gold', gold_checks)):
        connection = None
        try:
            connection = connect_database('test', role=role)
            connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            for table, column, values in group:
                # Identifiers are fixed literals above; UUIDs remain bound parameters.
                if not runs:
                    # Even a matching fixture ID is unrelated when no campaign run exists.
                    result = connection.execute(f'SELECT EXISTS (SELECT 1 FROM {table})').fetchone()
                else:
                    result = connection.execute(
                        f'SELECT EXISTS (SELECT 1 FROM {table} WHERE NOT ({column} = ANY(%s::uuid[])))',
                        (values,),
                    ).fetchone()
                if result != (False,):
                    raise PipelineError('Synthetic database contains unaccounted data.')
            if role == 'gold' and runs:
                # Orphaned reporting rows have no verified campaign publication lineage.
                result = connection.execute(
                    'SELECT (EXISTS (SELECT 1 FROM gold.exercise_progression) '
                    'OR EXISTS (SELECT 1 FROM gold.workout_duration)) '
                    'AND NOT EXISTS (SELECT 1 FROM gold.publication_state)'
                ).fetchone()
                if result != (False,):
                    raise PipelineError('Synthetic database contains unaccounted data.')
            if role == 'pipeline':
                # An inventoried attempt may be absent, but a committed run must be complete.
                for run, payloads in inventory.items():
                    state = connection.execute(
                        'SELECT EXISTS (SELECT 1 FROM bronze.ingestion_runs WHERE run_id = %s), '
                        '(SELECT count(*) FROM bronze.source_records WHERE run_id = %s)',
                        (run, run),
                    ).fetchone()
                    if (not isinstance(state, tuple) or len(state) != 2
                            or type(state[0]) is not bool or type(state[1]) is not int):
                        raise PipelineError('Synthetic database contains unaccounted data.')
                    if not state[0] and state[1] != 0:
                        raise PipelineError('Synthetic database contains unaccounted data.')
                    if state[0] and state[1] != len(all_pages):
                        raise PipelineError('Synthetic database contains unaccounted data.')
                    for name in SOURCES:
                        for page in pages[name]:
                            payload = payloads[page]
                            parsed = schema.decode_json(payload)
                            if not isinstance(parsed, dict) or parsed.get('page_id') != page:
                                raise PipelineError('Invalid campaign inventory.')
                            if state[0]:
                                result = connection.execute(
                                    'SELECT EXISTS (SELECT 1 FROM bronze.source_records WHERE run_id = %s AND page_id = %s '
                                    'AND source_name = %s AND payload = %s::jsonb)',
                                    (run, page, name, payload),
                                ).fetchone()
                                if result != (True,):
                                    raise PipelineError('Synthetic database contains unaccounted data.')
        finally:
            if connection is not None:
                try:
                    connection.rollback()
                finally:
                    connection.close()


def append_inventory(path, run_id, pages, targets, extraction):
    """Flush the complete synthetic identity inventory before Bronze can commit."""
    payloads = {record['page_id']: json.dumps(record, sort_keys=True, allow_nan=False)
                for name in SOURCES for record in extraction['sources'][name]['records']}
    record = {'run_id': str(run_id), 'pages': pages, 'targets': targets, 'payloads': payloads}
    before, prior_pages, prior_targets = campaign_inventory(path, extraction, create=False)
    if prior_pages != pages or prior_targets != targets or str(run_id) in before:
        raise PipelineError('Invalid campaign inventory.')
    encoded = (json.dumps(record, sort_keys=True) + '\n').encode('ascii')
    with path.open('r+b') as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() + len(encoded) > INVENTORY_SIZE_LIMIT:
            raise PipelineError('Invalid campaign inventory.')
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    # Re-read every record after synchronization; never persist against a partial inventory.
    after, _, _ = campaign_inventory(path, extraction, create=False)
    if after != {**before, str(run_id): payloads}:
        raise PipelineError('Invalid campaign inventory.')


def _run_locked(args):
    """Run required stages in order and return states, details, guidance and exit code."""
    states = {name: 'SKIPPED' for name in STAGES}
    details = {}
    current = 'SCHEMA'
    run_id = None
    try:
        log = operational_logging.OperationalLog(args.environment)
    except KeyboardInterrupt:
        details['failure_stage'] = 'OPERATIONAL'
        return states, details, 'Interrupted before pipeline processing.', 130
    except Exception:
        details['failure_stage'] = 'OPERATIONAL'
        return states, details, 'Operational logging unavailable; stop and investigate.', 1
    if log.incomplete or log.history_uncertain:
        details['history_warning'] = True
    if log.incomplete:
        details['prior_incomplete'] = True
    try:
        _emit_event(log, 'stage_start', 'STARTED', stage=current)
        synthetic = args.environment == 'synthetic-test'
        configuration = load_fixture('configuration') if synthetic else schema.load_configuration(Path(args.config))
        if schema.check_configuration(configuration):
            raise PipelineError('Configuration failed.')
        metadata = load_fixture('metadata') if synthetic else schema.retrieve_metadata(configuration, retry=True)
        if schema.validate_schema(configuration, metadata):
            raise PipelineError('Schema failed.')
        states[current] = 'SUCCESS'
        _emit_event(log, 'stage_end', 'SUCCESS', stage=current)
        current = 'EXTRACTION'
        _emit_event(log, 'stage_start', 'STARTED', stage=current)
        run_id = uuid4()
        started = datetime.now(timezone.utc)
        extraction = load_fixture('extraction') if synthetic else extractor.extract_workouts(configuration)
        completed = datetime.now(timezone.utc)
        states[current] = 'SUCCESS'
        _emit_event(log, 'stage_end', 'SUCCESS', stage=current)
        current = 'BRONZE'
        _emit_event(log, 'stage_start', 'STARTED', stage=current)
        prepared = bronze.prepare_extraction(configuration, extraction, run_id, started, completed)
        if synthetic:
            path = inventory_path()
            inventory, pages, targets = campaign_inventory(path, extraction)
            guard_test_campaign(inventory, pages)
            append_inventory(path, run_id, pages, targets, extraction)
        result = bronze.persist_run('test' if synthetic else 'dev', prepared)
        if (type(result) is not tuple or len(result) != 2 or type(result[0]) is not bool
                or type(result[1]) is not int or not 1 <= result[1] <= bronze.MAX_ATTEMPTS):
            raise InvalidPersistenceResult('Invalid persistence result.')
        states[current] = 'SUCCESS'
        _emit_event(log, 'stage_end', 'SUCCESS', stage=current)
        current = 'SILVER'
        _emit_event(log, 'stage_start', 'STARTED', stage=current)
        count = silver.transform('test' if synthetic else 'dev', allow_live_processing=not synthetic)
        if type(count) is not int or count < 0:
            raise PipelineError('Silver returned an invalid result.')
        details['silver_count'] = count
        states[current] = 'SUCCESS'
        _emit_event(log, 'stage_end', 'SUCCESS', stage=current)
        current = 'GOLD'
        _emit_event(log, 'stage_start', 'STARTED', stage=current)
        rebuilt = gold.publish('test' if synthetic else 'dev', allow_live_processing=not synthetic)
        if type(rebuilt) is not bool:
            raise PipelineError('Gold returned an invalid result.')
        details['gold_outcome'] = 'REBUILT' if rebuilt else 'UNCHANGED'
        states[current] = 'SUCCESS'
        _emit_event(log, 'stage_end', 'SUCCESS', stage=current)
        _emit_event(log, 'execution_end', 'SUCCESS', exit_code=0)
        return states, details, None, 0
    except LoggingInterrupted:
        details['failure_stage'] = 'OPERATIONAL'
        return states, details, 'Interrupted during operational logging; stop and investigate.', 130
    except KeyboardInterrupt:
        states[current] = 'FAILED'
        guidance = 'Interrupted; stop and investigate any in-progress commit.'
        code, category = 130, 'INTERRUPTED'
    except operational_logging.LoggingFailure:
        details['failure_stage'] = 'OPERATIONAL'
        return states, details, 'Operational logging unavailable; stop and investigate.', 1
    except Exception as error:
        states[current] = 'FAILED'
        guidance = None
        if current == 'BRONZE' and isinstance(error, bronze.UncertainCommitError) and run_id is not None:
            guidance = 'Bronze commit unresolved; stop and investigate. Local run reference: ' + str(run_id)
        elif current == 'BRONZE' and isinstance(error, InvalidPersistenceResult) and run_id is not None:
            guidance = 'Bronze result invalid; a commit may have occurred. Stop and investigate. Local run reference: ' + str(run_id)
        elif ((current == 'SILVER' and isinstance(error, silver.SilverTransformError)
               and str(error) == 'A Silver commit outcome is unresolved; stop and investigate.')
              or (current == 'GOLD' and isinstance(error, gold.GoldPublicationError)
                  and str(error) == 'The publication commit outcome is unresolved; stop and investigate.')):
            guidance = 'Commit outcome unresolved; stop and investigate before retrying.'
        code, category = 1, 'STAGE_FAILURE'
    try:
        _emit_event(log, 'stage_end', 'FAILED', stage=current, failure_category=category)
        for stage in STAGES[STAGES.index(current) + 1:]:
            _emit_event(log, 'stage_end', 'SKIPPED', stage=stage)
        _emit_event(log, 'execution_end', 'INTERRUPTED' if code == 130 else 'FAILED',
                    failure_category=category, exit_code=code)
    except LoggingInterrupted:
        diagnostic = 'Interrupted during operational logging; stop and investigate.'
        guidance = (guidance + ' ' + diagnostic) if guidance else diagnostic
        code = 130
    except operational_logging.LoggingFailure:
        diagnostic = 'Operational logging unavailable; stop and investigate.'
        guidance = (guidance + ' ' + diagnostic) if guidance else diagnostic
    return states, details, guidance, code


def run(args):
    """Protect direct and CLI executions with one lock before logging or processing."""
    states = {name: 'SKIPPED' for name in STAGES}
    result = None
    started = time.monotonic()
    try:
        _validate_arguments(args)
        with execution_lock.ExecutionLock():
            result = _run_locked(args)
    except PipelineError:
        return states, {}, 'Invalid arguments.', 2
    except execution_lock.LockBusy:
        return states, {}, 'Pipeline execution already in progress.', 3
    except KeyboardInterrupt:
        if result is not None:
            result = result[0], result[1], (result[2] + ' ' if result[2] else '') + 'Interrupted during lock release.', 130
        else:
            result = states, {'failure_stage': 'OPERATIONAL'}, 'Interrupted before pipeline processing completed.', 130
    except Exception:
        if result is not None:
            guidance = (result[2] + ' ' if result[2] else '') + 'Pipeline lock release failed; stop and investigate.'
            result = result[0], result[1], guidance, result[3] if result[3] else 1
        else:
            result = states, {'failure_stage': 'OPERATIONAL'}, 'Pipeline lock unavailable; stop and investigate.', 1
    # Notification is best effort and runs only after leaving the lock context.
    try:
        status, details, guidance, code = result
        elapsed = time.monotonic() - started
        if code in (1, 130):
            stage = details.get('failure_stage') or next((name for name in STAGES if status[name] == 'FAILED'), 'OPERATIONAL')
            unknown = code == 130 or (guidance and ('commit' in guidance.lower() or 'result invalid' in guidance.lower()))
            local_notifications.notify('unknown' if unknown else 'failure', stage, elapsed)
        if details.get('prior_incomplete'):
            local_notifications.notify('incomplete', 'OPERATIONAL', elapsed)
    except (Exception, KeyboardInterrupt):
        pass
    return result


def main(argv=None):
    """Parse arguments, print a fixed safe summary and return a process exit code."""
    try:
        args = parse_arguments(argv)
    except PipelineError:
        print('Invalid arguments.')
        return 2
    except KeyboardInterrupt:
        print('Interrupted.')
        return 130
    states, details, guidance, code = run(args)
    print('Environment: ' + args.environment)
    for name in STAGES:
        print(name + ': ' + states[name])
    if 'silver_count' in details:
        print('Silver runs processed: ' + str(details['silver_count']))
    if 'gold_outcome' in details:
        print('Gold: ' + details['gold_outcome'])
    if details.get('history_warning'):
        print('Previous execution history may be incomplete or still active; inspect operational logs.')
    print('Overall: ' + ('SUCCESS' if code == 0 else 'FAILED'))
    if guidance:
        print(guidance)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
