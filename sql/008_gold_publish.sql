-- Run only inside the locked repeatable-read transaction, after the Silver audit.
-- Any exception rolls back the reporting tables and their shared metadata.
DO $gold_publish$
DECLARE
    latest_run record;
    previous record;
    previous_source record;
    processed_count bigint;
    prior_count bigint;
    progression_count bigint;
    duration_count bigint;
    unchanged boolean := false;
    progression_mismatch boolean;
    duration_mismatch boolean;
BEGIN
    SELECT count(*) INTO processed_count FROM silver.processed_runs;
    IF processed_count = 0 OR EXISTS (
        SELECT 1 FROM bronze.ingestion_runs b
        LEFT JOIN silver.processed_runs p ON p.run_id = b.run_id
        WHERE p.run_id IS NULL
    ) OR EXISTS (
        SELECT 1 FROM silver.processed_runs p
        LEFT JOIN bronze.ingestion_runs b ON b.run_id = p.run_id
        WHERE b.run_id IS NULL
    ) THEN
        RAISE EXCEPTION 'Upstream processing is incomplete';
    END IF;
    SELECT b.run_id, b.started_at, b.extraction_completed_at, p.processed_at
    INTO latest_run
    FROM bronze.ingestion_runs b JOIN silver.processed_runs p ON p.run_id = b.run_id
    ORDER BY b.extraction_completed_at DESC, b.started_at DESC, b.run_id DESC LIMIT 1;

    -- Even an empty session produces a duration row, so its copied identity
    -- must point to a processed workout observation.
    IF EXISTS (
        SELECT 1 FROM silver.workout_sessions s
        WHERE NOT s.is_missing AND NOT coalesce(s.archived, false)
          AND NOT coalesce(s.is_archived, false) AND NOT coalesce(s.in_trash, false)
          AND NOT EXISTS (
              SELECT 1 FROM bronze.source_records r JOIN silver.processed_runs p ON p.run_id = r.run_id
              WHERE r.run_id = s.last_seen_run_id AND r.page_id = s.page_id
                AND r.source_name = 'workout_log'
          )
    ) THEN
        RAISE EXCEPTION 'Session lineage is inconsistent';
    END IF;
    -- A reporting-eligible row is a Silver contract, not permission to silently
    -- discard a broken relation or missing current measurement in an inner join.
    IF EXISTS (
        SELECT 1 FROM silver.exercise_entries e
        LEFT JOIN silver.exercises x ON x.page_id = e.accepted_exercise_id
        LEFT JOIN silver.workout_sessions s ON s.page_id = e.accepted_workout_session_id
        LEFT JOIN LATERAL (
            SELECT m.run_id FROM silver.measurement_versions m
            WHERE m.entry_id = e.page_id ORDER BY m.version_number DESC LIMIT 1
        ) m ON true
        LEFT JOIN silver.processed_runs mp ON mp.run_id = m.run_id
        LEFT JOIN bronze.source_records mr ON mr.run_id = m.run_id AND mr.page_id = e.page_id
        WHERE e.reporting_eligible AND (
            e.is_missing OR coalesce(e.archived, false) OR coalesce(e.is_archived, false)
            OR coalesce(e.in_trash, false) OR e.exercise_status <> 'valid' OR e.workout_status <> 'valid'
            OR x.page_id IS NULL OR x.is_missing OR coalesce(x.archived, false)
            OR coalesce(x.is_archived, false) OR coalesce(x.in_trash, false)
            OR s.page_id IS NULL OR s.is_missing OR coalesce(s.archived, false)
            OR coalesce(s.is_archived, false) OR coalesce(s.in_trash, false)
            OR m.run_id IS NULL OR mp.run_id IS NULL OR mr.run_id IS NULL
            OR mr.source_name IS DISTINCT FROM 'exercise_entries'
            OR NOT EXISTS (
                SELECT 1 FROM bronze.source_records r JOIN silver.processed_runs p ON p.run_id = r.run_id
                WHERE r.run_id = e.last_seen_run_id AND r.page_id = e.page_id
                  AND r.source_name = 'exercise_entries'
            ) OR NOT EXISTS (
                SELECT 1 FROM bronze.source_records r JOIN silver.processed_runs p ON p.run_id = r.run_id
                WHERE r.run_id = x.last_seen_run_id AND r.page_id = x.page_id
                  AND r.source_name = 'exercise'
            ) OR NOT EXISTS (
                SELECT 1 FROM bronze.source_records r JOIN silver.processed_runs p ON p.run_id = r.run_id
                WHERE r.run_id = s.last_seen_run_id AND r.page_id = s.page_id
                  AND r.source_name = 'workout_log'
            )
        )
    ) THEN
        RAISE EXCEPTION 'Eligible Silver lineage is inconsistent';
    END IF;

    SELECT count(*) INTO progression_count FROM gold.exercise_progression;
    SELECT count(*) INTO duration_count FROM gold.workout_duration;
    SELECT * INTO previous FROM gold.publication_state WHERE singleton;
    IF NOT FOUND THEN
        IF progression_count <> 0 OR duration_count <> 0 OR EXISTS (SELECT 1 FROM gold.publication_state) THEN
            RAISE EXCEPTION 'Publication state is inconsistent';
        END IF;
    ELSE
        -- Verify even a stale publication before replacing it, so corrupted
        -- metadata or missing rows cannot be silently repaired as a rebuild.
        SELECT b.run_id, b.started_at, b.extraction_completed_at, p.processed_at
        INTO previous_source FROM bronze.ingestion_runs b
        JOIN silver.processed_runs p ON p.run_id = b.run_id
        WHERE b.run_id = previous.source_run_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Publication source is unavailable';
        END IF;
        SELECT count(*) INTO prior_count FROM bronze.ingestion_runs b
        JOIN silver.processed_runs p ON p.run_id = b.run_id
        WHERE (b.extraction_completed_at, b.started_at, b.run_id)
           <= (previous_source.extraction_completed_at, previous_source.started_at, previous_source.run_id);
        IF previous.source_started_at IS DISTINCT FROM previous_source.started_at
           OR previous.source_completed_at IS DISTINCT FROM previous_source.extraction_completed_at
           OR previous.silver_processed_at IS DISTINCT FROM previous_source.processed_at
           OR previous.processed_run_count IS DISTINCT FROM prior_count
           OR previous.progression_row_count IS DISTINCT FROM progression_count
           OR previous.duration_row_count IS DISTINCT FROM duration_count THEN
            RAISE EXCEPTION 'Publication metadata is inconsistent';
        END IF;
        -- Old Silver identities can have changed since publication. Historical
        -- checks therefore verify the recorded measurement, not today's rows.
        IF EXISTS (
            SELECT 1 FROM gold.exercise_progression g
            LEFT JOIN silver.measurement_versions m
              ON m.entry_id = g.winning_entry_id AND m.version_number = g.measurement_version
             AND m.run_id = g.measurement_run_id
            LEFT JOIN bronze.ingestion_runs b ON b.run_id = m.run_id
            LEFT JOIN silver.processed_runs p ON p.run_id = m.run_id
            LEFT JOIN bronze.source_records r ON r.run_id = m.run_id AND r.page_id = m.entry_id
            WHERE m.run_id IS NULL OR b.run_id IS NULL OR p.run_id IS NULL
               OR r.source_name IS DISTINCT FROM 'exercise_entries'
               OR (b.extraction_completed_at, b.started_at, b.run_id)
                  > (previous_source.extraction_completed_at, previous_source.started_at, previous_source.run_id)
               OR (g.weight_kg, g.reps) IS DISTINCT FROM (
                   CASE g.winning_set_number WHEN 1 THEN m.set_1_weight WHEN 2 THEN m.set_2_weight END,
                   CASE g.winning_set_number WHEN 1 THEN m.set_1_reps WHEN 2 THEN m.set_2_reps END
               )
               OR EXISTS (
                   SELECT 1 FROM silver.measurement_versions newer
                   JOIN bronze.ingestion_runs nb ON nb.run_id = newer.run_id
                   JOIN silver.processed_runs np ON np.run_id = newer.run_id
                   WHERE newer.entry_id = m.entry_id AND newer.version_number > m.version_number
                     AND (nb.extraction_completed_at, nb.started_at, nb.run_id)
                         <= (previous_source.extraction_completed_at, previous_source.started_at, previous_source.run_id)
               )
        ) THEN
            RAISE EXCEPTION 'Published measurement lineage is inconsistent';
        END IF;
        unchanged := previous.source_run_id = latest_run.run_id;
    END IF;

    IF NOT unchanged THEN
        DELETE FROM gold.exercise_progression;
        DELETE FROM gold.workout_duration;
    END IF;

    -- Define each result once: unchanged publications compare against it;
    -- rebuilds insert it. EXCEPT ALL compares NULLs safely and detects duplicates.
    WITH current_measurements AS (
        SELECT e.page_id, e.accepted_exercise_id, e.accepted_workout_session_id,
               m.version_number, m.run_id, m.set_1_weight, m.set_1_reps,
               m.set_2_weight, m.set_2_reps
        FROM silver.exercise_entries e
        CROSS JOIN LATERAL (
            SELECT * FROM silver.measurement_versions v WHERE v.entry_id = e.page_id
            ORDER BY v.version_number DESC LIMIT 1
        ) m
        WHERE e.reporting_eligible
    ), candidates AS (
        SELECT m.*, v.set_number, v.weight, v.repetitions
        FROM current_measurements m
        CROSS JOIN LATERAL (VALUES
            (1::smallint, m.set_1_weight, m.set_1_reps),
            (2::smallint, m.set_2_weight, m.set_2_reps)
        ) v(set_number, weight, repetitions)
        WHERE v.weight IS NOT NULL AND v.repetitions IS NOT NULL
    ), winners AS (
        SELECT DISTINCT ON (accepted_workout_session_id, accepted_exercise_id) *
        FROM candidates
        ORDER BY accepted_workout_session_id, accepted_exercise_id,
                 weight DESC, repetitions DESC, page_id, set_number
    ), expected_progression AS MATERIALIZED (
        -- Rank paired set values, never independent maxima; Set 3 is excluded.
        SELECT s.page_id, x.page_id, s.name, x.name, s.created_time,
               (s.created_time AT TIME ZONE 'Asia/Manila')::date,
               date_trunc('week', s.created_time AT TIME ZONE 'Asia/Manila')::date,
               w.weight, w.repetitions, w.page_id, w.set_number, w.version_number, w.run_id
        FROM winners w JOIN silver.workout_sessions s ON s.page_id = w.accepted_workout_session_id
        JOIN silver.exercises x ON x.page_id = w.accepted_exercise_id
    ), sessions AS (
        -- Count entries, including eligible entries with incomplete measurements.
        SELECT s.page_id, s.name, s.created_time,
               count(e.page_id) AS eligible_count, count(e.created_time) AS timestamped_count,
               min(e.created_time) AS earliest, max(e.created_time) AS latest
        FROM silver.workout_sessions s LEFT JOIN silver.exercise_entries e
             ON e.accepted_workout_session_id = s.page_id AND e.reporting_eligible
        WHERE NOT s.is_missing AND NOT coalesce(s.archived, false)
          AND NOT coalesce(s.is_archived, false) AND NOT coalesce(s.in_trash, false)
        GROUP BY s.page_id, s.name, s.created_time
    ), classified AS (
        SELECT *, extract(epoch FROM (latest - earliest)) AS elapsed,
               CASE WHEN timestamped_count < 2 THEN 'INSUFFICIENT_DATA'
                    WHEN extract(epoch FROM (latest - earliest)) < 300 THEN 'SUSPECT_TIMESTAMP'
                    WHEN extract(epoch FROM (latest - earliest)) > 36000 THEN 'INVALID'
                    ELSE 'VALID' END AS status
        FROM sessions
    ), expected_duration AS MATERIALIZED (
        SELECT page_id, name, created_time, (created_time AT TIME ZONE 'Asia/Manila')::date,
               date_trunc('week', created_time AT TIME ZONE 'Asia/Manila')::date,
               eligible_count, timestamped_count, earliest, latest,
               CASE WHEN status = 'VALID' THEN elapsed ELSE NULL END, status
        FROM classified
    ), write_progression AS (
        INSERT INTO gold.exercise_progression (
            workout_session_id, exercise_id, session_name, exercise_name,
            session_created_at, reporting_date, week_start, weight_kg, reps,
            winning_entry_id, winning_set_number, measurement_version, measurement_run_id
        ) SELECT * FROM expected_progression WHERE NOT unchanged
        RETURNING 1
    ), write_duration AS (
        INSERT INTO gold.workout_duration (
            workout_session_id, session_name, session_created_at, reporting_date, week_start,
            eligible_entry_count, timestamped_entry_count, earliest_entry_at,
            latest_entry_at, duration_seconds, duration_status
        ) SELECT * FROM expected_duration WHERE NOT unchanged
        RETURNING 1
    )
    SELECT unchanged AND EXISTS (
               (SELECT * FROM expected_progression EXCEPT ALL SELECT * FROM gold.exercise_progression)
               UNION ALL
               (SELECT * FROM gold.exercise_progression EXCEPT ALL SELECT * FROM expected_progression)
           ),
           unchanged AND EXISTS (
               (SELECT * FROM expected_duration EXCEPT ALL SELECT * FROM gold.workout_duration)
               UNION ALL
               (SELECT * FROM gold.workout_duration EXCEPT ALL SELECT * FROM expected_duration)
           )
    INTO progression_mismatch, duration_mismatch;

    IF unchanged THEN
        IF progression_mismatch OR duration_mismatch THEN
            RAISE EXCEPTION 'Published analytical contents are inconsistent';
        END IF;
        PERFORM set_config('gym_v2.gold_rebuilt', 'false', true);
        RETURN;
    END IF;

    SELECT count(*) INTO progression_count FROM gold.exercise_progression;
    SELECT count(*) INTO duration_count FROM gold.workout_duration;
    INSERT INTO gold.publication_state (
        singleton, source_run_id, source_started_at, source_completed_at,
        silver_processed_at, processed_run_count, progression_row_count,
        duration_row_count, published_at
    ) VALUES (
        true, latest_run.run_id, latest_run.started_at, latest_run.extraction_completed_at,
        latest_run.processed_at, processed_count, progression_count, duration_count, CURRENT_TIMESTAMP
    ) ON CONFLICT (singleton) DO UPDATE SET
        source_run_id = excluded.source_run_id, source_started_at = excluded.source_started_at,
        source_completed_at = excluded.source_completed_at, silver_processed_at = excluded.silver_processed_at,
        processed_run_count = excluded.processed_run_count, progression_row_count = excluded.progression_row_count,
        duration_row_count = excluded.duration_row_count, published_at = excluded.published_at;
    IF NOT EXISTS (
        SELECT 1 FROM gold.publication_state p
        WHERE p.singleton AND p.source_run_id = latest_run.run_id
          AND p.processed_run_count = processed_count
          AND p.progression_row_count = (SELECT count(*) FROM gold.exercise_progression)
          AND p.duration_row_count = (SELECT count(*) FROM gold.workout_duration)
    ) THEN
        RAISE EXCEPTION 'Published output is inconsistent';
    END IF;
    PERFORM set_config('gym_v2.gold_rebuilt', 'true', true);
END;
$gold_publish$;
