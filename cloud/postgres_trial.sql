CREATE SCHEMA IF NOT EXISTS studio_trial;
REVOKE ALL ON SCHEMA studio_trial FROM PUBLIC;

CREATE TABLE IF NOT EXISTS studio_trial.task (
    id text PRIMARY KEY,
    kind text NOT NULL,
    payload jsonb NOT NULL,
    priority integer NOT NULL DEFAULT 10,
    state text NOT NULL DEFAULT 'queued',
    due bigint NOT NULL,
    updated bigint NOT NULL,
    worker text,
    lease text,
    expires bigint,
    attempts integer NOT NULL DEFAULT 0,
    progress integer NOT NULL DEFAULT 0,
    result jsonb
);
CREATE INDEX IF NOT EXISTS task_ready
    ON studio_trial.task (kind, priority, due, id) WHERE state = 'queued';
CREATE INDEX IF NOT EXISTS task_expiring
    ON studio_trial.task (kind, expires) WHERE state = 'running';

CREATE TABLE IF NOT EXISTS studio_trial.dependency (
    task_id text REFERENCES studio_trial.task(id),
    prerequisite text REFERENCES studio_trial.task(id),
    PRIMARY KEY (task_id, prerequisite)
);
CREATE TABLE IF NOT EXISTS studio_trial.project_task (
    project text REFERENCES studio_trial.task(id),
    task_id text REFERENCES studio_trial.task(id),
    PRIMARY KEY (project, task_id)
);
CREATE INDEX IF NOT EXISTS task_projects ON studio_trial.project_task (task_id, project);
CREATE TABLE IF NOT EXISTS studio_trial.project_task_label (
    project text,
    task_id text,
    label text NOT NULL,
    PRIMARY KEY (project, task_id),
    FOREIGN KEY (project, task_id) REFERENCES studio_trial.project_task(project, task_id)
);
CREATE TABLE IF NOT EXISTS studio_trial.control (name text PRIMARY KEY, value text NOT NULL);
CREATE TABLE IF NOT EXISTS studio_trial.request_usage (
    id text PRIMARY KEY,
    task_id text,
    credential text NOT NULL,
    quota_group text NOT NULL,
    model text NOT NULL,
    quota_day text NOT NULL,
    at bigint NOT NULL,
    settled bigint,
    status text NOT NULL,
    input_tokens integer,
    output_tokens integer,
    elapsed_ms integer
);
CREATE INDEX IF NOT EXISTS usage_open ON studio_trial.request_usage(task_id) WHERE settled IS NULL;
CREATE INDEX IF NOT EXISTS usage_limits
    ON studio_trial.request_usage(model, quota_group, quota_day, at);
CREATE INDEX IF NOT EXISTS usage_recent
    ON studio_trial.request_usage(model, quota_group, at);
CREATE TABLE IF NOT EXISTS studio_trial.quota_hold (
    scope text NOT NULL,
    model text NOT NULL,
    until bigint NOT NULL,
    PRIMARY KEY (scope, model)
);

CREATE OR REPLACE FUNCTION studio_trial.reserve_request(
    job_id text, claim_token text, key_id text, scope_name text, model_name text,
    day_bucket text, minute_limit integer, day_limit integer
) RETURNS text LANGUAGE plpgsql SET search_path = pg_catalog, studio_trial AS $$
DECLARE
    checked_at bigint;
    reservation text;
BEGIN
    IF minute_limit < 1 OR day_limit < 1 THEN
        RAISE EXCEPTION 'Invalid request limits';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('studio_trial:' || model_name, 0));
    checked_at := floor(extract(epoch FROM clock_timestamp()))::bigint;
    PERFORM 1 FROM studio_trial.task t
    WHERE t.id=job_id AND t.lease=claim_token AND t.state='running' AND t.expires>checked_at
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    INSERT INTO studio_trial.request_usage(id, task_id, credential, quota_group, model, quota_day, at, status)
    SELECT gen_random_uuid()::text, job_id, key_id, scope_name, model_name, day_bucket, checked_at, 'reserved'
    WHERE NOT EXISTS (
        SELECT 1 FROM studio_trial.quota_hold h
        WHERE h.model=model_name AND h.scope IN (scope_name,'*') AND h.until>checked_at
    ) AND (SELECT count(*) FROM studio_trial.request_usage u
           WHERE u.model=model_name AND u.quota_group=scope_name AND u.quota_day=day_bucket)<day_limit
      AND (SELECT count(*) FROM studio_trial.request_usage u
           WHERE u.model=model_name AND u.quota_group=scope_name AND u.at>checked_at-60)<minute_limit
    RETURNING id INTO reservation;
    RETURN reservation;
END;
$$;

CREATE OR REPLACE FUNCTION studio_trial.settle_request(
    job_id text, claim_token text, reservation_id text, request_status text,
    prompt_tokens integer, completion_tokens integer, retry_seconds integer DEFAULT 120,
    try_alternate boolean DEFAULT false
) RETURNS boolean LANGUAGE plpgsql SET search_path = pg_catalog, studio_trial AS $$
DECLARE
    route studio_trial.request_usage%ROWTYPE;
    checked_at bigint;
BEGIN
    SELECT * INTO route FROM studio_trial.request_usage u WHERE u.id=reservation_id AND u.task_id=job_id;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('studio_trial:' || route.model, 0));
    checked_at := floor(extract(epoch FROM clock_timestamp()))::bigint;
    PERFORM 1 FROM studio_trial.task t
    WHERE t.id=job_id AND t.lease=claim_token AND t.state='running' AND t.expires>checked_at
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    UPDATE studio_trial.request_usage u
    SET status=request_status,input_tokens=prompt_tokens,output_tokens=completion_tokens,settled=checked_at
    WHERE u.id=reservation_id AND u.settled IS NULL;
    IF FOUND AND (request_status='429' OR (request_status IN ('502','503','504') AND NOT try_alternate)) THEN
        INSERT INTO studio_trial.quota_hold(scope,model,until)
        VALUES (CASE WHEN request_status='429' THEN route.quota_group ELSE '*' END,
                route.model,checked_at+least(86400,greatest(60,retry_seconds)))
        ON CONFLICT (scope,model) DO UPDATE SET until=greatest(studio_trial.quota_hold.until,excluded.until);
    END IF;
    RETURN true;
END;
$$;

CREATE OR REPLACE FUNCTION studio_trial.claim(
    worker_name text, kinds text[], colab_profile integer DEFAULT 0, batch_size integer DEFAULT 1
) RETURNS SETOF studio_trial.task
LANGUAGE sql SET search_path = pg_catalog, studio_trial AS $$
    WITH stamp AS (SELECT floor(extract(epoch FROM statement_timestamp()))::bigint AS now),
    ready AS (
        SELECT t.id
        FROM studio_trial.task t CROSS JOIN stamp s
        WHERE t.kind = ANY(kinds) AND t.attempts < 3
          AND ((t.state = 'queued' AND t.due <= s.now)
            OR (t.state = 'running' AND t.expires <= s.now))
          AND (t.kind NOT LIKE 'colab_%' OR (t.payload->>'colab_slot') = colab_profile::text)
          AND NOT EXISTS (SELECT 1 FROM studio_trial.request_usage u
                          WHERE u.task_id = t.id AND u.settled IS NULL)
          AND NOT EXISTS (SELECT 1 FROM studio_trial.control c
                          WHERE c.name IN ('paused', 'stage:' || t.kind) AND c.value = '1')
          AND (NOT EXISTS (SELECT 1 FROM studio_trial.project_task p WHERE p.task_id = t.id)
            OR EXISTS (
                SELECT 1 FROM studio_trial.project_task p WHERE p.task_id = t.id
                  AND NOT EXISTS (SELECT 1 FROM studio_trial.control c
                                  WHERE c.name = 'project:' || p.project
                                    AND c.value IN ('paused', 'archived'))))
          AND NOT EXISTS (
              SELECT 1 FROM studio_trial.dependency d JOIN studio_trial.task needed ON needed.id = d.prerequisite
              WHERE d.task_id = t.id AND needed.state <> 'done'
                AND NOT (t.kind IN ('write_unit', 'render_written')
                         AND needed.kind = 'read_page' AND needed.state = 'omitted'))
        ORDER BY t.priority, t.due, t.id
        LIMIT greatest(0, least(batch_size, 8))
        FOR UPDATE OF t SKIP LOCKED
    )
    UPDATE studio_trial.task t
    SET state = 'running', worker = worker_name, lease = gen_random_uuid()::text,
        expires = s.now + 150, attempts = t.attempts + 1, updated = s.now
    FROM ready r CROSS JOIN stamp s WHERE t.id = r.id
    RETURNING t.*;
$$;

CREATE OR REPLACE FUNCTION studio_trial.finish(
    task_id text, claim_token text, outcome text, receipt jsonb, retry_after integer DEFAULT 0
) RETURNS boolean LANGUAGE sql SET search_path = pg_catalog, studio_trial AS $$
    WITH stamp AS (SELECT floor(extract(epoch FROM statement_timestamp()))::bigint AS now),
    changed AS (
        UPDATE studio_trial.task t
        SET state = outcome, result = receipt, updated = s.now,
            due = s.now + greatest(0, retry_after), expires = NULL,
            attempts = CASE WHEN outcome = 'queued' THEN greatest(0, t.attempts - 1) ELSE t.attempts END,
            progress = CASE WHEN outcome = 'done' THEN 100 ELSE t.progress END
        FROM stamp s
        WHERE t.id = task_id AND t.lease = claim_token AND t.state = 'running' AND t.expires > s.now
          AND outcome IN ('done', 'queued', 'omitted', 'review')
          AND NOT EXISTS (SELECT 1 FROM studio_trial.request_usage u
                          WHERE u.task_id = t.id AND u.settled IS NULL)
        RETURNING 1
    ) SELECT EXISTS (SELECT 1 FROM changed);
$$;

CREATE OR REPLACE FUNCTION studio_trial.heartbeat(
    task_id text, claim_token text, percent_complete integer
) RETURNS boolean LANGUAGE sql SET search_path = pg_catalog, studio_trial AS $$
    WITH stamp AS (SELECT floor(extract(epoch FROM statement_timestamp()))::bigint AS now),
    renewed AS (
        UPDATE studio_trial.task t
        SET expires = s.now + 150, updated = s.now,
            progress = greatest(t.progress, least(99, percent_complete))
        FROM stamp s
        WHERE t.id = task_id AND t.lease = claim_token AND t.state = 'running' AND t.expires > s.now
        RETURNING 1
    ) SELECT EXISTS (SELECT 1 FROM renewed);
$$;

CREATE OR REPLACE VIEW studio_trial.project_progress AS
SELECT p.project, t.kind, t.state, count(*) AS tasks, max(t.updated) AS last_activity
FROM studio_trial.project_task p JOIN studio_trial.task t ON t.id = p.task_id
GROUP BY p.project, t.kind, t.state;

CREATE OR REPLACE VIEW studio_trial.active_tasks AS
SELECT p.project, t.id, t.kind, t.worker, l.label, t.progress, t.updated, t.expires
FROM studio_trial.task t JOIN studio_trial.project_task p ON p.task_id = t.id
LEFT JOIN studio_trial.project_task_label l ON l.project = p.project AND l.task_id = t.id
WHERE t.state = 'running' AND t.expires > extract(epoch FROM statement_timestamp());

REVOKE ALL ON ALL TABLES IN SCHEMA studio_trial FROM PUBLIC;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA studio_trial FROM PUBLIC;
