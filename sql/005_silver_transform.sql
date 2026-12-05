-- Process one already selected Bronze run in the caller's transaction.
-- The caller holds a transaction-scoped advisory lock and uses a repeatable
-- read snapshot; an empty run setting performs the required historical audit.
DO $silver_transform$
DECLARE
    selected_run uuid := nullif(current_setting('gym_v2.silver_run_id', true), '')::uuid;
    run_row record;
    v_source_name text;
    source_manifest jsonb;
    source_identity jsonb;
    identities jsonb := '{}'::jsonb;
    actual_count bigint;
    observation record;
    properties jsonb;
    property jsonb;
    item jsonb;
    flag text;
    field text;
    values_numeric numeric[];
    values_valid boolean;
    created_at timestamptz;
    title_value text;
    v_exercise_targets uuid[];
    v_workout_targets uuid[];
    v_exercise_status text;
    v_workout_status text;
    exercise_target uuid;
    workout_target uuid;
    accepted_exercise uuid;
    accepted_workout uuid;
    prior_measurement record;
    next_version bigint;
    is_available boolean;
BEGIN
    -- Audit even processed runs: Bronze permits appending observations later.
    -- A mismatch must stop processing before any Silver rows are changed.
    FOR run_row IN
        SELECT r.* FROM bronze.ingestion_runs AS r
        WHERE r.run_id = selected_run
           OR EXISTS (SELECT 1 FROM silver.processed_runs p WHERE p.run_id = r.run_id)
        ORDER BY r.extraction_completed_at, r.started_at, r.run_id
    LOOP
        source_manifest := run_row.source_manifest;
        IF jsonb_typeof(source_manifest) IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION 'Bronze manifest is missing or malformed';
        END IF;
        IF (SELECT count(*) FROM jsonb_object_keys(source_manifest)) <> 3
           OR NOT (source_manifest ?& ARRAY['exercise_entries', 'workout_log', 'exercise']) THEN
            RAISE EXCEPTION 'Bronze manifest is missing or malformed';
        END IF;
        FOREACH v_source_name IN ARRAY ARRAY['exercise_entries', 'workout_log', 'exercise'] LOOP
            source_identity := source_manifest -> v_source_name;
            IF jsonb_typeof(source_identity) IS DISTINCT FROM 'object' THEN
                RAISE EXCEPTION 'Bronze source manifest is malformed';
            END IF;
            IF (SELECT count(*) FROM jsonb_object_keys(source_identity)) <> 3
               OR NOT (source_identity ?& ARRAY['database_id', 'data_source_id', 'record_count'])
               OR jsonb_typeof(source_identity -> 'database_id') IS DISTINCT FROM 'string'
               OR jsonb_typeof(source_identity -> 'data_source_id') IS DISTINCT FROM 'string'
               OR NOT pg_input_is_valid(source_identity ->> 'database_id', 'uuid')
               OR NOT pg_input_is_valid(source_identity ->> 'data_source_id', 'uuid')
               OR jsonb_typeof(source_identity -> 'record_count') IS DISTINCT FROM 'number'
               OR (source_identity ->> 'record_count') !~ '^[0-9]+$' THEN
                RAISE EXCEPTION 'Bronze source manifest is malformed';
            END IF;
            IF identities ? v_source_name THEN
                IF (identities -> v_source_name ->> 'database_id')::uuid
                       IS DISTINCT FROM (source_identity ->> 'database_id')::uuid
                   OR (identities -> v_source_name ->> 'data_source_id')::uuid
                       IS DISTINCT FROM (source_identity ->> 'data_source_id')::uuid THEN
                    RAISE EXCEPTION 'Bronze source identity changed';
                END IF;
            ELSE
                identities := jsonb_set(identities, ARRAY[v_source_name], source_identity, true);
            END IF;
            SELECT count(*) INTO actual_count FROM bronze.source_records r
            WHERE r.run_id = run_row.run_id AND r.source_name = v_source_name;
            IF actual_count::numeric IS DISTINCT FROM (source_identity ->> 'record_count')::numeric
               OR EXISTS (
                   SELECT 1 FROM bronze.source_records r
                   WHERE r.run_id = run_row.run_id AND r.source_name = v_source_name
                     AND (r.database_id IS DISTINCT FROM (source_identity ->> 'database_id')::uuid
                          OR r.data_source_id IS DISTINCT FROM (source_identity ->> 'data_source_id')::uuid)
               ) THEN
                RAISE EXCEPTION 'Bronze source count or identity is inconsistent';
            END IF;
        END LOOP;
        IF (SELECT count(DISTINCT (source_manifest -> n ->> 'data_source_id')::uuid)
            FROM unnest(ARRAY['exercise_entries', 'workout_log', 'exercise']) AS n) <> 3
           OR EXISTS (SELECT 1 FROM bronze.source_records r
                      WHERE r.run_id = run_row.run_id
                        AND r.source_name NOT IN ('exercise_entries', 'workout_log', 'exercise')) THEN
            RAISE EXCEPTION 'Bronze source identities are inconsistent';
        END IF;
        -- The typed metadata and preserved payload must describe the same
        -- observation, including for runs that were processed previously.
        FOR observation IN SELECT * FROM bronze.source_records WHERE run_id = run_row.run_id LOOP
            IF jsonb_typeof(observation.payload -> 'page_id') IS DISTINCT FROM 'string'
               OR NOT pg_input_is_valid(observation.payload ->> 'page_id', 'uuid')
               OR jsonb_typeof(observation.payload -> 'parent') IS DISTINCT FROM 'object'
               OR observation.payload -> 'parent' ->> 'type' IS DISTINCT FROM 'data_source_id'
               OR jsonb_typeof(observation.payload -> 'parent' -> 'data_source_id') IS DISTINCT FROM 'string'
               OR NOT pg_input_is_valid(observation.payload -> 'parent' ->> 'data_source_id', 'uuid') THEN
                RAISE EXCEPTION 'Bronze record identity is malformed';
            END IF;
            -- Cast only after validating both UUID inputs; equivalent textual
            -- representations identify the same source and page.
            IF (observation.payload ->> 'page_id')::uuid IS DISTINCT FROM observation.page_id
               OR (observation.payload -> 'parent' ->> 'data_source_id')::uuid IS DISTINCT FROM observation.data_source_id THEN
                RAISE EXCEPTION 'Bronze record identity is inconsistent';
            END IF;
            FOREACH field IN ARRAY ARRAY['created_time', 'last_edited_time'] LOOP
                IF jsonb_typeof(observation.payload -> field) IS DISTINCT FROM 'string'
                   OR (observation.payload ->> field) !~ '[Tt ][0-9]{2}'
                   OR (observation.payload ->> field) !~ '([Zz]|[+-][0-9]{2}(:?[0-9]{2}(:?[0-9]{2}([.][0-9]+)?)?)?)$'
                   OR NOT pg_input_is_valid(observation.payload ->> field, 'timestamp with time zone') THEN
                    RAISE EXCEPTION 'Bronze source timestamp is malformed';
                END IF;
                -- Compare instants rather than strings and reject infinity.
                created_at := (observation.payload ->> field)::timestamptz;
                IF NOT isfinite(created_at)
                   OR (field = 'created_time' AND created_at IS DISTINCT FROM observation.source_created_at)
                   OR (field = 'last_edited_time' AND created_at IS DISTINCT FROM observation.source_last_edited_at) THEN
                    RAISE EXCEPTION 'Bronze source timestamp is inconsistent';
                END IF;
            END LOOP;
        END LOOP;
    END LOOP;

    -- Empty means an audit-only call; it must not add a processed marker.
    IF selected_run IS NULL THEN
        RETURN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM bronze.ingestion_runs WHERE run_id = selected_run) THEN
        RAISE EXCEPTION 'Bronze run is unavailable';
    END IF;
    IF EXISTS (SELECT 1 FROM silver.processed_runs WHERE run_id = selected_run) THEN
        RETURN;
    END IF;
    IF EXISTS (
        SELECT 1 FROM bronze.ingestion_runs candidate
        JOIN bronze.ingestion_runs chosen ON chosen.run_id = selected_run
        WHERE (candidate.extraction_completed_at, candidate.started_at, candidate.run_id)
                < (chosen.extraction_completed_at, chosen.started_at, chosen.run_id)
          AND NOT EXISTS (SELECT 1 FROM silver.processed_runs p WHERE p.run_id = candidate.run_id)
    ) OR EXISTS (
        SELECT 1 FROM silver.processed_runs p
        JOIN bronze.ingestion_runs done ON done.run_id = p.run_id
        JOIN bronze.ingestion_runs chosen ON chosen.run_id = selected_run
        WHERE (done.extraction_completed_at, done.started_at, done.run_id)
                > (chosen.extraction_completed_at, chosen.started_at, chosen.run_id)
    ) THEN
        RAISE EXCEPTION 'Bronze run order is incompatible with Silver history';
    END IF;

    -- Missing means absent from this complete snapshot, not deleted in Notion.
    UPDATE silver.exercises SET is_missing = true
    WHERE NOT EXISTS (SELECT 1 FROM bronze.source_records r
                      WHERE r.run_id = selected_run AND r.source_name = 'exercise'
                        AND r.page_id = exercises.page_id);
    UPDATE silver.workout_sessions SET is_missing = true
    WHERE NOT EXISTS (SELECT 1 FROM bronze.source_records r
                      WHERE r.run_id = selected_run AND r.source_name = 'workout_log'
                        AND r.page_id = workout_sessions.page_id);
    UPDATE silver.exercise_entries SET is_missing = true, reporting_eligible = false
    WHERE NOT EXISTS (SELECT 1 FROM bronze.source_records r
                      WHERE r.run_id = selected_run AND r.source_name = 'exercise_entries'
                        AND r.page_id = exercise_entries.page_id);
    INSERT INTO silver.validation_issues (run_id, source_name, page_id, reason)
    SELECT selected_run, 'exercise', page_id, 'missing_record' FROM silver.exercises e
        WHERE e.is_missing AND NOT EXISTS (SELECT 1 FROM bronze.source_records r
            WHERE r.run_id = selected_run AND r.source_name = 'exercise' AND r.page_id = e.page_id)
    UNION ALL SELECT selected_run, 'workout_log', page_id, 'missing_record' FROM silver.workout_sessions s
        WHERE s.is_missing AND NOT EXISTS (SELECT 1 FROM bronze.source_records r
            WHERE r.run_id = selected_run AND r.source_name = 'workout_log' AND r.page_id = s.page_id)
    UNION ALL SELECT selected_run, 'exercise_entries', page_id, 'missing_record' FROM silver.exercise_entries e
        WHERE e.is_missing AND NOT EXISTS (SELECT 1 FROM bronze.source_records r
            WHERE r.run_id = selected_run AND r.source_name = 'exercise_entries' AND r.page_id = e.page_id);

    -- Dimensions must be loaded before entry relations are resolved.
    FOR observation IN SELECT * FROM bronze.source_records
        WHERE run_id = selected_run AND source_name IN ('exercise', 'workout_log')
        ORDER BY source_name, page_id
    LOOP
        properties := observation.payload -> 'properties';
        IF jsonb_typeof(properties) IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION 'Bronze record properties are malformed';
        END IF;
        FOREACH flag IN ARRAY ARRAY['archived', 'is_archived', 'in_trash'] LOOP
            IF observation.payload ? flag AND jsonb_typeof(observation.payload -> flag) <> 'boolean' THEN
                RAISE EXCEPTION 'Bronze record availability is malformed';
            END IF;
        END LOOP;
        IF coalesce((observation.payload ->> 'archived')::boolean, false)
           OR coalesce((observation.payload ->> 'is_archived')::boolean, false)
           OR coalesce((observation.payload ->> 'in_trash')::boolean, false) THEN
            INSERT INTO silver.validation_issues VALUES (selected_run, observation.source_name, observation.page_id, 'unavailable_record');
        END IF;
        field := CASE observation.source_name WHEN 'exercise' THEN 'exercise_name' ELSE 'session_name' END;
        property := properties -> field;
        IF jsonb_typeof(property) IS DISTINCT FROM 'object' OR property ->> 'type' IS DISTINCT FROM 'title'
           OR jsonb_typeof(property -> 'value') IS DISTINCT FROM 'array' THEN
            RAISE EXCEPTION 'Bronze title is malformed';
        END IF;
        IF EXISTS (SELECT 1 FROM jsonb_array_elements(property -> 'value') v
                      WHERE jsonb_typeof(v) IS DISTINCT FROM 'object'
                         OR v ->> 'type' NOT IN ('text', 'mention', 'equation')
                         OR jsonb_typeof(v -> (v ->> 'type')) IS DISTINCT FROM 'object') THEN
            RAISE EXCEPTION 'Bronze title is malformed';
        END IF;
        -- Some valid rich-text items have no display text. Keep their original
        -- payload in Bronze and flag the missing label instead of guessing it.
        IF EXISTS (SELECT 1 FROM jsonb_array_elements(property -> 'value') v
                   WHERE jsonb_typeof(v -> 'plain_text') IS DISTINCT FROM 'string'
                     AND NOT coalesce(v ->> 'type' = 'text' AND jsonb_typeof(v -> 'text' -> 'content') = 'string', false)
                     AND NOT coalesce(v ->> 'type' = 'equation' AND jsonb_typeof(v -> 'equation' -> 'expression') = 'string', false)) THEN
            title_value := NULL;
            INSERT INTO silver.validation_issues VALUES (selected_run, observation.source_name, observation.page_id, 'unrenderable_title');
        ELSE
            SELECT coalesce(string_agg(coalesce(v ->> 'plain_text', v -> 'text' ->> 'content',
                                               v -> 'equation' ->> 'expression'), '' ORDER BY ord), '') INTO title_value
            FROM jsonb_array_elements(property -> 'value') WITH ORDINALITY AS parts(v, ord);
        END IF;
        IF observation.source_name = 'exercise' THEN
            INSERT INTO silver.exercises (page_id, name, archived, is_archived, in_trash, is_missing, last_seen_run_id)
            VALUES (observation.page_id, title_value, (observation.payload ->> 'archived')::boolean,
                    (observation.payload ->> 'is_archived')::boolean, (observation.payload ->> 'in_trash')::boolean,
                    false, selected_run)
            ON CONFLICT (page_id) DO UPDATE SET name = excluded.name, archived = excluded.archived,
                is_archived = excluded.is_archived, in_trash = excluded.in_trash,
                is_missing = false, last_seen_run_id = selected_run;
        ELSE
            property := properties -> 'created_time';
            created_at := NULL;
            IF property IS NULL THEN
                NULL; -- Preserve a genuinely missing mapped timestamp.
            ELSIF jsonb_typeof(property) IS DISTINCT FROM 'object' OR property ->> 'type' IS DISTINCT FROM 'created_time' THEN
                RAISE EXCEPTION 'Bronze reporting timestamp is malformed';
            ELSIF NOT (property ? 'value') OR property -> 'value' = 'null'::jsonb THEN
                NULL;
            ELSIF jsonb_typeof(property -> 'value') = 'string'
               AND (property ->> 'value') ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}(:[0-9]{2}([.][0-9]+)?)?([Zz]|[+-][0-9]{2}(:?[0-9]{2})?)$'
               AND pg_input_is_valid(property ->> 'value', 'timestamp with time zone') THEN
                created_at := (property ->> 'value')::timestamptz;
                IF NOT isfinite(created_at) THEN
                    RAISE EXCEPTION 'Bronze reporting timestamp is malformed';
                END IF;
            ELSE
                RAISE EXCEPTION 'Bronze reporting timestamp is malformed';
            END IF;
            INSERT INTO silver.workout_sessions (page_id, name, created_time, archived, is_archived, in_trash, is_missing, last_seen_run_id)
            VALUES (observation.page_id, title_value, created_at, (observation.payload ->> 'archived')::boolean,
                    (observation.payload ->> 'is_archived')::boolean, (observation.payload ->> 'in_trash')::boolean,
                    false, selected_run)
            ON CONFLICT (page_id) DO UPDATE SET name = excluded.name, created_time = excluded.created_time,
                archived = excluded.archived, is_archived = excluded.is_archived, in_trash = excluded.in_trash,
                is_missing = false, last_seen_run_id = selected_run;
            IF created_at IS NULL THEN
                INSERT INTO silver.validation_issues VALUES (selected_run, 'workout_log', observation.page_id, 'missing_reporting_timestamp');
            END IF;
        END IF;
    END LOOP;

    FOR observation IN SELECT * FROM bronze.source_records
        WHERE run_id = selected_run AND source_name = 'exercise_entries' ORDER BY page_id
    LOOP
        properties := observation.payload -> 'properties';
        IF jsonb_typeof(properties) IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION 'Bronze record properties are malformed';
        END IF;
        FOREACH flag IN ARRAY ARRAY['archived', 'is_archived', 'in_trash'] LOOP
            IF observation.payload ? flag AND jsonb_typeof(observation.payload -> flag) <> 'boolean' THEN
                RAISE EXCEPTION 'Bronze record availability is malformed';
            END IF;
        END LOOP;
        IF coalesce((observation.payload ->> 'archived')::boolean, false)
           OR coalesce((observation.payload ->> 'is_archived')::boolean, false)
           OR coalesce((observation.payload ->> 'in_trash')::boolean, false) THEN
            INSERT INTO silver.validation_issues VALUES (selected_run, 'exercise_entries', observation.page_id, 'unavailable_record');
        END IF;
        property := properties -> 'created_time';
        created_at := NULL;
        IF property IS NULL THEN
            NULL; -- Preserve a genuinely missing mapped timestamp.
        ELSIF jsonb_typeof(property) IS DISTINCT FROM 'object' OR property ->> 'type' IS DISTINCT FROM 'created_time' THEN
            RAISE EXCEPTION 'Bronze reporting timestamp is malformed';
        ELSIF NOT (property ? 'value') OR property -> 'value' = 'null'::jsonb THEN
            NULL;
        ELSIF jsonb_typeof(property -> 'value') = 'string'
           AND (property ->> 'value') ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}(:[0-9]{2}([.][0-9]+)?)?([Zz]|[+-][0-9]{2}(:?[0-9]{2})?)$'
           AND pg_input_is_valid(property ->> 'value', 'timestamp with time zone') THEN
            created_at := (property ->> 'value')::timestamptz;
            IF NOT isfinite(created_at) THEN
                RAISE EXCEPTION 'Bronze reporting timestamp is malformed';
            END IF;
        ELSE
            RAISE EXCEPTION 'Bronze reporting timestamp is malformed';
        END IF;
        property := properties -> 'completed';
        IF jsonb_typeof(property) IS DISTINCT FROM 'object' OR property ->> 'type' IS DISTINCT FROM 'checkbox'
           OR jsonb_typeof(property -> 'value') IS DISTINCT FROM 'boolean' THEN
            RAISE EXCEPTION 'Bronze checkbox is malformed';
        END IF;
        INSERT INTO silver.exercise_entries (page_id, created_time, completed, archived, is_archived, in_trash,
                                             is_missing, last_seen_run_id, exercise_status, workout_status,
                                             accepted_exercise_id, accepted_workout_session_id, reporting_eligible)
        VALUES (observation.page_id, created_at, (property ->> 'value')::boolean,
                (observation.payload ->> 'archived')::boolean, (observation.payload ->> 'is_archived')::boolean,
                (observation.payload ->> 'in_trash')::boolean, false, selected_run,
                'malformed', 'malformed', NULL, NULL, false)
        ON CONFLICT (page_id) DO UPDATE SET created_time = excluded.created_time, completed = excluded.completed,
            archived = excluded.archived, is_archived = excluded.is_archived, in_trash = excluded.in_trash,
            is_missing = false, last_seen_run_id = selected_run;
        IF created_at IS NULL THEN
            INSERT INTO silver.validation_issues VALUES (selected_run, 'exercise_entries', observation.page_id, 'missing_reporting_timestamp');
        END IF;

        values_valid := true;
        values_numeric := ARRAY[]::numeric[];
        FOREACH field IN ARRAY ARRAY['set_1_weight','set_1_reps','set_2_weight','set_2_reps',
                                      'set_3_weight','set_3_reps','treadmill_km'] LOOP
            property := properties -> field;
            IF jsonb_typeof(property) IS DISTINCT FROM 'object' OR property ->> 'type' IS DISTINCT FROM 'number'
               OR NOT (property ? 'value') OR jsonb_typeof(property -> 'value') NOT IN ('number', 'null') THEN
                values_valid := false;
                values_numeric := array_append(values_numeric, NULL::numeric);
            ELSIF property -> 'value' = 'null'::jsonb THEN
                values_numeric := array_append(values_numeric, NULL::numeric);
            ELSE
                values_numeric := array_append(values_numeric, (property ->> 'value')::numeric);
                IF values_numeric[cardinality(values_numeric)] < 0
                   OR (field LIKE '%_reps' AND (values_numeric[cardinality(values_numeric)] <= 0
                       OR trunc(values_numeric[cardinality(values_numeric)]) <> values_numeric[cardinality(values_numeric)])) THEN
                    values_valid := false;
                END IF;
            END IF;
        END LOOP;
        IF NOT values_valid THEN
            INSERT INTO silver.validation_issues VALUES (selected_run, 'exercise_entries', observation.page_id, 'invalid_measurement');
        END IF;

        v_exercise_targets := ARRAY[]::uuid[];
        v_workout_targets := ARRAY[]::uuid[];
        v_exercise_status := 'valid';
        v_workout_status := 'valid';
        FOREACH field IN ARRAY ARRAY['exercise', 'workout_log'] LOOP
            property := properties -> field;
            IF jsonb_typeof(property) IS DISTINCT FROM 'object' OR property ->> 'type' IS DISTINCT FROM 'relation'
               OR jsonb_typeof(property -> 'value') IS DISTINCT FROM 'array' THEN
                IF field = 'exercise' THEN v_exercise_status := 'malformed'; ELSE v_workout_status := 'malformed'; END IF;
                CONTINUE;
            END IF;
            FOR item IN SELECT * FROM jsonb_array_elements(property -> 'value') LOOP
                IF jsonb_typeof(item) IS DISTINCT FROM 'object'
                   OR jsonb_typeof(item -> 'id') IS DISTINCT FROM 'string'
                   OR NOT pg_input_is_valid(item ->> 'id', 'uuid') THEN
                    IF field = 'exercise' THEN v_exercise_status := 'malformed'; ELSE v_workout_status := 'malformed'; END IF;
                ELSIF field = 'exercise' THEN
                    v_exercise_targets := array_append(v_exercise_targets, (item ->> 'id')::uuid);
                ELSE
                    v_workout_targets := array_append(v_workout_targets, (item ->> 'id')::uuid);
                END IF;
            END LOOP;
        END LOOP;
        IF v_exercise_status = 'valid' THEN
            IF cardinality(v_exercise_targets) = 0 THEN v_exercise_status := 'missing';
            ELSIF cardinality(v_exercise_targets) <> 1 THEN v_exercise_status := 'multiple';
            ELSE
                exercise_target := v_exercise_targets[1];
                SELECT NOT is_missing AND NOT coalesce(archived, false) AND NOT coalesce(is_archived, false)
                       AND NOT coalesce(in_trash, false) INTO is_available
                FROM silver.exercises WHERE page_id = exercise_target;
                IF NOT FOUND THEN v_exercise_status := 'unresolved';
                ELSIF NOT is_available THEN v_exercise_status := 'unavailable'; END IF;
            END IF;
        END IF;
        IF v_workout_status = 'valid' THEN
            IF cardinality(v_workout_targets) = 0 THEN v_workout_status := 'missing';
            ELSIF cardinality(v_workout_targets) <> 1 THEN v_workout_status := 'multiple';
            ELSE
                workout_target := v_workout_targets[1];
                SELECT NOT is_missing AND NOT coalesce(archived, false) AND NOT coalesce(is_archived, false)
                       AND NOT coalesce(in_trash, false) INTO is_available
                FROM silver.workout_sessions WHERE page_id = workout_target;
                IF NOT FOUND THEN v_workout_status := 'unresolved';
                ELSIF NOT is_available THEN v_workout_status := 'unavailable'; END IF;
            END IF;
        END IF;
        INSERT INTO silver.relationship_history (entry_id, run_id, exercise_targets, workout_targets, exercise_status, workout_status)
        VALUES (observation.page_id, selected_run, v_exercise_targets, v_workout_targets, v_exercise_status, v_workout_status);
        IF v_exercise_status <> 'valid' THEN
            INSERT INTO silver.validation_issues VALUES (selected_run, 'exercise_entries', observation.page_id, 'exercise_relation_' || v_exercise_status);
        END IF;
        IF v_workout_status <> 'valid' THEN
            INSERT INTO silver.validation_issues VALUES (selected_run, 'exercise_entries', observation.page_id, 'workout_relation_' || v_workout_status);
        END IF;

        SELECT * INTO prior_measurement FROM silver.measurement_versions
        WHERE entry_id = observation.page_id ORDER BY version_number DESC LIMIT 1;
        -- Only measurements observed with two resolved, available relations
        -- become accepted history; otherwise preserve the previous version.
        IF values_valid AND v_exercise_status = 'valid' AND v_workout_status = 'valid' AND (NOT FOUND OR
            (prior_measurement.set_1_weight, prior_measurement.set_1_reps, prior_measurement.set_2_weight,
             prior_measurement.set_2_reps, prior_measurement.set_3_weight, prior_measurement.set_3_reps,
             prior_measurement.treadmill_km) IS DISTINCT FROM
            (values_numeric[1], values_numeric[2], values_numeric[3], values_numeric[4], values_numeric[5], values_numeric[6], values_numeric[7])) THEN
            SELECT coalesce(max(version_number), 0) + 1 INTO next_version FROM silver.measurement_versions
            WHERE entry_id = observation.page_id;
            INSERT INTO silver.measurement_versions
                (entry_id, version_number, run_id, set_1_weight, set_1_reps, set_2_weight, set_2_reps,
                 set_3_weight, set_3_reps, treadmill_km)
            VALUES (observation.page_id, next_version, selected_run, values_numeric[1], values_numeric[2],
                    values_numeric[3], values_numeric[4], values_numeric[5], values_numeric[6], values_numeric[7]);
        END IF;
        SELECT accepted_exercise_id, accepted_workout_session_id INTO accepted_exercise, accepted_workout
        FROM silver.exercise_entries WHERE page_id = observation.page_id;
        IF values_valid AND v_exercise_status = 'valid' AND v_workout_status = 'valid' THEN
            accepted_exercise := exercise_target;
            accepted_workout := workout_target;
        END IF;
        UPDATE silver.exercise_entries SET exercise_status = v_exercise_status, workout_status = v_workout_status,
            accepted_exercise_id = accepted_exercise, accepted_workout_session_id = accepted_workout,
            reporting_eligible = v_exercise_status = 'valid' AND v_workout_status = 'valid'
                AND exercise_target IS NOT DISTINCT FROM accepted_exercise
                AND workout_target IS NOT DISTINCT FROM accepted_workout
                AND accepted_exercise IS NOT NULL AND accepted_workout IS NOT NULL
                AND NOT coalesce(archived, false) AND NOT coalesce(is_archived, false) AND NOT coalesce(in_trash, false)
                AND EXISTS (SELECT 1 FROM silver.measurement_versions m WHERE m.entry_id = observation.page_id)
        WHERE page_id = observation.page_id;
    END LOOP;
    INSERT INTO silver.processed_runs (run_id) VALUES (selected_run);
END;
$silver_transform$;
