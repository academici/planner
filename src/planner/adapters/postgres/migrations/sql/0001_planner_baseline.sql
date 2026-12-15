-- Planner 0.1.0 clean baseline PostgreSQL migration (core, access, config, workspace, artifacts).
-- Strictly transactional DDL: no BEGIN/COMMIT/ROLLBACK, no CONCURRENTLY.

-- Planner 0.1.0 project database baseline. Runner bookkeeping is created by runner_bootstrap.sql.
-- Dev mode: the bootstrap user (superuser `skm`) owns all objects; roles are created when allowed.
-- Server mode: an operator creates the roles beforehand if the migrating user lacks CREATEROLE (docs/guides/server-mode.md).

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolcreaterole)) THEN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'planner_app') THEN
            CREATE ROLE planner_app NOLOGIN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'planner_migrator') THEN
            CREATE ROLE planner_migrator NOLOGIN;
        END IF;
    ELSE
        RAISE NOTICE 'planner: current user cannot create roles; create planner_app and planner_migrator manually for server mode';
    END IF;
END
$$;

CREATE SCHEMA IF NOT EXISTS planner_core;

CREATE SCHEMA planner_access;

CREATE SCHEMA planner_artifacts;

CREATE SCHEMA planner_config;

CREATE SCHEMA planner_workspace;

CREATE FUNCTION planner_access.tg_api_tokens__kind() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    principal_kind text;
BEGIN
    SELECT kind INTO principal_kind FROM planner_access.principals WHERE id = NEW.principal_id;
    IF (principal_kind = 'worker') <> (NEW.kind IN ('worker', 'assignment')) THEN
        RAISE EXCEPTION 'token kind % does not match principal kind %', NEW.kind, principal_kind
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.kind = 'assignment' AND NEW.assignment_scope_id IS NULL THEN
        NEW.assignment_scope_id := NEW.scope_id;
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION planner_access.tg_keep_issued_binding() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    mutable_columns text[] := string_to_array(TG_ARGV[0], ',');
BEGIN
    IF (to_jsonb(OLD) - mutable_columns) IS DISTINCT FROM (to_jsonb(NEW) - mutable_columns)
        OR (to_jsonb(OLD) ->> 'revoked_at' IS NOT NULL AND
            (to_jsonb(OLD) -> 'revoked_at', to_jsonb(OLD) -> 'revoked_by') IS DISTINCT FROM
            (to_jsonb(NEW) -> 'revoked_at', to_jsonb(NEW) -> 'revoked_by'))
        OR (to_jsonb(OLD) ->> 'consumed_at' IS NOT NULL AND OLD IS DISTINCT FROM NEW
            AND (to_jsonb(OLD) - 'revoked_at') IS DISTINCT FROM (to_jsonb(NEW) - 'revoked_at'))
    THEN
        RAISE EXCEPTION 'issued access bindings are immutable' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION planner_access.tg_memberships__worker_scope() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.role = 'worker' AND EXISTS (
        SELECT 1 FROM planner_core.scopes s WHERE s.id = NEW.scope_id AND s.kind IN ('instance', 'host')
    ) THEN
        RAISE EXCEPTION 'worker role is not allowed on scope kind instance/host' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION planner_access.tg_notify_access_changed() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    PERFORM pg_notify('planner_access_changed', json_build_object(
        'table', TG_TABLE_NAME, 'id', COALESCE(to_jsonb(NEW)->>'id', to_jsonb(OLD)->>'id')
    )::text);
    RETURN NULL;
END $$;

CREATE FUNCTION planner_access.tg_principals__first_password() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF OLD.password_hash IS NOT NULL AND OLD.password_hash IS DISTINCT FROM NEW.password_hash THEN
        RAISE EXCEPTION 'the first password has already been set' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION planner_artifacts.tg_file_versions__immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'file versions are immutable' USING ERRCODE = 'restrict_violation';
END $$;

CREATE FUNCTION planner_config.tg_entry_history__append_only() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'planner_config.entry_history is append-only' USING ERRCODE = 'restrict_violation';
END;
$$;

CREATE FUNCTION planner_config.tg_generation__no_delete() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'planner_config.generation row cannot be deleted' USING ERRCODE = 'restrict_violation';
END;
$$;

CREATE FUNCTION planner_core.check_scope_parent() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    parent_kind text;
    parent_workspace uuid;
    expected text[];
BEGIN
    IF NEW.kind = 'instance' THEN
        RETURN NEW;
    END IF;
    SELECT kind, workspace_id INTO parent_kind, parent_workspace FROM planner_core.scopes WHERE id = NEW.parent_id;
    expected := CASE NEW.kind
        WHEN 'workspace' THEN ARRAY['instance']
        WHEN 'host' THEN ARRAY['instance']
        WHEN 'project' THEN ARRAY['workspace']
        WHEN 'plan' THEN ARRAY['project']
        WHEN 'run' THEN ARRAY['plan', 'project']
    END;
    IF (parent_kind = ANY(expected)) IS NOT TRUE THEN
        RAISE EXCEPTION 'planner: scope of kind % needs a parent of kind %, got %', NEW.kind, expected, parent_kind
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.kind IN ('project', 'plan', 'run') AND NEW.workspace_id IS DISTINCT FROM parent_workspace THEN
        RAISE EXCEPTION 'planner: scope % must belong to workspace % of its parent', NEW.id, parent_workspace
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE FUNCTION planner_core.forbid_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'planner: % on %.% is forbidden (append-only)', TG_OP, TG_TABLE_SCHEMA, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END
$$;

CREATE FUNCTION planner_core.forbid_row_update() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'planner: UPDATE on %.% is forbidden', TG_TABLE_SCHEMA, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END
$$;

CREATE FUNCTION planner_core.forbid_update() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'planner: rows of %.% are immutable', TG_TABLE_SCHEMA, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END
$$;

CREATE FUNCTION planner_core.grant_app(schema_name text, append_only_tables text[] DEFAULT '{}'::text[]) RETURNS void
    LANGUAGE plpgsql
    AS $_$
DECLARE
    table_name text;
BEGIN
    IF schema_name !~ '^planner_[a-z_]+$' THEN
        RAISE EXCEPTION 'planner: invalid schema name %', schema_name;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'planner_app') THEN
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO planner_app', schema_name);
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO planner_app', schema_name);
        EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO planner_app', schema_name);
        -- New tables start with read/append access; the owner migration grants mutable DML explicitly.
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I REVOKE UPDATE, DELETE ON TABLES FROM planner_app', schema_name);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT, INSERT ON TABLES TO planner_app', schema_name);
        FOREACH table_name IN ARRAY append_only_tables LOOP
            IF table_name !~ '^[a-z][a-z0-9_]*$' THEN
                RAISE EXCEPTION 'planner: invalid append-only table name %', table_name;
            END IF;
            EXECUTE format('REVOKE UPDATE, DELETE ON TABLE %I.%I FROM planner_app', schema_name, table_name);
        END LOOP;
        IF schema_name = 'planner_core'
            AND to_regclass('planner_core.schema_migrations') IS NOT NULL
            AND to_regclass('planner_core.schema_baseline') IS NOT NULL THEN
            -- Application commands can only read the migration history and baseline.
            REVOKE ALL PRIVILEGES ON planner_core.schema_migrations, planner_core.schema_baseline FROM planner_app;
            GRANT SELECT ON planner_core.schema_migrations, planner_core.schema_baseline TO planner_app;
        END IF;
    END IF;
END
$_$;

CREATE TABLE planner_access.api_tokens (
    id uuid NOT NULL,
    principal_id uuid NOT NULL,
    kind text DEFAULT 'personal'::text NOT NULL,
    name text NOT NULL,
    prefix text NOT NULL,
    secret_hash bytea NOT NULL,
    scope_id uuid,
    permissions text[],
    expires_at timestamp with time zone,
    created_at timestamp with time zone NOT NULL,
    created_by uuid NOT NULL,
    last_used_at timestamp with time zone,
    revoked_at timestamp with time zone,
    revoked_by uuid,
    assignment_id uuid,
    step_id uuid,
    superseded_by uuid,
    scope_grants jsonb,
    assignment_scope_id uuid,
    worker_id uuid,
    CONSTRAINT ck_api_tokens__assignment CHECK (((kind = 'assignment'::text) = (assignment_id IS NOT NULL))),
    CONSTRAINT ck_api_tokens__assignment_scope CHECK ((((kind = 'assignment'::text) = (assignment_scope_id IS NOT NULL)) AND ((assignment_scope_id IS NULL) OR ((scope_id IS NOT NULL) AND (assignment_scope_id = scope_id))))),
    CONSTRAINT ck_api_tokens__expiry CHECK (((expires_at IS NULL) OR (expires_at > created_at) OR ((expires_at = created_at) AND (superseded_by IS NOT NULL)))),
    CONSTRAINT ck_api_tokens__kind CHECK ((kind = ANY (ARRAY['personal'::text, 'worker'::text, 'assignment'::text]))),
    CONSTRAINT ck_api_tokens__kind_expiry CHECK (((kind = 'personal'::text) OR (expires_at IS NOT NULL))),
    CONSTRAINT ck_api_tokens__name CHECK ((name ~ '^[A-Za-z0-9 ._-]{1,100}$'::text)),
    CONSTRAINT ck_api_tokens__prefix CHECK ((prefix ~ '^(live_)?[a-z2-7]{8}$'::text)),
    CONSTRAINT ck_api_tokens__revoked CHECK (((revoked_at IS NULL) = (revoked_by IS NULL))),
    CONSTRAINT ck_api_tokens__scope_grants CHECK (((scope_grants IS NULL) OR ((kind <> 'assignment'::text) AND (scope_id IS NULL) AND (permissions IS NULL) AND (jsonb_typeof(scope_grants) = 'object'::text)))),
    CONSTRAINT ck_api_tokens__secret_hash CHECK ((octet_length(secret_hash) = 32)),
    CONSTRAINT ck_api_tokens__step CHECK (((kind = 'assignment'::text) = (step_id IS NOT NULL))),
    CONSTRAINT ck_api_tokens__superseded CHECK (((superseded_by IS NULL) OR ((kind <> 'assignment'::text) AND (superseded_by <> id)))),
    CONSTRAINT ck_api_tokens__worker_binding CHECK (((worker_id IS NULL) OR (kind = 'worker'::text)))
);

CREATE TABLE planner_access.memberships (
    scope_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    role text NOT NULL,
    granted_by uuid,
    granted_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_memberships__role CHECK ((role = ANY (ARRAY['owner'::text, 'maintainer'::text, 'member'::text, 'viewer'::text, 'worker'::text])))
);

CREATE TABLE planner_access.pairing_tokens (
    id uuid NOT NULL,
    issuer_id uuid NOT NULL,
    issuer_token_id uuid,
    workspace_id uuid NOT NULL,
    secret_hash bytea NOT NULL,
    binding jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone,
    consumed_at timestamp with time zone,
    result_principal_id uuid,
    result_token_id uuid,
    result_worker_id uuid,
    CONSTRAINT ck_pairing_tokens__consumed CHECK ((((consumed_at IS NULL) AND (result_token_id IS NULL) AND (result_principal_id IS NULL) AND (result_worker_id IS NULL)) OR ((consumed_at IS NOT NULL) AND (result_token_id IS NOT NULL) AND (result_principal_id IS NOT NULL)))),
    CONSTRAINT pairing_tokens_binding_check CHECK ((jsonb_typeof(binding) = 'object'::text)),
    CONSTRAINT pairing_tokens_check CHECK ((expires_at > created_at)),
    CONSTRAINT pairing_tokens_secret_hash_check CHECK ((octet_length(secret_hash) = 32))
);

CREATE TABLE planner_access.principal_identities (
    principal_id uuid NOT NULL,
    issuer text NOT NULL,
    subject text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_principal_identities__issuer CHECK (((char_length(issuer) >= 1) AND (char_length(issuer) <= 200))),
    CONSTRAINT ck_principal_identities__subject CHECK (((char_length(subject) >= 1) AND (char_length(subject) <= 300)))
);

CREATE TABLE planner_access.principals (
    id uuid NOT NULL,
    kind text NOT NULL,
    display_name text NOT NULL,
    state text DEFAULT 'active'::text NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    created_by uuid,
    updated_at timestamp with time zone NOT NULL,
    password_hash bytea,
    CONSTRAINT ck_principals__display_name CHECK (((char_length(display_name) >= 1) AND (char_length(display_name) <= 200))),
    CONSTRAINT ck_principals__kind CHECK ((kind = ANY (ARRAY['human'::text, 'service'::text, 'worker'::text]))),
    CONSTRAINT ck_principals__password CHECK (((password_hash IS NULL) OR ((kind = 'human'::text) AND (octet_length(password_hash) = 48)))),
    CONSTRAINT ck_principals__row_version CHECK ((row_version >= 1)),
    CONSTRAINT ck_principals__state CHECK ((state = ANY (ARRAY['active'::text, 'disabled'::text])))
);

CREATE TABLE planner_access.web_sessions (
    id uuid NOT NULL,
    principal_id uuid NOT NULL,
    secret_hash bytea NOT NULL,
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone,
    CONSTRAINT web_sessions_check CHECK ((expires_at > created_at)),
    CONSTRAINT web_sessions_secret_hash_check CHECK ((octet_length(secret_hash) = 32))
);

CREATE TABLE planner_artifacts.access_grants (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    file_version_id uuid NOT NULL,
    reason text NOT NULL,
    ref text NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone,
    CONSTRAINT ck_access_grants__expiry CHECK ((expires_at > created_at)),
    CONSTRAINT ck_access_grants__reason CHECK ((reason = ANY (ARRAY['assignment'::text, 'share'::text]))),
    CONSTRAINT ck_access_grants__ref CHECK (((char_length(ref) >= 1) AND (char_length(ref) <= 200)))
);

CREATE TABLE planner_artifacts.blob_locations (
    workspace_id uuid NOT NULL,
    blob_id uuid NOT NULL,
    backend_id text NOT NULL,
    storage_key text NOT NULL,
    storage_version text,
    state text DEFAULT 'present'::text NOT NULL,
    verified_at timestamp with time zone,
    CONSTRAINT ck_blob_locations__state CHECK ((state = ANY (ARRAY['present'::text, 'missing'::text])))
);

CREATE TABLE planner_artifacts.blobs (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    hash_algorithm text DEFAULT 'sha256'::text NOT NULL,
    content_digest text NOT NULL,
    size_bytes bigint NOT NULL,
    detected_media_type text NOT NULL,
    availability text DEFAULT 'available'::text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    verified_at timestamp with time zone,
    CONSTRAINT ck_blobs__algorithm CHECK ((hash_algorithm = 'sha256'::text)),
    CONSTRAINT ck_blobs__availability CHECK ((availability = ANY (ARRAY['available'::text, 'missing'::text]))),
    CONSTRAINT ck_blobs__digest CHECK ((content_digest ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_blobs__size CHECK ((size_bytes >= 0))
);

CREATE TABLE planner_artifacts.file_versions (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    file_id uuid NOT NULL,
    version_no integer NOT NULL,
    blob_id uuid NOT NULL,
    original_filename text NOT NULL,
    declared_media_type text,
    description text DEFAULT ''::text NOT NULL,
    source jsonb NOT NULL,
    safety jsonb NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_file_versions__description CHECK ((char_length(description) <= 2000)),
    CONSTRAINT ck_file_versions__filename CHECK ((((octet_length(original_filename) >= 1) AND (octet_length(original_filename) <= 255)) AND (original_filename !~ '[/\\[:cntrl:]]'::text) AND (original_filename <> ALL (ARRAY['.'::text, '..'::text])))),
    CONSTRAINT ck_file_versions__safety_size CHECK ((octet_length((safety)::text) < 65536)),
    CONSTRAINT ck_file_versions__source_size CHECK ((octet_length((source)::text) < 4096)),
    CONSTRAINT ck_file_versions__version_no CHECK ((version_no >= 1))
);

CREATE TABLE planner_artifacts.files (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid,
    title text NOT NULL,
    origin text NOT NULL,
    classification text NOT NULL,
    current_version_id uuid,
    state text DEFAULT 'active'::text NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    created_by uuid NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_files__classification CHECK ((classification = ANY (ARRAY['public'::text, 'internal'::text, 'confidential'::text, 'restricted'::text]))),
    CONSTRAINT ck_files__origin CHECK ((origin = ANY (ARRAY['upload'::text, 'evidence'::text, 'transcript'::text, 'patch'::text, 'report'::text, 'import'::text, 'capture'::text]))),
    CONSTRAINT ck_files__state CHECK ((state = ANY (ARRAY['active'::text, 'trashed'::text]))),
    CONSTRAINT ck_files__title CHECK (((char_length(title) >= 1) AND (char_length(title) <= 300)))
);

CREATE TABLE planner_artifacts.staged_blobs (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    content_digest text NOT NULL,
    size_bytes bigint NOT NULL,
    media_type text NOT NULL,
    detected_media_type text NOT NULL,
    backend_id text NOT NULL,
    storage_key text NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    consumed_at timestamp with time zone,
    consumed_request_id text,
    CONSTRAINT ck_staged_blobs__consumed CHECK (((consumed_at IS NULL) = (consumed_request_id IS NULL))),
    CONSTRAINT ck_staged_blobs__digest CHECK ((content_digest ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_staged_blobs__expiry CHECK ((expires_at > created_at)),
    CONSTRAINT ck_staged_blobs__size CHECK ((size_bytes >= 0))
);

CREATE TABLE planner_artifacts.storage_backends (
    id text NOT NULL,
    kind text NOT NULL,
    config_ref text NOT NULL,
    state text DEFAULT 'active'::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_storage_backends__id CHECK ((id ~ '^[a-z][a-z0-9-]{1,31}$'::text)),
    CONSTRAINT ck_storage_backends__kind CHECK ((kind = ANY (ARRAY['local'::text, 's3'::text]))),
    CONSTRAINT ck_storage_backends__state CHECK ((state = ANY (ARRAY['active'::text, 'readonly'::text, 'retired'::text])))
);

CREATE TABLE planner_config.entries (
    id uuid NOT NULL,
    scope_id uuid NOT NULL,
    key text NOT NULL,
    op text NOT NULL,
    value jsonb,
    locked boolean DEFAULT false NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    reason text DEFAULT ''::text NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_by uuid NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_entries__append_array CHECK (((op <> 'append'::text) OR (jsonb_typeof(value) = 'array'::text))),
    CONSTRAINT ck_entries__key CHECK ((key ~ '^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){1,3}$'::text)),
    CONSTRAINT ck_entries__op CHECK ((op = ANY (ARRAY['set'::text, 'unset'::text, 'append'::text]))),
    CONSTRAINT ck_entries__op_value CHECK (((op = 'unset'::text) = (value IS NULL))),
    CONSTRAINT ck_entries__reason_len CHECK ((char_length(reason) <= 2000)),
    CONSTRAINT ck_entries__row_version CHECK ((row_version >= 1)),
    CONSTRAINT ck_entries__value_size CHECK (((value IS NULL) OR (octet_length((value)::text) <= 65536)))
);

CREATE TABLE planner_config.entry_history (
    id uuid NOT NULL,
    entry_id uuid NOT NULL,
    scope_id uuid NOT NULL,
    key text NOT NULL,
    change_kind text NOT NULL,
    old_op text,
    old_value jsonb,
    old_locked boolean,
    new_op text,
    new_value jsonb,
    new_locked boolean,
    actor_id uuid NOT NULL,
    request_id text,
    reason text DEFAULT ''::text NOT NULL,
    generation bigint NOT NULL,
    changed_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_entry_history__change_kind CHECK ((change_kind = ANY (ARRAY['created'::text, 'updated'::text, 'removed'::text, 'locked'::text, 'unlocked'::text]))),
    CONSTRAINT ck_entry_history__new_op CHECK (((new_op IS NULL) OR (new_op = ANY (ARRAY['set'::text, 'unset'::text, 'append'::text])))),
    CONSTRAINT ck_entry_history__old_op CHECK (((old_op IS NULL) OR (old_op = ANY (ARRAY['set'::text, 'unset'::text, 'append'::text])))),
    CONSTRAINT ck_entry_history__shape CHECK ((((change_kind = 'created'::text) AND (old_op IS NULL) AND (new_op IS NOT NULL)) OR ((change_kind = 'removed'::text) AND (old_op IS NOT NULL) AND (new_op IS NULL)) OR ((change_kind = ANY (ARRAY['updated'::text, 'locked'::text, 'unlocked'::text])) AND (old_op IS NOT NULL) AND (new_op IS NOT NULL))))
);

CREATE TABLE planner_config.generation (
    id smallint DEFAULT 1 NOT NULL,
    value bigint DEFAULT 0 NOT NULL,
    CONSTRAINT ck_generation__single CHECK ((id = 1)),
    CONSTRAINT ck_generation__value CHECK ((value >= 0))
);

CREATE TABLE planner_core.audit_records (
    id uuid NOT NULL,
    workspace_id uuid,
    actor_id uuid NOT NULL,
    action text NOT NULL,
    target jsonb DEFAULT '{}'::jsonb NOT NULL,
    decision text NOT NULL,
    reason_code text,
    request_id text NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_audit_records__decision CHECK ((decision = ANY (ARRAY['allowed'::text, 'denied'::text]))),
    CONSTRAINT ck_audit_records__reason CHECK (((decision = 'denied'::text) = (reason_code IS NOT NULL))),
    CONSTRAINT ck_audit_records__target_object CHECK ((jsonb_typeof(target) = 'object'::text))
);

CREATE TABLE planner_core.consumer_receipts (
    consumer_id text NOT NULL,
    event_id uuid NOT NULL,
    processed_at timestamp with time zone NOT NULL
);

CREATE TABLE planner_core.domain_events (
    id uuid NOT NULL,
    workspace_id uuid,
    stream_kind text NOT NULL,
    stream_id uuid NOT NULL,
    stream_seq bigint NOT NULL,
    workspace_seq bigint,
    global_position bigint,
    event_type text NOT NULL,
    schema_version integer DEFAULT 1 NOT NULL,
    actor_id uuid,
    request_id text,
    correlation_id text NOT NULL,
    causation_id text,
    payload jsonb NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    parent_causation_id text,
    CONSTRAINT ck_domain_events__global_position CHECK ((((workspace_id IS NULL) AND (global_position IS NOT NULL) AND (global_position >= 1)) OR ((workspace_id IS NOT NULL) AND (global_position IS NULL)))),
    CONSTRAINT ck_domain_events__parent_causation_id CHECK (((parent_causation_id IS NULL) OR (char_length(parent_causation_id) <= 64))),
    CONSTRAINT ck_domain_events__payload_object CHECK ((jsonb_typeof(payload) = 'object'::text)),
    CONSTRAINT ck_domain_events__payload_size CHECK ((octet_length((payload)::text) <= 262144)),
    CONSTRAINT ck_domain_events__schema_version CHECK ((schema_version >= 1)),
    CONSTRAINT ck_domain_events__seq CHECK ((stream_seq >= 1)),
    CONSTRAINT ck_domain_events__type CHECK ((event_type ~ '^urn:planner:[a-z][a-z0-9-]*:event:[a-z][a-z0-9-]*:v[1-9][0-9]*$'::text)),
    CONSTRAINT ck_domain_events__workspace_seq CHECK (((workspace_id IS NULL) = (workspace_seq IS NULL)))
);

CREATE TABLE planner_core.event_streams (
    stream_kind text NOT NULL,
    stream_id uuid NOT NULL,
    last_seq bigint DEFAULT 0 NOT NULL,
    CONSTRAINT ck_event_streams__last_seq CHECK ((last_seq >= 0))
);

CREATE TABLE planner_core.idempotency_receipts (
    id uuid NOT NULL,
    workspace_id uuid,
    principal_id uuid NOT NULL,
    operation text NOT NULL,
    key text NOT NULL,
    request_digest text NOT NULL,
    result_type text NOT NULL,
    result jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    scope_key uuid GENERATED ALWAYS AS (COALESCE(workspace_id, '00000000-0000-0000-0000-000000000000'::uuid)) STORED,
    CONSTRAINT ck_idempotency_receipts__digest CHECK ((request_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_idempotency_receipts__expiry CHECK ((expires_at > created_at)),
    CONSTRAINT ck_idempotency_receipts__key CHECK ((key ~ '^[A-Za-z0-9._:-]{1,200}$'::text)),
    CONSTRAINT ck_idempotency_receipts__operation CHECK ((operation ~ '^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$'::text)),
    CONSTRAINT ck_idempotency_receipts__result_size CHECK ((octet_length((result)::text) <= 1048576)),
    CONSTRAINT ck_idempotency_receipts__result_type CHECK (((char_length(result_type) >= 1) AND (char_length(result_type) <= 200)))
);

CREATE TABLE planner_core.outbox (
    id uuid NOT NULL,
    event_id uuid NOT NULL,
    destination text NOT NULL,
    state text DEFAULT 'pending'::text NOT NULL,
    available_at timestamp with time zone NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    delivery_generation integer DEFAULT 1 NOT NULL,
    last_error text,
    delivered_at timestamp with time zone,
    claimed_at timestamp with time zone,
    claimed_by text,
    dead_notified_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_outbox__attempts CHECK ((attempts >= 0)),
    CONSTRAINT ck_outbox__claim CHECK ((((claimed_at IS NULL) = (claimed_by IS NULL)) AND ((claimed_by IS NULL) OR ((char_length(claimed_by) >= 1) AND (char_length(claimed_by) <= 200))))),
    CONSTRAINT ck_outbox__dead_notified CHECK (((dead_notified_at IS NULL) OR (state = 'dead'::text))),
    CONSTRAINT ck_outbox__delivered_at CHECK (((state = 'delivered'::text) = (delivered_at IS NOT NULL))),
    CONSTRAINT ck_outbox__delivery_generation CHECK ((delivery_generation >= 1)),
    CONSTRAINT ck_outbox__destination CHECK (((destination = 'sse'::text) OR (destination ~ '^([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*|hook:[a-z0-9][a-z0-9_-]*)$'::text))),
    CONSTRAINT ck_outbox__last_error_size CHECK (((last_error IS NULL) OR (length(last_error) <= 4000))),
    CONSTRAINT ck_outbox__state CHECK ((state = ANY (ARRAY['pending'::text, 'delivered'::text, 'failed'::text, 'dead'::text])))
);

CREATE TABLE planner_core.scopes (
    id uuid NOT NULL,
    kind text NOT NULL,
    parent_id uuid,
    workspace_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_scopes__kind CHECK ((kind = ANY (ARRAY['instance'::text, 'workspace'::text, 'project'::text, 'plan'::text, 'run'::text, 'host'::text]))),
    CONSTRAINT ck_scopes__root CHECK (((kind = 'instance'::text) = (parent_id IS NULL))),
    CONSTRAINT ck_scopes__workspace_id CHECK ((((kind = ANY (ARRAY['instance'::text, 'host'::text])) AND (workspace_id IS NULL)) OR ((kind = 'workspace'::text) AND (workspace_id IS NOT NULL) AND (workspace_id = id)) OR ((kind = ANY (ARRAY['project'::text, 'plan'::text, 'run'::text])) AND (workspace_id IS NOT NULL))))
);

CREATE TABLE planner_core.workspace_event_counters (
    workspace_id uuid NOT NULL,
    last_seq bigint DEFAULT 0 NOT NULL,
    CONSTRAINT ck_workspace_event_counters__last_seq CHECK ((last_seq >= 0))
);

CREATE TABLE planner_workspace.checkout_bindings (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    host_id uuid NOT NULL,
    repository_id uuid NOT NULL,
    local_locator text NOT NULL,
    state text NOT NULL,
    observed_remotes text[] DEFAULT '{}'::text[] NOT NULL,
    observed_head text,
    last_verified_at timestamp with time zone NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_checkout_bindings__head CHECK (((observed_head IS NULL) OR (observed_head ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'::text))),
    CONSTRAINT ck_checkout_bindings__locator CHECK ((((char_length(local_locator) >= 1) AND (char_length(local_locator) <= 4096)) AND ((local_locator ~ '^/'::text) OR (local_locator ~ '^[A-Za-z]:\\'::text)) AND (POSITION(('
'::text) IN (local_locator)) = 0))),
    CONSTRAINT ck_checkout_bindings__state CHECK ((state = ANY (ARRAY['active'::text, 'missing'::text, 'mismatched'::text, 'removed'::text])))
);

CREATE TABLE planner_workspace.hosts (
    id uuid NOT NULL,
    name text NOT NULL,
    os text NOT NULL,
    arch text NOT NULL,
    state text DEFAULT 'active'::text NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    registered_at timestamp with time zone NOT NULL,
    last_seen_at timestamp with time zone,
    CONSTRAINT ck_hosts__arch CHECK ((arch = ANY (ARRAY['x86_64'::text, 'arm64'::text, 'other'::text]))),
    CONSTRAINT ck_hosts__name CHECK ((name ~ '^[a-z0-9][a-z0-9.-]{0,62}$'::text)),
    CONSTRAINT ck_hosts__os CHECK ((os = ANY (ARRAY['linux'::text, 'macos'::text, 'windows'::text]))),
    CONSTRAINT ck_hosts__state CHECK ((state = ANY (ARRAY['active'::text, 'retired'::text])))
);

CREATE TABLE planner_workspace.project_repositories (
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    repository_id uuid NOT NULL,
    mount_name text NOT NULL,
    role text NOT NULL,
    attached_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_project_repositories__mount_name CHECK ((mount_name ~ '^[a-z0-9][a-z0-9_-]{0,31}$'::text)),
    CONSTRAINT ck_project_repositories__role CHECK ((role = ANY (ARRAY['primary'::text, 'secondary'::text, 'docs'::text, 'infra'::text])))
);

CREATE TABLE planner_workspace.projects (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    slug text NOT NULL,
    title text NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    state text DEFAULT 'active'::text NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_projects__description CHECK ((char_length(description) <= 4000)),
    CONSTRAINT ck_projects__slug CHECK ((slug ~ '^[a-z0-9]([a-z0-9]|-(?=[a-z0-9])){1,62}$'::text)),
    CONSTRAINT ck_projects__state CHECK ((state = ANY (ARRAY['active'::text, 'archived'::text]))),
    CONSTRAINT ck_projects__title CHECK (((char_length(title) >= 1) AND (char_length(title) <= 200)))
);

CREATE TABLE planner_workspace.repositories (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    title text NOT NULL,
    canonical_remote text,
    provider text NOT NULL,
    external_id text,
    row_version bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_repositories__provider CHECK ((provider = ANY (ARRAY['github'::text, 'gitlab'::text, 'bitbucket'::text, 'gitea'::text, 'other'::text, 'none'::text]))),
    CONSTRAINT ck_repositories__provider_none CHECK (((canonical_remote IS NULL) = (provider = 'none'::text))),
    CONSTRAINT ck_repositories__title CHECK (((char_length(title) >= 1) AND (char_length(title) <= 200)))
);

CREATE TABLE planner_workspace.repository_remotes (
    workspace_id uuid NOT NULL,
    repository_id uuid NOT NULL,
    normalized_url text NOT NULL,
    display_url text NOT NULL,
    is_primary boolean DEFAULT false NOT NULL,
    added_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_repository_remotes__normalized CHECK ((normalized_url ~ '^[^/\s]+/[^\s]+$'::text))
);

CREATE TABLE planner_workspace.workers (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    host_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    display_name text NOT NULL,
    capabilities jsonb NOT NULL,
    state text DEFAULT 'offline'::text NOT NULL,
    last_heartbeat_at timestamp with time zone,
    registered_at timestamp with time zone NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    CONSTRAINT ck_workers__capabilities_size CHECK ((octet_length((capabilities)::text) < 16384)),
    CONSTRAINT ck_workers__display_name CHECK (((char_length(display_name) >= 1) AND (char_length(display_name) <= 100))),
    CONSTRAINT ck_workers__state CHECK ((state = ANY (ARRAY['online'::text, 'draining'::text, 'offline'::text, 'retired'::text])))
);

CREATE TABLE planner_workspace.workspaces (
    id uuid NOT NULL,
    slug text NOT NULL,
    title text NOT NULL,
    state text DEFAULT 'active'::text NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_workspaces__slug CHECK ((slug ~ '^[a-z0-9]([a-z0-9]|-(?=[a-z0-9])){1,62}$'::text)),
    CONSTRAINT ck_workspaces__state CHECK ((state = ANY (ARRAY['active'::text, 'suspended'::text, 'archived'::text]))),
    CONSTRAINT ck_workspaces__title CHECK (((char_length(title) >= 1) AND (char_length(title) <= 200)))
);

ALTER TABLE ONLY planner_access.api_tokens
    ADD CONSTRAINT api_tokens_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_access.pairing_tokens
    ADD CONSTRAINT pairing_tokens_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_access.pairing_tokens
    ADD CONSTRAINT pairing_tokens_secret_hash_key UNIQUE (secret_hash);

ALTER TABLE ONLY planner_access.memberships
    ADD CONSTRAINT pk_memberships PRIMARY KEY (scope_id, principal_id);

ALTER TABLE ONLY planner_access.principal_identities
    ADD CONSTRAINT pk_principal_identities PRIMARY KEY (issuer, subject);

ALTER TABLE ONLY planner_access.principals
    ADD CONSTRAINT principals_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_access.api_tokens
    ADD CONSTRAINT uq_api_tokens__prefix UNIQUE (prefix);

ALTER TABLE ONLY planner_access.web_sessions
    ADD CONSTRAINT web_sessions_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_access.web_sessions
    ADD CONSTRAINT web_sessions_secret_hash_key UNIQUE (secret_hash);

ALTER TABLE ONLY planner_artifacts.access_grants
    ADD CONSTRAINT access_grants_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_artifacts.blobs
    ADD CONSTRAINT blobs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_artifacts.file_versions
    ADD CONSTRAINT file_versions_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_artifacts.files
    ADD CONSTRAINT files_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_artifacts.blob_locations
    ADD CONSTRAINT pk_blob_locations PRIMARY KEY (blob_id, backend_id);

ALTER TABLE ONLY planner_artifacts.staged_blobs
    ADD CONSTRAINT staged_blobs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_artifacts.storage_backends
    ADD CONSTRAINT storage_backends_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_artifacts.blob_locations
    ADD CONSTRAINT uq_blob_locations__backend_id_storage_key UNIQUE (backend_id, storage_key);

ALTER TABLE ONLY planner_artifacts.blobs
    ADD CONSTRAINT uq_blobs__workspace_id_digest UNIQUE (workspace_id, hash_algorithm, content_digest, size_bytes);

ALTER TABLE ONLY planner_artifacts.blobs
    ADD CONSTRAINT uq_blobs__workspace_id_id UNIQUE (workspace_id, id);

ALTER TABLE ONLY planner_artifacts.file_versions
    ADD CONSTRAINT uq_file_versions__file_id_version_no UNIQUE (file_id, version_no);

ALTER TABLE ONLY planner_artifacts.file_versions
    ADD CONSTRAINT uq_file_versions__workspace_id_file_id_id UNIQUE (workspace_id, file_id, id);

ALTER TABLE ONLY planner_artifacts.file_versions
    ADD CONSTRAINT uq_file_versions__workspace_id_id UNIQUE (workspace_id, id);

ALTER TABLE ONLY planner_artifacts.files
    ADD CONSTRAINT uq_files__workspace_id_id UNIQUE (workspace_id, id);

ALTER TABLE ONLY planner_config.entries
    ADD CONSTRAINT entries_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_config.entry_history
    ADD CONSTRAINT entry_history_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_config.generation
    ADD CONSTRAINT generation_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_config.entries
    ADD CONSTRAINT uq_entries__scope_id_key UNIQUE (scope_id, key);

ALTER TABLE ONLY planner_core.audit_records
    ADD CONSTRAINT audit_records_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_core.domain_events
    ADD CONSTRAINT domain_events_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_core.idempotency_receipts
    ADD CONSTRAINT idempotency_receipts_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_core.outbox
    ADD CONSTRAINT outbox_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_core.consumer_receipts
    ADD CONSTRAINT pk_consumer_receipts PRIMARY KEY (consumer_id, event_id);

ALTER TABLE ONLY planner_core.event_streams
    ADD CONSTRAINT pk_event_streams PRIMARY KEY (stream_kind, stream_id);

ALTER TABLE ONLY planner_core.scopes
    ADD CONSTRAINT scopes_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_core.domain_events
    ADD CONSTRAINT uq_domain_events__stream UNIQUE (stream_kind, stream_id, stream_seq);

ALTER TABLE ONLY planner_core.domain_events
    ADD CONSTRAINT uq_domain_events__workspace_seq UNIQUE (workspace_id, workspace_seq);

ALTER TABLE ONLY planner_core.idempotency_receipts
    ADD CONSTRAINT uq_idempotency_receipts__scope_key_principal_id_operation_key UNIQUE (scope_key, principal_id, operation, key);

ALTER TABLE ONLY planner_core.outbox
    ADD CONSTRAINT uq_outbox__event_id_destination UNIQUE (event_id, destination);

ALTER TABLE ONLY planner_core.workspace_event_counters
    ADD CONSTRAINT workspace_event_counters_pkey PRIMARY KEY (workspace_id);

ALTER TABLE ONLY planner_workspace.checkout_bindings
    ADD CONSTRAINT checkout_bindings_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_workspace.hosts
    ADD CONSTRAINT hosts_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_workspace.project_repositories
    ADD CONSTRAINT pk_project_repositories PRIMARY KEY (project_id, mount_name);

ALTER TABLE ONLY planner_workspace.repository_remotes
    ADD CONSTRAINT pk_repository_remotes PRIMARY KEY (repository_id, normalized_url);

ALTER TABLE ONLY planner_workspace.projects
    ADD CONSTRAINT projects_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_workspace.repositories
    ADD CONSTRAINT repositories_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_workspace.checkout_bindings
    ADD CONSTRAINT uq_checkout_bindings__workspace_id_id UNIQUE (workspace_id, id);

ALTER TABLE ONLY planner_workspace.hosts
    ADD CONSTRAINT uq_hosts__name UNIQUE (name);

ALTER TABLE ONLY planner_workspace.project_repositories
    ADD CONSTRAINT uq_project_repositories__project_id_repository_id UNIQUE (project_id, repository_id);

ALTER TABLE ONLY planner_workspace.projects
    ADD CONSTRAINT uq_projects__workspace_id_id UNIQUE (workspace_id, id);

ALTER TABLE ONLY planner_workspace.projects
    ADD CONSTRAINT uq_projects__workspace_id_slug UNIQUE (workspace_id, slug);

ALTER TABLE ONLY planner_workspace.repositories
    ADD CONSTRAINT uq_repositories__workspace_id_id UNIQUE (workspace_id, id);

ALTER TABLE ONLY planner_workspace.repository_remotes
    ADD CONSTRAINT uq_repository_remotes__workspace_id_normalized_url UNIQUE (workspace_id, normalized_url);

ALTER TABLE ONLY planner_workspace.workers
    ADD CONSTRAINT uq_workers__principal_id UNIQUE (principal_id);

ALTER TABLE ONLY planner_workspace.workers
    ADD CONSTRAINT uq_workers__workspace_id_id UNIQUE (workspace_id, id);

ALTER TABLE ONLY planner_workspace.workspaces
    ADD CONSTRAINT uq_workspaces__slug UNIQUE (slug);

ALTER TABLE ONLY planner_workspace.workers
    ADD CONSTRAINT workers_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_workspace.workspaces
    ADD CONSTRAINT workspaces_pkey PRIMARY KEY (id);

CREATE INDEX ix_api_tokens__assignment_id ON planner_access.api_tokens USING btree (assignment_id) WHERE (assignment_id IS NOT NULL);

CREATE INDEX ix_api_tokens__principal_id_created_at ON planner_access.api_tokens USING btree (principal_id, created_at, id);

CREATE INDEX ix_memberships__principal_id ON planner_access.memberships USING btree (principal_id);

CREATE INDEX ix_memberships__scope_id_role ON planner_access.memberships USING btree (scope_id, role);

CREATE INDEX ix_pairing_tokens__workspace ON planner_access.pairing_tokens USING btree (workspace_id);

CREATE INDEX ix_principal_identities__principal_id ON planner_access.principal_identities USING btree (principal_id);

CREATE INDEX ix_principals__kind_created_at ON planner_access.principals USING btree (kind, created_at, id);

CREATE INDEX ix_web_sessions__principal_id ON planner_access.web_sessions USING btree (principal_id);

CREATE UNIQUE INDEX uq_api_tokens__principal_id_name_active ON planner_access.api_tokens USING btree (principal_id, name) WHERE ((revoked_at IS NULL) AND (superseded_by IS NULL));

CREATE INDEX ix_access_grants__principal_id_file_version_id_active ON planner_artifacts.access_grants USING btree (principal_id, file_version_id) WHERE (revoked_at IS NULL);

CREATE INDEX ix_access_grants__reason_ref_active ON planner_artifacts.access_grants USING btree (reason, ref) WHERE (revoked_at IS NULL);

CREATE INDEX ix_file_versions__blob_id ON planner_artifacts.file_versions USING btree (blob_id);

CREATE INDEX ix_files__workspace_id_project_id_created_at ON planner_artifacts.files USING btree (workspace_id, project_id, created_at DESC, id);

CREATE INDEX ix_staged_blobs__backend_id_storage_key ON planner_artifacts.staged_blobs USING btree (backend_id, storage_key);

CREATE INDEX ix_staged_blobs__consumed_at ON planner_artifacts.staged_blobs USING btree (consumed_at) WHERE (consumed_at IS NOT NULL);

CREATE INDEX ix_staged_blobs__expires_at_unconsumed ON planner_artifacts.staged_blobs USING btree (expires_at) WHERE (consumed_at IS NULL);

CREATE INDEX ix_entries__key ON planner_config.entries USING btree (key);

CREATE INDEX ix_entry_history__changed_at ON planner_config.entry_history USING btree (changed_at DESC, id DESC);

CREATE INDEX ix_entry_history__scope_id_key_changed_at ON planner_config.entry_history USING btree (scope_id, key, changed_at DESC, id DESC);

CREATE INDEX ix_audit_records__actor_id_recorded_at ON planner_core.audit_records USING btree (actor_id, recorded_at);

CREATE INDEX ix_audit_records__workspace_id_recorded_at ON planner_core.audit_records USING btree (workspace_id, recorded_at);

CREATE INDEX ix_consumer_receipts__processed_at ON planner_core.consumer_receipts USING btree (processed_at);

CREATE INDEX ix_domain_events__correlation_id ON planner_core.domain_events USING btree (correlation_id);

CREATE INDEX ix_domain_events__event_type_recorded_at ON planner_core.domain_events USING btree (event_type, recorded_at);

CREATE INDEX ix_domain_events__stream_id ON planner_core.domain_events USING btree (stream_id);

CREATE INDEX ix_idempotency_receipts__expires_at ON planner_core.idempotency_receipts USING btree (expires_at);

CREATE INDEX ix_outbox__dead_notification_due ON planner_core.outbox USING btree (available_at, id) WHERE ((state = 'dead'::text) AND (dead_notified_at IS NULL));

CREATE INDEX ix_outbox__delivered_at ON planner_core.outbox USING btree (delivered_at) WHERE (state = 'delivered'::text);

CREATE INDEX ix_outbox__destination_state ON planner_core.outbox USING btree (destination, state);

CREATE INDEX ix_outbox__state_available_at ON planner_core.outbox USING btree (state, available_at) WHERE (state = ANY (ARRAY['pending'::text, 'failed'::text]));

CREATE INDEX ix_scopes__parent_id ON planner_core.scopes USING btree (parent_id);

CREATE INDEX ix_scopes__workspace_id_kind ON planner_core.scopes USING btree (workspace_id, kind);

CREATE UNIQUE INDEX uq_domain_events__global_position ON planner_core.domain_events USING btree (global_position) WHERE (global_position IS NOT NULL);

CREATE UNIQUE INDEX uq_scopes__single_instance ON planner_core.scopes USING btree (kind) WHERE (kind = 'instance'::text);

CREATE INDEX ix_project_repositories__repository_id ON planner_workspace.project_repositories USING btree (repository_id);

CREATE INDEX ix_projects__workspace_id_state ON planner_workspace.projects USING btree (workspace_id, state);

CREATE INDEX ix_workers__state_last_heartbeat_at ON planner_workspace.workers USING btree (state, last_heartbeat_at);

CREATE INDEX ix_workers__workspace_id_state ON planner_workspace.workers USING btree (workspace_id, state);

CREATE UNIQUE INDEX uq_checkout_bindings__host_id_repository_id_live ON planner_workspace.checkout_bindings USING btree (host_id, repository_id) WHERE (state <> 'removed'::text);

CREATE UNIQUE INDEX uq_project_repositories__one_primary ON planner_workspace.project_repositories USING btree (project_id) WHERE (role = 'primary'::text);

CREATE UNIQUE INDEX uq_repositories__workspace_id_canonical_remote ON planner_workspace.repositories USING btree (workspace_id, canonical_remote) WHERE (canonical_remote IS NOT NULL);

CREATE UNIQUE INDEX uq_repository_remotes__one_primary ON planner_workspace.repository_remotes USING btree (repository_id) WHERE is_primary;

CREATE TRIGGER tg_api_tokens__immutable BEFORE UPDATE ON planner_access.api_tokens FOR EACH ROW EXECUTE FUNCTION planner_access.tg_keep_issued_binding('name,expires_at,last_used_at,revoked_at,revoked_by,superseded_by');

CREATE TRIGGER tg_api_tokens__kind BEFORE INSERT ON planner_access.api_tokens FOR EACH ROW EXECUTE FUNCTION planner_access.tg_api_tokens__kind();

CREATE TRIGGER tg_api_tokens__notify AFTER INSERT OR UPDATE OF expires_at, revoked_at, superseded_by ON planner_access.api_tokens FOR EACH ROW EXECUTE FUNCTION planner_access.tg_notify_access_changed();

CREATE TRIGGER tg_memberships__notify AFTER INSERT OR DELETE OR UPDATE ON planner_access.memberships FOR EACH ROW EXECUTE FUNCTION planner_access.tg_notify_access_changed();

CREATE TRIGGER tg_memberships__worker_scope BEFORE INSERT OR UPDATE ON planner_access.memberships FOR EACH ROW EXECUTE FUNCTION planner_access.tg_memberships__worker_scope();

CREATE TRIGGER tg_pairing_tokens__immutable BEFORE UPDATE ON planner_access.pairing_tokens FOR EACH ROW EXECUTE FUNCTION planner_access.tg_keep_issued_binding('revoked_at,consumed_at,result_principal_id,result_token_id,result_worker_id');

CREATE TRIGGER tg_pairing_tokens__notify AFTER INSERT OR UPDATE OF revoked_at, consumed_at ON planner_access.pairing_tokens FOR EACH ROW EXECUTE FUNCTION planner_access.tg_notify_access_changed();

CREATE TRIGGER tg_principals__first_password BEFORE UPDATE OF password_hash ON planner_access.principals FOR EACH ROW EXECUTE FUNCTION planner_access.tg_principals__first_password();

CREATE TRIGGER tg_principals__notify AFTER UPDATE OF state, password_hash ON planner_access.principals FOR EACH ROW EXECUTE FUNCTION planner_access.tg_notify_access_changed();

CREATE TRIGGER tg_web_sessions__immutable BEFORE UPDATE ON planner_access.web_sessions FOR EACH ROW EXECUTE FUNCTION planner_access.tg_keep_issued_binding('revoked_at');

CREATE TRIGGER tg_web_sessions__notify AFTER INSERT OR UPDATE OF revoked_at ON planner_access.web_sessions FOR EACH ROW EXECUTE FUNCTION planner_access.tg_notify_access_changed();

CREATE TRIGGER tg_file_versions__immutable BEFORE DELETE OR UPDATE ON planner_artifacts.file_versions FOR EACH ROW EXECUTE FUNCTION planner_artifacts.tg_file_versions__immutable();

CREATE TRIGGER tg_entry_history__append_only BEFORE DELETE OR UPDATE ON planner_config.entry_history FOR EACH ROW EXECUTE FUNCTION planner_config.tg_entry_history__append_only();

CREATE TRIGGER tg_generation__no_delete BEFORE DELETE ON planner_config.generation FOR EACH ROW EXECUTE FUNCTION planner_config.tg_generation__no_delete();

CREATE TRIGGER tg_audit_records__append_only BEFORE DELETE OR UPDATE ON planner_core.audit_records FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();

CREATE TRIGGER tg_consumer_receipts__no_update BEFORE UPDATE ON planner_core.consumer_receipts FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_row_update();

CREATE TRIGGER tg_domain_events__append_only BEFORE DELETE OR UPDATE ON planner_core.domain_events FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();

CREATE TRIGGER tg_scopes__immutable BEFORE UPDATE ON planner_core.scopes FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_update();

CREATE TRIGGER tg_scopes__parent_kind BEFORE INSERT ON planner_core.scopes FOR EACH ROW EXECUTE FUNCTION planner_core.check_scope_parent();

-- Preserve the reference schema's foreign-key creation order. PostgreSQL can report a different
-- constraint first when a write violates several foreign keys on the same relation.
ALTER TABLE ONLY planner_core.scopes
    ADD CONSTRAINT fk_scopes__parent FOREIGN KEY (parent_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_core.workspace_event_counters
    ADD CONSTRAINT fk_workspace_event_counters__scopes FOREIGN KEY (workspace_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_core.domain_events
    ADD CONSTRAINT fk_domain_events__scopes FOREIGN KEY (workspace_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_core.outbox
    ADD CONSTRAINT fk_outbox__domain_events FOREIGN KEY (event_id) REFERENCES planner_core.domain_events(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_core.consumer_receipts
    ADD CONSTRAINT fk_consumer_receipts__domain_events FOREIGN KEY (event_id) REFERENCES planner_core.domain_events(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_core.idempotency_receipts
    ADD CONSTRAINT fk_idempotency_receipts__scopes FOREIGN KEY (workspace_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_core.audit_records
    ADD CONSTRAINT fk_audit_records__scopes FOREIGN KEY (workspace_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_config.entries
    ADD CONSTRAINT fk_entries__scopes FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_config.entry_history
    ADD CONSTRAINT fk_entry_history__scopes FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.principals
    ADD CONSTRAINT fk_principals__created_by FOREIGN KEY (created_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.principal_identities
    ADD CONSTRAINT fk_principal_identities__principals FOREIGN KEY (principal_id) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.api_tokens
    ADD CONSTRAINT fk_api_tokens__assignment_scope FOREIGN KEY (assignment_scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.api_tokens
    ADD CONSTRAINT fk_api_tokens__principals FOREIGN KEY (principal_id) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.api_tokens
    ADD CONSTRAINT fk_api_tokens__created_by FOREIGN KEY (created_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.api_tokens
    ADD CONSTRAINT fk_api_tokens__scopes FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.api_tokens
    ADD CONSTRAINT fk_api_tokens__superseded_by FOREIGN KEY (superseded_by) REFERENCES planner_access.api_tokens(id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE ONLY planner_access.memberships
    ADD CONSTRAINT fk_memberships__scopes FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.memberships
    ADD CONSTRAINT fk_memberships__principals FOREIGN KEY (principal_id) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.memberships
    ADD CONSTRAINT fk_memberships__granted_by FOREIGN KEY (granted_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.web_sessions
    ADD CONSTRAINT web_sessions_principal_id_fkey FOREIGN KEY (principal_id) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.pairing_tokens
    ADD CONSTRAINT pairing_tokens_issuer_id_fkey FOREIGN KEY (issuer_id) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.pairing_tokens
    ADD CONSTRAINT pairing_tokens_issuer_token_id_fkey FOREIGN KEY (issuer_token_id) REFERENCES planner_access.api_tokens(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.pairing_tokens
    ADD CONSTRAINT pairing_tokens_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.pairing_tokens
    ADD CONSTRAINT pairing_tokens_result_principal_id_fkey FOREIGN KEY (result_principal_id) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_access.pairing_tokens
    ADD CONSTRAINT pairing_tokens_result_token_id_fkey FOREIGN KEY (result_token_id) REFERENCES planner_access.api_tokens(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.workspaces
    ADD CONSTRAINT workspaces_id_fkey FOREIGN KEY (id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.projects
    ADD CONSTRAINT projects_id_fkey FOREIGN KEY (id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.projects
    ADD CONSTRAINT fk_projects__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.repositories
    ADD CONSTRAINT fk_repositories__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.repository_remotes
    ADD CONSTRAINT fk_repository_remotes__repositories FOREIGN KEY (workspace_id, repository_id) REFERENCES planner_workspace.repositories(workspace_id, id) ON DELETE CASCADE;

ALTER TABLE ONLY planner_workspace.project_repositories
    ADD CONSTRAINT fk_project_repositories__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.project_repositories
    ADD CONSTRAINT fk_project_repositories__repositories FOREIGN KEY (workspace_id, repository_id) REFERENCES planner_workspace.repositories(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.hosts
    ADD CONSTRAINT hosts_id_fkey FOREIGN KEY (id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.checkout_bindings
    ADD CONSTRAINT fk_checkout_bindings__hosts FOREIGN KEY (host_id) REFERENCES planner_workspace.hosts(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.checkout_bindings
    ADD CONSTRAINT fk_checkout_bindings__repositories FOREIGN KEY (workspace_id, repository_id) REFERENCES planner_workspace.repositories(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.workers
    ADD CONSTRAINT fk_workers__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.workers
    ADD CONSTRAINT fk_workers__hosts FOREIGN KEY (host_id) REFERENCES planner_workspace.hosts(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_workspace.workers
    ADD CONSTRAINT fk_workers__principals FOREIGN KEY (principal_id) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.staged_blobs
    ADD CONSTRAINT fk_staged_blobs__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.staged_blobs
    ADD CONSTRAINT fk_staged_blobs__storage_backends FOREIGN KEY (backend_id) REFERENCES planner_artifacts.storage_backends(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.staged_blobs
    ADD CONSTRAINT fk_staged_blobs__principals FOREIGN KEY (created_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.blobs
    ADD CONSTRAINT fk_blobs__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.blob_locations
    ADD CONSTRAINT fk_blob_locations__blobs FOREIGN KEY (workspace_id, blob_id) REFERENCES planner_artifacts.blobs(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.blob_locations
    ADD CONSTRAINT fk_blob_locations__storage_backends FOREIGN KEY (backend_id) REFERENCES planner_artifacts.storage_backends(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.files
    ADD CONSTRAINT fk_files__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.files
    ADD CONSTRAINT fk_files__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.files
    ADD CONSTRAINT fk_files__principals FOREIGN KEY (created_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.file_versions
    ADD CONSTRAINT fk_file_versions__files FOREIGN KEY (workspace_id, file_id) REFERENCES planner_artifacts.files(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.file_versions
    ADD CONSTRAINT fk_file_versions__blobs FOREIGN KEY (workspace_id, blob_id) REFERENCES planner_artifacts.blobs(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.file_versions
    ADD CONSTRAINT fk_file_versions__principals FOREIGN KEY (created_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.files
    ADD CONSTRAINT fk_files__current_version FOREIGN KEY (workspace_id, id, current_version_id) REFERENCES planner_artifacts.file_versions(workspace_id, file_id, id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE ONLY planner_artifacts.access_grants
    ADD CONSTRAINT fk_access_grants__file_versions FOREIGN KEY (workspace_id, file_version_id) REFERENCES planner_artifacts.file_versions(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_artifacts.access_grants
    ADD CONSTRAINT fk_access_grants__principals FOREIGN KEY (principal_id) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

GRANT USAGE ON SCHEMA planner_access TO planner_app;

GRANT USAGE ON SCHEMA planner_artifacts TO planner_app;

GRANT USAGE ON SCHEMA planner_config TO planner_app;

GRANT USAGE ON SCHEMA planner_core TO planner_app;

GRANT USAGE ON SCHEMA planner_workspace TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_access.api_tokens TO planner_app;

GRANT UPDATE(name) ON TABLE planner_access.api_tokens TO planner_app;

GRANT UPDATE(expires_at) ON TABLE planner_access.api_tokens TO planner_app;

GRANT UPDATE(last_used_at) ON TABLE planner_access.api_tokens TO planner_app;

GRANT UPDATE(revoked_at) ON TABLE planner_access.api_tokens TO planner_app;

GRANT UPDATE(revoked_by) ON TABLE planner_access.api_tokens TO planner_app;

GRANT UPDATE(superseded_by) ON TABLE planner_access.api_tokens TO planner_app;

GRANT SELECT,INSERT,DELETE ON TABLE planner_access.memberships TO planner_app;

GRANT UPDATE(role) ON TABLE planner_access.memberships TO planner_app;

GRANT UPDATE(granted_by) ON TABLE planner_access.memberships TO planner_app;

GRANT UPDATE(granted_at) ON TABLE planner_access.memberships TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_access.pairing_tokens TO planner_app;

GRANT UPDATE(revoked_at) ON TABLE planner_access.pairing_tokens TO planner_app;

GRANT UPDATE(consumed_at) ON TABLE planner_access.pairing_tokens TO planner_app;

GRANT UPDATE(result_principal_id) ON TABLE planner_access.pairing_tokens TO planner_app;

GRANT UPDATE(result_token_id) ON TABLE planner_access.pairing_tokens TO planner_app;

GRANT UPDATE(result_worker_id) ON TABLE planner_access.pairing_tokens TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_access.principal_identities TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_access.principals TO planner_app;

GRANT UPDATE(display_name) ON TABLE planner_access.principals TO planner_app;

GRANT UPDATE(state) ON TABLE planner_access.principals TO planner_app;

GRANT UPDATE(row_version) ON TABLE planner_access.principals TO planner_app;

GRANT UPDATE(updated_at) ON TABLE planner_access.principals TO planner_app;

GRANT UPDATE(password_hash) ON TABLE planner_access.principals TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_access.web_sessions TO planner_app;

GRANT UPDATE(revoked_at) ON TABLE planner_access.web_sessions TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_artifacts.access_grants TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_artifacts.blob_locations TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_artifacts.blobs TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_artifacts.file_versions TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_artifacts.files TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_artifacts.staged_blobs TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_artifacts.storage_backends TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_config.entries TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_config.entry_history TO planner_app;

GRANT SELECT,UPDATE ON TABLE planner_config.generation TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_core.audit_records TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_core.consumer_receipts TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_core.domain_events TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_core.event_streams TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_core.idempotency_receipts TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_core.outbox TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_core.scopes TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_core.workspace_event_counters TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_workspace.checkout_bindings TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_workspace.hosts TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_workspace.project_repositories TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_workspace.projects TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_workspace.repositories TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_workspace.repository_remotes TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_workspace.workers TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_workspace.workspaces TO planner_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA planner_access GRANT SELECT,INSERT ON TABLES TO planner_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA planner_artifacts GRANT SELECT,INSERT ON TABLES TO planner_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA planner_core GRANT SELECT,INSERT ON TABLES TO planner_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA planner_workspace GRANT SELECT,INSERT ON TABLES TO planner_app;


-- Project-scoped checkout bindings and locator uniqueness (ported from baseline remediation)
ALTER TABLE planner_workspace.checkout_bindings ADD COLUMN project_id uuid;
ALTER TABLE planner_workspace.checkout_bindings
    ADD CONSTRAINT fk_checkout_bindings__project
    FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects (workspace_id, id)
    ON DELETE RESTRICT;
DROP INDEX planner_workspace.uq_checkout_bindings__host_id_repository_id_live;
CREATE UNIQUE INDEX uq_checkout_bindings__host_repo_project_live
    ON planner_workspace.checkout_bindings (host_id, repository_id, project_id) NULLS NOT DISTINCT
    WHERE state <> 'removed';
CREATE UNIQUE INDEX uq_checkout_bindings__host_repo_locator_live
    ON planner_workspace.checkout_bindings (host_id, repository_id, md5(local_locator))
    WHERE state <> 'removed';

-- Hot path & keyset pagination indexes for core, workspace, artifacts
CREATE INDEX ix_outbox__claim_due
    ON planner_core.outbox USING btree (destination COLLATE "C", available_at, id)
    WHERE (state = ANY (ARRAY['pending'::text, 'failed'::text]));
CREATE INDEX ix_outbox__dead_id_text
    ON planner_core.outbox USING btree ((id::text))
    WHERE (state = 'dead'::text);
CREATE INDEX ix_workers__live_heartbeat_due
    ON planner_workspace.workers USING btree (COALESCE(last_heartbeat_at, registered_at), id)
    WHERE (state = ANY (ARRAY['online'::text, 'draining'::text]));
CREATE INDEX ix_files__workspace_created_at_id
    ON planner_artifacts.files USING btree (workspace_id, created_at DESC, id DESC);


-- Extensions & Planning schemas, tables, constraints, indexes, triggers, and grants (C03-PLANNER-PLANNING-RESOURCES).
CREATE SCHEMA planner_extensions;

CREATE SCHEMA planner_planning;

CREATE FUNCTION planner_extensions.tg_pack_versions__state_only() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'skm: pack versions are never deleted (retire them)' USING ERRCODE = 'restrict_violation';
    END IF;
    IF (NEW.id, NEW.pack_id, NEW.version, NEW.digest, NEW.manifest, NEW.priority, NEW.origin, NEW.installed_at, NEW.installed_by)
       IS DISTINCT FROM
       (OLD.id, OLD.pack_id, OLD.version, OLD.digest, OLD.manifest, OLD.priority, OLD.origin, OLD.installed_at, OLD.installed_by) THEN
        RAISE EXCEPTION 'skm: only state of a pack version may change' USING ERRCODE = 'restrict_violation';
    END IF;
    IF NOT (OLD.state = 'active' AND NEW.state = 'retired') AND OLD.state <> NEW.state THEN
        RAISE EXCEPTION 'skm: pack version state % -> % is not allowed', OLD.state, NEW.state USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE FUNCTION planner_planning.tg_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'planner_planning.%: rows are immutable (published revision content)', TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END;
$$;

CREATE FUNCTION planner_planning.tg_material_has_pin() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.kind = 'file_version' AND NOT EXISTS (
        SELECT 1 FROM planner_planning.revision_file_bindings b
        WHERE b.revision_id = NEW.revision_id AND b.material_id = NEW.material_id) THEN
        RAISE EXCEPTION 'material % of revision % has no file version pin', NEW.material_id, NEW.revision_id
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    RETURN NULL;
END;
$$;

CREATE FUNCTION planner_planning.tg_member_kind_matches_identity() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM planner_planning.plan_entity_identities i
                   WHERE i.plan_id = NEW.plan_id AND i.entity_id = NEW.entity_id AND i.entity_kind = NEW.entity_kind) THEN
        RAISE EXCEPTION 'entity % changes kind to %', NEW.entity_id, NEW.entity_kind USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TABLE planner_extensions.pack_versions (
    id uuid NOT NULL,
    pack_id uuid NOT NULL,
    version text NOT NULL,
    version_major integer NOT NULL,
    version_minor integer NOT NULL,
    version_patch integer NOT NULL,
    prerelease text,
    digest text NOT NULL,
    manifest jsonb NOT NULL,
    priority integer NOT NULL,
    state text DEFAULT 'active'::text NOT NULL,
    origin text NOT NULL,
    installed_at timestamp with time zone NOT NULL,
    installed_by uuid NOT NULL,
    CONSTRAINT ck_pack_versions__digest CHECK ((digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_pack_versions__origin CHECK (((origin = ANY (ARRAY['builtin'::text, 'runtime_catalog_snapshot'::text])) OR (origin ~ '^(path|archive):.{1,200}$'::text))),
    CONSTRAINT ck_pack_versions__priority CHECK (((priority >= '-1000'::integer) AND (priority <= 1000))),
    CONSTRAINT ck_pack_versions__state CHECK ((state = ANY (ARRAY['active'::text, 'retired'::text]))),
    CONSTRAINT ck_pack_versions__version CHECK ((version ~ '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$'::text)),
    CONSTRAINT ck_pack_versions__version_parts CHECK (((version_major >= 0) AND (version_minor >= 0) AND (version_patch >= 0) AND (version = (((((version_major || '.'::text) || version_minor) || '.'::text) || version_patch) || COALESCE(('-'::text || prerelease), ''::text)))))
);

CREATE TABLE planner_extensions.packs (
    id uuid NOT NULL,
    slug text NOT NULL,
    title text NOT NULL,
    publisher text NOT NULL,
    trust text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_packs__publisher CHECK ((publisher ~ '^[a-z0-9][a-z0-9.-]{0,62}$'::text)),
    CONSTRAINT ck_packs__slug CHECK ((slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'::text)),
    CONSTRAINT ck_packs__title CHECK (((char_length(title) >= 1) AND (char_length(title) <= 120))),
    CONSTRAINT ck_packs__trust CHECK ((trust = ANY (ARRAY['builtin'::text, 'operator'::text, 'third_party'::text])))
);

CREATE TABLE planner_extensions.resource_files (
    resource_version_id uuid NOT NULL,
    path text NOT NULL,
    size_bytes integer NOT NULL,
    digest text NOT NULL,
    media_type text NOT NULL,
    content bytea NOT NULL,
    CONSTRAINT ck_resource_files__digest CHECK ((digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_resource_files__media_type CHECK (((char_length(media_type) >= 1) AND (char_length(media_type) <= 100))),
    CONSTRAINT ck_resource_files__path CHECK (((path !~ '^/'::text) AND (path !~ '(^|/)\.\.(/|$)'::text) AND (path !~ '\\'::text) AND ((char_length(path) >= 1) AND (char_length(path) <= 300)))),
    CONSTRAINT ck_resource_files__size CHECK ((((size_bytes >= 0) AND (size_bytes <= 1048576)) AND (size_bytes = octet_length(content))))
);

CREATE TABLE planner_extensions.resource_quarantine (
    id uuid NOT NULL,
    resource_version_id uuid NOT NULL,
    reason_kind text NOT NULL,
    reasons jsonb NOT NULL,
    report jsonb,
    created_by uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    released_by uuid,
    released_at timestamp with time zone,
    release_reason text,
    CONSTRAINT ck_resource_quarantine__reason_kind CHECK ((reason_kind = ANY (ARRAY['compat'::text, 'manual'::text]))),
    CONSTRAINT ck_resource_quarantine__reasons CHECK (((jsonb_typeof(reasons) = 'array'::text) AND (jsonb_array_length(reasons) >= 1))),
    CONSTRAINT ck_resource_quarantine__release_reason CHECK (((release_reason IS NULL) OR ((char_length(release_reason) >= 1) AND (char_length(release_reason) <= 1000)))),
    CONSTRAINT ck_resource_quarantine__released CHECK ((((released_at IS NULL) = (released_by IS NULL)) AND ((released_at IS NULL) = (release_reason IS NULL))))
);

CREATE TABLE planner_extensions.resource_versions (
    id uuid NOT NULL,
    resource_id uuid NOT NULL,
    pack_version_id uuid NOT NULL,
    version text NOT NULL,
    digest text NOT NULL,
    manifest jsonb NOT NULL,
    tokens_estimate integer NOT NULL,
    compat_verdict text NOT NULL,
    compat_report jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_resource_versions__compat_verdict CHECK ((compat_verdict = ANY (ARRAY['clean'::text, 'quarantine'::text]))),
    CONSTRAINT ck_resource_versions__digest CHECK ((digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_resource_versions__tokens CHECK ((tokens_estimate >= 0)),
    CONSTRAINT ck_resource_versions__version CHECK ((version ~ '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$'::text))
);

CREATE TABLE planner_extensions.resources (
    id uuid NOT NULL,
    kind text NOT NULL,
    key text NOT NULL,
    first_pack_id uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_resources__key CHECK ((((kind = 'prompt_block'::text) AND (key ~ '^[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9_-]*$'::text)) OR ((kind <> 'prompt_block'::text) AND (key ~ '^[a-z0-9][a-z0-9-]{1,80}$'::text)))),
    CONSTRAINT ck_resources__kind CHECK ((kind = ANY (ARRAY['skill'::text, 'steering'::text, 'agent_profile'::text, 'workflow'::text, 'plan_template'::text, 'prompt_block'::text, 'integration_bundle'::text, 'runtime_catalog'::text, 'model_guideline'::text])))
);

CREATE TABLE planner_planning.acceptance_criteria (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    criterion_id uuid NOT NULL,
    entity_kind text DEFAULT 'criterion'::text NOT NULL,
    owner_entity_id uuid NOT NULL,
    owner_kind text NOT NULL,
    "position" integer NOT NULL,
    statement text NOT NULL,
    verification_mode text NOT NULL,
    CONSTRAINT ck_acceptance_criteria__entity_kind_valid CHECK ((entity_kind = 'criterion'::text)),
    CONSTRAINT ck_acceptance_criteria__owner_kind_valid CHECK ((owner_kind = ANY (ARRAY['item'::text, 'unit'::text]))),
    CONSTRAINT ck_acceptance_criteria__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_acceptance_criteria__verification_mode_valid CHECK ((verification_mode = ANY (ARRAY['check'::text, 'review'::text, 'manual'::text])))
);

CREATE TABLE planner_planning.artifact_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    item_id uuid NOT NULL,
    "position" integer NOT NULL,
    artifact_key text,
    role text NOT NULL,
    mount_name text NOT NULL,
    path text NOT NULL,
    note text,
    CONSTRAINT ck_artifact_specs__artifact_key_valid CHECK ((artifact_key ~ '^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$'::text)),
    CONSTRAINT ck_artifact_specs__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_artifact_specs__role_valid CHECK ((role = ANY (ARRAY['input'::text, 'output'::text])))
);

CREATE TABLE planner_planning.batch_members (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    phase_id uuid NOT NULL,
    batch_key text NOT NULL,
    item_id uuid NOT NULL,
    "position" integer NOT NULL,
    CONSTRAINT ck_batch_members__position_valid CHECK (("position" >= 0))
);

CREATE TABLE planner_planning.batch_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    phase_id uuid NOT NULL,
    batch_key text NOT NULL,
    "position" integer NOT NULL,
    mode text NOT NULL,
    note text,
    CONSTRAINT ck_batch_specs__batch_key_valid CHECK ((batch_key ~ '^B[0-9A-Za-z-]+$'::text)),
    CONSTRAINT ck_batch_specs__mode_valid CHECK ((mode = ANY (ARRAY['recommended'::text, 'required'::text]))),
    CONSTRAINT ck_batch_specs__position_valid CHECK (("position" >= 0))
);

CREATE TABLE planner_planning.check_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    check_id uuid NOT NULL,
    entity_kind text DEFAULT 'check'::text NOT NULL,
    owner_entity_id uuid NOT NULL,
    owner_kind text NOT NULL,
    local_key text NOT NULL,
    "position" integer NOT NULL,
    title text,
    kind text NOT NULL,
    category text NOT NULL,
    required boolean NOT NULL,
    rerun_after_integration boolean DEFAULT false NOT NULL,
    definition jsonb NOT NULL,
    evidence_policy jsonb,
    CONSTRAINT ck_check_specs__category_valid CHECK ((category = ANY (ARRAY['acceptance'::text, 'impact'::text, 'live'::text]))),
    CONSTRAINT ck_check_specs__entity_kind_valid CHECK ((entity_kind = 'check'::text)),
    CONSTRAINT ck_check_specs__kind_valid CHECK ((kind = ANY (ARRAY['command'::text, 'shell'::text, 'manual'::text, 'external'::text]))),
    CONSTRAINT ck_check_specs__local_key_valid CHECK ((local_key ~ '^V[0-9]+$'::text)),
    CONSTRAINT ck_check_specs__owner_kind_valid CHECK ((owner_kind = ANY (ARRAY['phase'::text, 'item'::text]))),
    CONSTRAINT ck_check_specs__position_valid CHECK (("position" >= 0))
);

CREATE TABLE planner_planning.criterion_check_bindings (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    criterion_id uuid NOT NULL,
    check_id uuid NOT NULL
);

CREATE TABLE planner_planning.decision_bindings (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    decision_id uuid NOT NULL,
    entity_id uuid NOT NULL,
    binding_kind text NOT NULL,
    CONSTRAINT ck_decision_bindings__binding_kind_valid CHECK ((binding_kind = ANY (ARRAY['applies_to'::text, 'cited_by'::text])))
);

CREATE TABLE planner_planning.decision_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    decision_id uuid NOT NULL,
    entity_kind text DEFAULT 'decision'::text NOT NULL,
    "position" integer NOT NULL,
    title text NOT NULL,
    state text NOT NULL,
    source_date date,
    question text,
    options jsonb DEFAULT '[]'::jsonb NOT NULL,
    context_md text,
    decision text,
    rationale text,
    consequences jsonb DEFAULT '[]'::jsonb NOT NULL,
    is_global boolean DEFAULT false NOT NULL,
    evidence jsonb DEFAULT '[]'::jsonb NOT NULL,
    origin_kind text,
    origin_ref text,
    answered_by text,
    sections jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT ck_decision_specs__answered_by_valid CHECK ((answered_by = ANY (ARRAY['owner'::text, 'agent'::text]))),
    CONSTRAINT ck_decision_specs__entity_kind_valid CHECK ((entity_kind = 'decision'::text)),
    CONSTRAINT ck_decision_specs__fields CHECK ((((state <> 'open'::text) OR (question IS NOT NULL)) AND ((state <> ALL (ARRAY['proposed'::text, 'accepted'::text])) OR ((decision IS NOT NULL) AND (rationale IS NOT NULL))))),
    CONSTRAINT ck_decision_specs__origin_kind_valid CHECK ((origin_kind = ANY (ARRAY['owner'::text, 'agent'::text, 'advice'::text, 'panel'::text, 'import'::text]))),
    CONSTRAINT ck_decision_specs__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_decision_specs__state_valid CHECK ((state = ANY (ARRAY['open'::text, 'proposed'::text, 'accepted'::text, 'rejected'::text, 'superseded'::text])))
);

CREATE TABLE planner_planning.decision_supersessions (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    decision_id uuid NOT NULL,
    superseded_decision_id uuid NOT NULL,
    CONSTRAINT ck_decision_supersessions__no_self CHECK ((decision_id <> superseded_decision_id))
);

CREATE TABLE planner_planning.dependency_edges (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    dependent_entity_id uuid NOT NULL,
    prerequisite_entity_id uuid NOT NULL,
    dependency_kind text NOT NULL,
    implicit boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_dependency_edges__dependency_kind_valid CHECK ((dependency_kind = ANY (ARRAY['phase_depends_on'::text, 'item_depends_on'::text, 'unit_depends_on'::text]))),
    CONSTRAINT ck_dependency_edges__implicit CHECK (((NOT implicit) OR (dependency_kind = 'phase_depends_on'::text))),
    CONSTRAINT ck_dependency_edges__no_self CHECK ((dependent_entity_id <> prerequisite_entity_id))
);

CREATE TABLE planner_planning.entity_check_bindings (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    entity_id uuid NOT NULL,
    check_id uuid NOT NULL,
    binding_role text DEFAULT 'gate'::text NOT NULL,
    CONSTRAINT ck_entity_check_bindings__binding_role_valid CHECK ((binding_role = ANY (ARRAY['gate'::text, 'advisory'::text])))
);

CREATE TABLE planner_planning.entity_path_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    entity_id uuid NOT NULL,
    role text NOT NULL,
    "position" integer NOT NULL,
    mount_name text NOT NULL,
    pattern text NOT NULL,
    change text,
    note text,
    CONSTRAINT ck_entity_path_specs__change CHECK (((role = 'change_hint'::text) = (change IS NOT NULL))),
    CONSTRAINT ck_entity_path_specs__change_valid CHECK ((change = ANY (ARRAY['create'::text, 'modify'::text, 'delete'::text, 'any'::text]))),
    CONSTRAINT ck_entity_path_specs__mount_name_valid CHECK ((mount_name ~ '^[a-z0-9][a-z0-9-]{0,62}$'::text)),
    CONSTRAINT ck_entity_path_specs__pattern_valid CHECK (((pattern !~ '^(/|~|[A-Za-z]:)'::text) AND (pattern !~ '(^|/)\.\.(/|$)'::text))),
    CONSTRAINT ck_entity_path_specs__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_entity_path_specs__role_valid CHECK ((role = ANY (ARRAY['change_hint'::text, 'declared_write_scope'::text, 'output'::text])))
);

CREATE TABLE planner_planning.entity_read_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    entity_id uuid NOT NULL,
    purpose text NOT NULL,
    "position" integer NOT NULL,
    target_kind text NOT NULL,
    mount_name text,
    path text,
    section text,
    material_id uuid,
    material_section text,
    target_entity_id uuid,
    artifact_key text,
    external_url text,
    required boolean NOT NULL,
    why text NOT NULL,
    CONSTRAINT ck_entity_read_specs__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_entity_read_specs__purpose_valid CHECK ((purpose = ANY (ARRAY['read'::text, 'example'::text, 'supporting'::text]))),
    CONSTRAINT ck_entity_read_specs__target CHECK ((((target_kind = 'repository_path'::text) AND (mount_name IS NOT NULL) AND (path IS NOT NULL) AND (material_id IS NULL) AND (target_entity_id IS NULL) AND (artifact_key IS NULL) AND (external_url IS NULL)) OR ((target_kind = 'material'::text) AND (material_id IS NOT NULL) AND (mount_name IS NULL) AND (path IS NULL) AND (target_entity_id IS NULL) AND (artifact_key IS NULL) AND (external_url IS NULL)) OR ((target_kind = 'plan_entity'::text) AND (target_entity_id IS NOT NULL) AND (mount_name IS NULL) AND (path IS NULL) AND (material_id IS NULL) AND (artifact_key IS NULL) AND (external_url IS NULL)) OR ((target_kind = 'artifact'::text) AND (artifact_key IS NOT NULL) AND (mount_name IS NULL) AND (path IS NULL) AND (material_id IS NULL) AND (target_entity_id IS NULL) AND (external_url IS NULL)) OR ((target_kind = 'external_source'::text) AND (external_url IS NOT NULL) AND (mount_name IS NULL) AND (path IS NULL) AND (material_id IS NULL) AND (target_entity_id IS NULL) AND (artifact_key IS NULL)))),
    CONSTRAINT ck_entity_read_specs__target_kind_valid CHECK ((target_kind = ANY (ARRAY['repository_path'::text, 'material'::text, 'plan_entity'::text, 'artifact'::text, 'external_source'::text])))
);

CREATE TABLE planner_planning.entity_relations (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    source_entity_id uuid NOT NULL,
    target_entity_id uuid NOT NULL,
    relation text NOT NULL,
    "position" integer NOT NULL,
    note text,
    CONSTRAINT ck_entity_relations__no_self CHECK ((source_entity_id <> target_entity_id)),
    CONSTRAINT ck_entity_relations__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_entity_relations__relation_valid CHECK ((relation = ANY (ARRAY['informs'::text, 'consumes'::text, 'conflicts'::text, 'follows_up'::text, 'supersedes'::text])))
);

CREATE TABLE planner_planning.entity_requirement_links (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    entity_id uuid NOT NULL,
    requirement_id uuid NOT NULL,
    relation text NOT NULL,
    CONSTRAINT ck_entity_requirement_links__relation_valid CHECK ((relation = ANY (ARRAY['implements'::text, 'verifies'::text, 'owns'::text])))
);

CREATE TABLE planner_planning.entity_skill_requirements (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    entity_id uuid NOT NULL,
    resource_key text NOT NULL,
    version_constraint text,
    "position" integer NOT NULL,
    CONSTRAINT ck_entity_skill_requirements__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_entity_skill_requirements__resource_key_valid CHECK ((resource_key ~ '^[a-z][a-z0-9-]*(?:(?::|/)[a-z][a-z0-9-]*)?$'::text))
);

CREATE TABLE planner_planning.item_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    item_id uuid NOT NULL,
    entity_kind text DEFAULT 'item'::text NOT NULL,
    phase_id uuid NOT NULL,
    "position" integer NOT NULL,
    title text NOT NULL,
    summary text NOT NULL,
    why text NOT NULL,
    work_kind text DEFAULT 'code'::text NOT NULL,
    unit_strategy text DEFAULT 'dag'::text NOT NULL,
    authority_kind text DEFAULT 'routine'::text NOT NULL,
    authority_gate text,
    authority_label text,
    authority_scope text,
    research_need text DEFAULT 'none'::text NOT NULL,
    research_question text,
    route jsonb,
    scope jsonb,
    rules jsonb DEFAULT '[]'::jsonb NOT NULL,
    guidance_md text,
    deliverables jsonb DEFAULT '[]'::jsonb NOT NULL,
    sections jsonb DEFAULT '[]'::jsonb NOT NULL,
    work_policy jsonb,
    CONSTRAINT ck_item_specs__authority_gate_valid CHECK ((authority_gate ~ '^[A-Z0-9][A-Z0-9._-]*$'::text)),
    CONSTRAINT ck_item_specs__authority_kind_valid CHECK ((authority_kind = ANY (ARRAY['routine'::text, 'owner_gate'::text, 'external_gate'::text]))),
    CONSTRAINT ck_item_specs__entity_kind_valid CHECK ((entity_kind = 'item'::text)),
    CONSTRAINT ck_item_specs__gate CHECK ((((authority_kind = 'routine'::text) AND (authority_gate IS NULL) AND (authority_label IS NULL) AND (authority_scope IS NULL)) OR ((authority_kind <> 'routine'::text) AND (authority_scope IS NOT NULL) AND ((authority_gate IS NULL) <> (authority_label IS NULL))))),
    CONSTRAINT ck_item_specs__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_item_specs__research_need_valid CHECK ((research_need = ANY (ARRAY['none'::text, 'optional'::text, 'required'::text]))),
    CONSTRAINT ck_item_specs__unit_strategy_valid CHECK ((unit_strategy = ANY (ARRAY['dag'::text, 'sequential'::text]))),
    CONSTRAINT ck_item_specs__work_kind_valid CHECK ((work_kind = ANY (ARRAY['code'::text, 'docs'::text, 'research'::text, 'config'::text, 'test'::text, 'review'::text, 'ops'::text]))),
    CONSTRAINT ck_item_specs__work_policy CHECK (((work_policy IS NULL) OR ((jsonb_typeof(work_policy) = 'object'::text) AND (octet_length((work_policy)::text) <= 4096))))
);

CREATE TABLE planner_planning.material_bindings (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    material_id uuid NOT NULL,
    entity_id uuid NOT NULL
);

CREATE TABLE planner_planning.material_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    material_id uuid NOT NULL,
    entity_kind text DEFAULT 'material'::text NOT NULL,
    "position" integer NOT NULL,
    title text NOT NULL,
    kind text NOT NULL,
    role text NOT NULL,
    required_for text[] DEFAULT '{}'::text[] NOT NULL,
    freshness_policy text DEFAULT 'pinned'::text NOT NULL,
    freshness_max_age_s integer,
    why text,
    is_global boolean DEFAULT false NOT NULL,
    mount_name text,
    path text,
    external_url text,
    retrieved_at timestamp with time zone,
    content_digest text,
    selector jsonb,
    CONSTRAINT ck_material_specs__content_digest_valid CHECK ((content_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_material_specs__entity_kind_valid CHECK ((entity_kind = 'material'::text)),
    CONSTRAINT ck_material_specs__freshness_kind CHECK (((kind = 'file_version'::text) OR ((kind = 'repository_path'::text) AND (freshness_policy = 'pinned'::text)) OR ((kind = 'external_source'::text) AND (freshness_policy = ANY (ARRAY['pinned'::text, 'must_refresh'::text]))))),
    CONSTRAINT ck_material_specs__freshness_max_age_s_valid CHECK (((freshness_max_age_s >= 60) AND (freshness_max_age_s <= 31536000))),
    CONSTRAINT ck_material_specs__freshness_policy_valid CHECK ((freshness_policy = ANY (ARRAY['pinned'::text, 'latest_at_publish'::text, 'must_refresh'::text]))),
    CONSTRAINT ck_material_specs__kind_valid CHECK ((kind = ANY (ARRAY['file_version'::text, 'repository_path'::text, 'external_source'::text]))),
    CONSTRAINT ck_material_specs__max_age CHECK (((freshness_policy = 'must_refresh'::text) = (freshness_max_age_s IS NOT NULL))),
    CONSTRAINT ck_material_specs__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_material_specs__required_for CHECK ((required_for <@ ARRAY['execution'::text, 'review'::text, 'acceptance'::text])),
    CONSTRAINT ck_material_specs__role_valid CHECK ((role = ANY (ARRAY['input'::text, 'reference'::text]))),
    CONSTRAINT ck_material_specs__target CHECK ((((kind = 'file_version'::text) AND (mount_name IS NULL) AND (path IS NULL) AND (external_url IS NULL)) OR ((kind = 'repository_path'::text) AND (mount_name IS NOT NULL) AND (path IS NOT NULL) AND (external_url IS NULL)) OR ((kind = 'external_source'::text) AND (mount_name IS NULL) AND (path IS NULL) AND (external_url IS NOT NULL))))
);

CREATE TABLE planner_planning.phase_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    phase_id uuid NOT NULL,
    entity_kind text DEFAULT 'phase'::text NOT NULL,
    "position" integer NOT NULL,
    title text NOT NULL,
    goal text NOT NULL,
    context_md text,
    design_state text NOT NULL,
    strategy text DEFAULT 'dag'::text NOT NULL,
    depends_on_declared boolean NOT NULL,
    contract jsonb DEFAULT '{}'::jsonb NOT NULL,
    scope jsonb,
    pitfalls jsonb DEFAULT '[]'::jsonb NOT NULL,
    deliverables jsonb DEFAULT '[]'::jsonb NOT NULL,
    assurance jsonb,
    sections jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT ck_phase_specs__design_state_valid CHECK ((design_state = ANY (ARRAY['skeleton'::text, 'detailed'::text]))),
    CONSTRAINT ck_phase_specs__entity_kind_valid CHECK ((entity_kind = 'phase'::text)),
    CONSTRAINT ck_phase_specs__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_phase_specs__strategy_valid CHECK ((strategy = ANY (ARRAY['dag'::text, 'sequential'::text])))
);

CREATE TABLE planner_planning.plan_aliases (
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    alias text NOT NULL,
    alias_kind text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_plan_aliases__alias CHECK (((length(alias) >= 1) AND (length(alias) <= 200))),
    CONSTRAINT ck_plan_aliases__alias_kind CHECK ((alias_kind = ANY (ARRAY['short'::text, 'system'::text, 'legacy'::text, 'external'::text]))),
    CONSTRAINT ck_plan_aliases__short CHECK (((alias_kind <> 'short'::text) OR ((alias ~ '^[A-Z]{2,8}[1-9][0-9]*$'::text) AND (alias !~ '^AC[0-9]'::text)))),
    CONSTRAINT ck_plan_aliases__system CHECK (((alias_kind <> 'system'::text) OR (alias = 'review-requests'::text)))
);

CREATE TABLE planner_planning.plan_design_brief_rag_bindings (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    design_brief_id uuid NOT NULL,
    file_version_id uuid NOT NULL
);

CREATE TABLE planner_planning.plan_design_brief_research_references (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    design_brief_id uuid NOT NULL,
    reference text NOT NULL,
    content_digest text NOT NULL,
    CONSTRAINT ck_design_brief_research__digest CHECK ((content_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_design_brief_research__reference CHECK ((((char_length(reference) >= 1) AND (char_length(reference) <= 1000)) AND (btrim(reference) <> ''::text)))
);

CREATE TABLE planner_planning.plan_design_briefs (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    goal text NOT NULL,
    context_md text,
    constraints text[] DEFAULT '{}'::text[] NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_plan_design_briefs__goal CHECK ((((char_length(goal) >= 1) AND (char_length(goal) <= 20000)) AND (btrim(goal) <> ''::text)))
);

CREATE TABLE planner_planning.plan_drafts (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    id uuid NOT NULL,
    base_revision_id uuid,
    edit_version bigint DEFAULT 1 NOT NULL,
    schema_version integer DEFAULT 1 NOT NULL,
    document jsonb NOT NULL,
    state text DEFAULT 'open'::text NOT NULL,
    published_revision_id uuid,
    created_by uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_by uuid NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    closed_at timestamp with time zone,
    CONSTRAINT ck_plan_drafts__closed CHECK (((state = 'open'::text) = (closed_at IS NULL))),
    CONSTRAINT ck_plan_drafts__edit_version_valid CHECK ((edit_version >= 1)),
    CONSTRAINT ck_plan_drafts__published CHECK (((state = 'published'::text) = (published_revision_id IS NOT NULL))),
    CONSTRAINT ck_plan_drafts__size CHECK ((octet_length((document)::text) <= 16777216)),
    CONSTRAINT ck_plan_drafts__state CHECK ((state = ANY (ARRAY['open'::text, 'published'::text, 'abandoned'::text])))
);

CREATE TABLE planner_planning.plan_entity_identities (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    entity_id uuid NOT NULL,
    entity_kind text NOT NULL,
    first_revision_id uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_plan_entity_identities__entity_kind CHECK ((entity_kind = ANY (ARRAY['phase'::text, 'item'::text, 'unit'::text, 'requirement'::text, 'criterion'::text, 'check'::text, 'decision'::text, 'material'::text])))
);

CREATE TABLE planner_planning.plan_relations (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    "position" integer NOT NULL,
    kind text NOT NULL,
    target_plan_id uuid,
    target_ref text NOT NULL,
    note text,
    CONSTRAINT ck_plan_relations__kind_valid CHECK ((kind = ANY (ARRAY['predecessor'::text, 'supersedes'::text, 'related'::text]))),
    CONSTRAINT ck_plan_relations__no_self CHECK (((target_plan_id IS NULL) OR (target_plan_id <> plan_id))),
    CONSTRAINT ck_plan_relations__position_valid CHECK (("position" >= 0))
);

CREATE TABLE planner_planning.plan_revisions (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    id uuid NOT NULL,
    revision_no integer NOT NULL,
    parent_revision_id uuid,
    schema_version integer NOT NULL,
    content_digest text NOT NULL,
    canonicalization_version integer DEFAULT 1 NOT NULL,
    compiler_version integer DEFAULT 1 NOT NULL,
    published_by uuid NOT NULL,
    published_at timestamp with time zone NOT NULL,
    change_reason text NOT NULL,
    origin text DEFAULT 'draft'::text NOT NULL,
    restored_from_revision_id uuid,
    CONSTRAINT ck_plan_revisions__change_reason_valid CHECK (((length(change_reason) >= 1) AND (length(change_reason) <= 2000))),
    CONSTRAINT ck_plan_revisions__content_digest_valid CHECK ((content_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_plan_revisions__origin CHECK ((origin = ANY (ARRAY['draft'::text, 'restore'::text, 'import'::text, 'system'::text]))),
    CONSTRAINT ck_plan_revisions__parent CHECK (((revision_no = 1) = (parent_revision_id IS NULL))),
    CONSTRAINT ck_plan_revisions__restored_from CHECK ((((origin = 'restore'::text) = (restored_from_revision_id IS NOT NULL)) AND ((restored_from_revision_id IS NULL) OR ((restored_from_revision_id <> id) AND (parent_revision_id IS NOT NULL))))),
    CONSTRAINT ck_plan_revisions__revision_no_valid CHECK ((revision_no >= 1)),
    CONSTRAINT ck_plan_revisions__schema_version_valid CHECK ((schema_version >= 1))
);

CREATE TABLE planner_planning.plans (
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    id uuid NOT NULL,
    title text NOT NULL,
    lifecycle_state text DEFAULT 'active'::text NOT NULL,
    purpose text DEFAULT 'standard'::text NOT NULL,
    current_revision_id uuid,
    next_revision_no integer DEFAULT 1 NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    archived_at timestamp with time zone,
    CONSTRAINT ck_plans__archived_at CHECK (((lifecycle_state = 'archived'::text) = (archived_at IS NOT NULL))),
    CONSTRAINT ck_plans__lifecycle_state CHECK ((lifecycle_state = ANY (ARRAY['active'::text, 'archived'::text]))),
    CONSTRAINT ck_plans__next_revision_no CHECK ((next_revision_no >= 1)),
    CONSTRAINT ck_plans__purpose CHECK ((purpose = ANY (ARRAY['standard'::text, 'review_requests'::text]))),
    CONSTRAINT ck_plans__title_valid CHECK (((length(title) >= 1) AND (length(title) <= 300)))
);

CREATE TABLE planner_planning.project_plan_counters (
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    next_plan_no integer DEFAULT 1 NOT NULL,
    CONSTRAINT ck_project_plan_counters__next_plan_no_valid CHECK ((next_plan_no >= 1))
);

CREATE TABLE planner_planning.requirement_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    requirement_id uuid NOT NULL,
    entity_kind text DEFAULT 'requirement'::text NOT NULL,
    "position" integer NOT NULL,
    statement text NOT NULL,
    priority text NOT NULL,
    source_kind text NOT NULL,
    source_ref text,
    CONSTRAINT ck_requirement_specs__entity_kind_valid CHECK ((entity_kind = 'requirement'::text)),
    CONSTRAINT ck_requirement_specs__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_requirement_specs__priority_valid CHECK ((priority = ANY (ARRAY['must'::text, 'should'::text, 'could'::text]))),
    CONSTRAINT ck_requirement_specs__source_kind_valid CHECK ((source_kind = ANY (ARRAY['brief_message'::text, 'owner'::text, 'derived'::text, 'external'::text])))
);

CREATE TABLE planner_planning.review_requirements (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    owner_entity_id uuid NOT NULL,
    owner_kind text DEFAULT 'item'::text NOT NULL,
    mode text NOT NULL,
    profile_key text,
    independence text,
    reviewer jsonb,
    max_rounds integer,
    covers jsonb DEFAULT '[]'::jsonb NOT NULL,
    required_evidence text[] DEFAULT '{}'::text[] NOT NULL,
    reason text,
    waived_by text,
    CONSTRAINT ck_review_requirements__independence_valid CHECK ((independence = ANY (ARRAY['separate_session'::text, 'separate_runtime'::text, 'human'::text]))),
    CONSTRAINT ck_review_requirements__max_rounds_valid CHECK (((max_rounds >= 1) AND (max_rounds <= 10))),
    CONSTRAINT ck_review_requirements__mode CHECK ((((mode = 'required'::text) AND (reason IS NULL) AND (waived_by IS NULL)) OR ((mode = 'self'::text) AND (reason IS NOT NULL) AND (waived_by IS NULL)) OR ((mode = 'waived'::text) AND (reason IS NOT NULL) AND (waived_by IS NOT NULL)))),
    CONSTRAINT ck_review_requirements__mode_valid CHECK ((mode = ANY (ARRAY['required'::text, 'self'::text, 'waived'::text]))),
    CONSTRAINT ck_review_requirements__owner_kind_valid CHECK ((owner_kind = 'item'::text))
);

CREATE TABLE planner_planning.revision_file_bindings (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    material_id uuid NOT NULL,
    file_version_id uuid NOT NULL,
    role text NOT NULL,
    selector jsonb,
    CONSTRAINT ck_revision_file_bindings__role_valid CHECK ((role = ANY (ARRAY['input'::text, 'reference'::text])))
);

CREATE TABLE planner_planning.revision_members (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    entity_id uuid NOT NULL,
    entity_kind text NOT NULL,
    display_key text NOT NULL,
    "position" integer NOT NULL,
    CONSTRAINT ck_revision_members__display_key_valid CHECK (((length(display_key) >= 1) AND (length(display_key) <= 200))),
    CONSTRAINT ck_revision_members__entity_kind CHECK ((entity_kind = ANY (ARRAY['phase'::text, 'item'::text, 'unit'::text, 'requirement'::text, 'criterion'::text, 'check'::text, 'decision'::text, 'material'::text]))),
    CONSTRAINT ck_revision_members__position_valid CHECK (("position" >= 0))
);

CREATE TABLE planner_planning.revision_payloads (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    document jsonb NOT NULL,
    document_digest text NOT NULL,
    CONSTRAINT ck_revision_payloads__document_digest_valid CHECK ((document_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_revision_payloads__size CHECK ((octet_length((document)::text) <= 16777216))
);

CREATE TABLE planner_planning.revision_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    title text NOT NULL,
    goal text NOT NULL,
    context_md text,
    non_goals jsonb DEFAULT '[]'::jsonb NOT NULL,
    rules jsonb DEFAULT '[]'::jsonb NOT NULL,
    design_brief_id uuid,
    brief jsonb,
    execution_constraints jsonb DEFAULT '{}'::jsonb NOT NULL,
    sections jsonb DEFAULT '[]'::jsonb NOT NULL,
    extensions jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT ck_revision_specs__arrays CHECK (((jsonb_typeof(non_goals) = 'array'::text) AND (jsonb_typeof(rules) = 'array'::text) AND (jsonb_typeof(sections) = 'array'::text) AND (jsonb_typeof(extensions) = 'object'::text) AND (jsonb_typeof(execution_constraints) = 'object'::text)))
);

CREATE TABLE planner_planning.unit_specs (
    workspace_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    unit_id uuid NOT NULL,
    entity_kind text DEFAULT 'unit'::text NOT NULL,
    item_id uuid NOT NULL,
    parent_unit_id uuid,
    "position" integer NOT NULL,
    local_key text NOT NULL,
    title text NOT NULL,
    goal text NOT NULL,
    unit_kind text DEFAULT 'implementation'::text NOT NULL,
    work_kind text,
    mode text DEFAULT 'either'::text NOT NULL,
    route jsonb,
    instructions_md text,
    command jsonb,
    sections jsonb DEFAULT '[]'::jsonb NOT NULL,
    work_policy jsonb,
    CONSTRAINT ck_unit_specs__command CHECK (((unit_kind = 'command'::text) = (command IS NOT NULL))),
    CONSTRAINT ck_unit_specs__entity_kind_valid CHECK ((entity_kind = 'unit'::text)),
    CONSTRAINT ck_unit_specs__invariant_valid CHECK ((unit_kind = ANY (ARRAY['preparation'::text, 'implementation'::text, 'review'::text, 'verification'::text, 'integration'::text, 'command'::text]))),
    CONSTRAINT ck_unit_specs__local_key_valid CHECK ((local_key ~ '^U[0-9]+$'::text)),
    CONSTRAINT ck_unit_specs__mode_valid CHECK ((mode = ANY (ARRAY['self'::text, 'delegate'::text, 'either'::text]))),
    CONSTRAINT ck_unit_specs__no_self_parent CHECK (((parent_unit_id IS NULL) OR (parent_unit_id <> unit_id))),
    CONSTRAINT ck_unit_specs__position_valid CHECK (("position" >= 0)),
    CONSTRAINT ck_unit_specs__work_kind_valid CHECK ((work_kind = ANY (ARRAY['code'::text, 'docs'::text, 'research'::text, 'config'::text, 'test'::text, 'review'::text, 'ops'::text]))),
    CONSTRAINT ck_unit_specs__work_policy CHECK (((work_policy IS NULL) OR ((jsonb_typeof(work_policy) = 'object'::text) AND (octet_length((work_policy)::text) <= 4096))))
);

CREATE TABLE planner_extensions.pinned_resources (
    id uuid NOT NULL,
    scope_id uuid NOT NULL,
    kind text NOT NULL,
    key text NOT NULL,
    version text NOT NULL,
    digest text NOT NULL,
    manifest jsonb NOT NULL,
    pinned_by uuid NOT NULL,
    pinned_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_pinned_resources__digest CHECK ((digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_pinned_resources__kind CHECK ((kind = ANY (ARRAY['skill'::text, 'steering'::text, 'agent_profile'::text, 'workflow'::text, 'plan_template'::text, 'prompt_block'::text, 'integration_bundle'::text, 'runtime_catalog'::text, 'model_guideline'::text])))
);

CREATE TABLE planner_planning.agent_types (
    id uuid NOT NULL,
    scope_id uuid NOT NULL,
    key text NOT NULL,
    version integer NOT NULL,
    state text NOT NULL,
    role text NOT NULL,
    title text NOT NULL,
    description text NOT NULL,
    result_schema text NOT NULL,
    model_class text NOT NULL,
    effort text NOT NULL,
    required_capabilities jsonb NOT NULL,
    optional_capabilities jsonb NOT NULL,
    isolation_profile text NOT NULL,
    policy_profile text NOT NULL,
    permission_layer jsonb NOT NULL,
    prompt jsonb NOT NULL,
    context jsonb NOT NULL,
    limits jsonb NOT NULL,
    llm boolean NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_by uuid NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_agent_types__version CHECK ((version >= 1)),
    CONSTRAINT ck_agent_types__state CHECK ((state = ANY (ARRAY['active'::text, 'archived'::text]))),
    CONSTRAINT ck_agent_types__policy_profile CHECK ((policy_profile = ANY (ARRAY['read-only'::text, 'workspace-write'::text, 'restricted'::text]))),
    CONSTRAINT ck_agent_types__isolation_profile CHECK ((isolation_profile = ANY (ARRAY['worktree'::text, 'read-only'::text, 'inherited'::text, 'sandboxed'::text])))
);

ALTER TABLE ONLY planner_extensions.pinned_resources
    ADD CONSTRAINT pk_pinned_resources PRIMARY KEY (id);

ALTER TABLE ONLY planner_extensions.pinned_resources
    ADD CONSTRAINT uq_pinned_resources__scope_kind_key_version UNIQUE (scope_id, kind, key, version);

ALTER TABLE ONLY planner_planning.agent_types
    ADD CONSTRAINT pk_agent_types PRIMARY KEY (id);

ALTER TABLE ONLY planner_planning.agent_types
    ADD CONSTRAINT uq_agent_types__scope_key UNIQUE (scope_id, key);

ALTER TABLE ONLY planner_extensions.pack_versions
    ADD CONSTRAINT pack_versions_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_extensions.packs
    ADD CONSTRAINT packs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_extensions.resource_files
    ADD CONSTRAINT pk_resource_files PRIMARY KEY (resource_version_id, path);

ALTER TABLE ONLY planner_extensions.resource_quarantine
    ADD CONSTRAINT resource_quarantine_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_extensions.resource_versions
    ADD CONSTRAINT resource_versions_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_extensions.resources
    ADD CONSTRAINT resources_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_planning.acceptance_criteria
    ADD CONSTRAINT pk_acceptance_criteria PRIMARY KEY (revision_id, criterion_id);

ALTER TABLE ONLY planner_planning.artifact_specs
    ADD CONSTRAINT pk_artifact_specs PRIMARY KEY (revision_id, item_id, "position");

ALTER TABLE ONLY planner_planning.batch_members
    ADD CONSTRAINT pk_batch_members PRIMARY KEY (revision_id, phase_id, batch_key, item_id);

ALTER TABLE ONLY planner_planning.batch_specs
    ADD CONSTRAINT pk_batch_specs PRIMARY KEY (revision_id, phase_id, batch_key);

ALTER TABLE ONLY planner_planning.check_specs
    ADD CONSTRAINT pk_check_specs PRIMARY KEY (revision_id, check_id);

ALTER TABLE ONLY planner_planning.criterion_check_bindings
    ADD CONSTRAINT pk_criterion_check_bindings PRIMARY KEY (revision_id, criterion_id, check_id);

ALTER TABLE ONLY planner_planning.decision_bindings
    ADD CONSTRAINT pk_decision_bindings PRIMARY KEY (revision_id, decision_id, entity_id, binding_kind);

ALTER TABLE ONLY planner_planning.decision_specs
    ADD CONSTRAINT pk_decision_specs PRIMARY KEY (revision_id, decision_id);

ALTER TABLE ONLY planner_planning.decision_supersessions
    ADD CONSTRAINT pk_decision_supersessions PRIMARY KEY (revision_id, decision_id, superseded_decision_id);

ALTER TABLE ONLY planner_planning.dependency_edges
    ADD CONSTRAINT pk_dependency_edges PRIMARY KEY (revision_id, dependent_entity_id, prerequisite_entity_id, dependency_kind);

ALTER TABLE ONLY planner_planning.entity_check_bindings
    ADD CONSTRAINT pk_entity_check_bindings PRIMARY KEY (revision_id, entity_id, check_id);

ALTER TABLE ONLY planner_planning.entity_path_specs
    ADD CONSTRAINT pk_entity_path_specs PRIMARY KEY (revision_id, entity_id, role, "position");

ALTER TABLE ONLY planner_planning.entity_read_specs
    ADD CONSTRAINT pk_entity_read_specs PRIMARY KEY (revision_id, entity_id, purpose, "position");

ALTER TABLE ONLY planner_planning.entity_relations
    ADD CONSTRAINT pk_entity_relations PRIMARY KEY (revision_id, source_entity_id, target_entity_id, relation);

ALTER TABLE ONLY planner_planning.entity_requirement_links
    ADD CONSTRAINT pk_entity_requirement_links PRIMARY KEY (revision_id, entity_id, requirement_id, relation);

ALTER TABLE ONLY planner_planning.entity_skill_requirements
    ADD CONSTRAINT pk_entity_skill_requirements PRIMARY KEY (revision_id, entity_id, resource_key);

ALTER TABLE ONLY planner_planning.item_specs
    ADD CONSTRAINT pk_item_specs PRIMARY KEY (revision_id, item_id);

ALTER TABLE ONLY planner_planning.material_bindings
    ADD CONSTRAINT pk_material_bindings PRIMARY KEY (revision_id, material_id, entity_id);

ALTER TABLE ONLY planner_planning.material_specs
    ADD CONSTRAINT pk_material_specs PRIMARY KEY (revision_id, material_id);

ALTER TABLE ONLY planner_planning.phase_specs
    ADD CONSTRAINT pk_phase_specs PRIMARY KEY (revision_id, phase_id);

ALTER TABLE ONLY planner_planning.plan_aliases
    ADD CONSTRAINT pk_plan_aliases PRIMARY KEY (workspace_id, project_id, alias);

ALTER TABLE ONLY planner_planning.plan_design_brief_rag_bindings
    ADD CONSTRAINT pk_plan_design_brief_rag_bindings PRIMARY KEY (design_brief_id, file_version_id);

ALTER TABLE ONLY planner_planning.plan_design_brief_research_references
    ADD CONSTRAINT pk_plan_design_brief_research_refs PRIMARY KEY (design_brief_id, reference);

ALTER TABLE ONLY planner_planning.plan_design_briefs
    ADD CONSTRAINT pk_plan_design_briefs PRIMARY KEY (id);

ALTER TABLE ONLY planner_planning.plan_drafts
    ADD CONSTRAINT pk_plan_drafts PRIMARY KEY (id);

ALTER TABLE ONLY planner_planning.plan_entity_identities
    ADD CONSTRAINT pk_plan_entity_identities PRIMARY KEY (plan_id, entity_id);

ALTER TABLE ONLY planner_planning.plan_relations
    ADD CONSTRAINT pk_plan_relations PRIMARY KEY (revision_id, "position");

ALTER TABLE ONLY planner_planning.plan_revisions
    ADD CONSTRAINT pk_plan_revisions PRIMARY KEY (id);

ALTER TABLE ONLY planner_planning.plans
    ADD CONSTRAINT pk_plans PRIMARY KEY (id);

ALTER TABLE ONLY planner_planning.project_plan_counters
    ADD CONSTRAINT pk_project_plan_counters PRIMARY KEY (project_id);

ALTER TABLE ONLY planner_planning.requirement_specs
    ADD CONSTRAINT pk_requirement_specs PRIMARY KEY (revision_id, requirement_id);

ALTER TABLE ONLY planner_planning.review_requirements
    ADD CONSTRAINT pk_review_requirements PRIMARY KEY (revision_id, owner_entity_id);

ALTER TABLE ONLY planner_planning.revision_file_bindings
    ADD CONSTRAINT pk_revision_file_bindings PRIMARY KEY (revision_id, material_id);

ALTER TABLE ONLY planner_planning.revision_members
    ADD CONSTRAINT pk_revision_members PRIMARY KEY (revision_id, entity_id);

ALTER TABLE ONLY planner_planning.revision_payloads
    ADD CONSTRAINT pk_revision_payloads PRIMARY KEY (revision_id);

ALTER TABLE ONLY planner_planning.revision_specs
    ADD CONSTRAINT pk_revision_specs PRIMARY KEY (revision_id);

ALTER TABLE ONLY planner_planning.unit_specs
    ADD CONSTRAINT pk_unit_specs PRIMARY KEY (revision_id, unit_id);

ALTER TABLE ONLY planner_extensions.pack_versions
    ADD CONSTRAINT uq_pack_versions__pack_id_version UNIQUE (pack_id, version);

ALTER TABLE ONLY planner_extensions.packs
    ADD CONSTRAINT uq_packs__slug UNIQUE (slug);

ALTER TABLE ONLY planner_extensions.resource_versions
    ADD CONSTRAINT uq_resource_versions__resource_id_pack_version_id UNIQUE (resource_id, pack_version_id);

ALTER TABLE ONLY planner_extensions.resources
    ADD CONSTRAINT uq_resources__kind_key UNIQUE (kind, key);

ALTER TABLE ONLY planner_planning.batch_members
    ADD CONSTRAINT uq_batch_members__item UNIQUE (revision_id, item_id);

ALTER TABLE ONLY planner_planning.batch_specs
    ADD CONSTRAINT uq_batch_specs__phase_position UNIQUE (revision_id, phase_id, "position");

ALTER TABLE ONLY planner_planning.check_specs
    ADD CONSTRAINT uq_check_specs__owner_local_key UNIQUE (revision_id, owner_entity_id, local_key);

ALTER TABLE ONLY planner_planning.item_specs
    ADD CONSTRAINT uq_item_specs__revision_id_position UNIQUE (revision_id, "position");

ALTER TABLE ONLY planner_planning.material_specs
    ADD CONSTRAINT uq_material_specs__scope UNIQUE (workspace_id, plan_id, revision_id, material_id);

ALTER TABLE ONLY planner_planning.phase_specs
    ADD CONSTRAINT uq_phase_specs__revision_id_position UNIQUE (revision_id, "position");

ALTER TABLE ONLY planner_planning.plan_design_briefs
    ADD CONSTRAINT uq_plan_design_briefs__scope_id UNIQUE (workspace_id, plan_id, id);

ALTER TABLE ONLY planner_planning.plan_drafts
    ADD CONSTRAINT uq_plan_drafts__workspace_id_plan_id_id UNIQUE (workspace_id, plan_id, id);

ALTER TABLE ONLY planner_planning.plan_entity_identities
    ADD CONSTRAINT uq_plan_entity_identities__entity_id UNIQUE (entity_id);

ALTER TABLE ONLY planner_planning.plan_revisions
    ADD CONSTRAINT uq_plan_revisions__plan_id_revision_no UNIQUE (plan_id, revision_no);

ALTER TABLE ONLY planner_planning.plan_revisions
    ADD CONSTRAINT uq_plan_revisions__workspace_id_plan_id_id UNIQUE (workspace_id, plan_id, id);

ALTER TABLE ONLY planner_planning.plans
    ADD CONSTRAINT uq_plans__workspace_id_id UNIQUE (workspace_id, id);

ALTER TABLE ONLY planner_planning.plans
    ADD CONSTRAINT uq_plans__workspace_id_project_id_id UNIQUE (workspace_id, project_id, id);

ALTER TABLE ONLY planner_planning.revision_members
    ADD CONSTRAINT uq_revision_members__revision_id_display_key UNIQUE (revision_id, display_key);

ALTER TABLE ONLY planner_planning.revision_members
    ADD CONSTRAINT uq_revision_members__scope_entity UNIQUE (workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.revision_members
    ADD CONSTRAINT uq_revision_members__scope_entity_kind UNIQUE (workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.unit_specs
    ADD CONSTRAINT uq_unit_specs__item_local_key UNIQUE (revision_id, item_id, local_key);

ALTER TABLE ONLY planner_planning.unit_specs
    ADD CONSTRAINT uq_unit_specs__item_position UNIQUE (revision_id, item_id, "position");

ALTER TABLE ONLY planner_planning.unit_specs
    ADD CONSTRAINT uq_unit_specs__revision_item_unit UNIQUE (revision_id, item_id, unit_id);

ALTER TABLE ONLY planner_planning.plans
    ADD CONSTRAINT plans_id_fkey FOREIGN KEY (id) REFERENCES planner_core.scopes(id);

ALTER TABLE ONLY planner_planning.plans
    ADD CONSTRAINT fk_plans__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_design_briefs
    ADD CONSTRAINT fk_plan_design_briefs__plans FOREIGN KEY (workspace_id, plan_id) REFERENCES planner_planning.plans(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.project_plan_counters
    ADD CONSTRAINT fk_project_plan_counters__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_aliases
    ADD CONSTRAINT fk_plan_aliases__plans FOREIGN KEY (workspace_id, project_id, plan_id) REFERENCES planner_planning.plans(workspace_id, project_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_revisions
    ADD CONSTRAINT fk_plan_revisions__plans FOREIGN KEY (workspace_id, plan_id) REFERENCES planner_planning.plans(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_revisions
    ADD CONSTRAINT fk_plan_revisions__parent FOREIGN KEY (workspace_id, plan_id, parent_revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_revisions
    ADD CONSTRAINT fk_plan_revisions__restored_from FOREIGN KEY (workspace_id, plan_id, restored_from_revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plans
    ADD CONSTRAINT fk_plans__current_revision FOREIGN KEY (workspace_id, id, current_revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE ONLY planner_planning.revision_payloads
    ADD CONSTRAINT fk_revision_payloads__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_drafts
    ADD CONSTRAINT fk_plan_drafts__plans FOREIGN KEY (workspace_id, plan_id) REFERENCES planner_planning.plans(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_drafts
    ADD CONSTRAINT fk_plan_drafts__base_revision FOREIGN KEY (workspace_id, plan_id, base_revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_drafts
    ADD CONSTRAINT fk_plan_drafts__published_revision FOREIGN KEY (workspace_id, plan_id, published_revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_entity_identities
    ADD CONSTRAINT fk_plan_entity_identities__plans FOREIGN KEY (workspace_id, plan_id) REFERENCES planner_planning.plans(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_entity_identities
    ADD CONSTRAINT fk_plan_entity_identities__first_revision FOREIGN KEY (workspace_id, plan_id, first_revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.revision_members
    ADD CONSTRAINT fk_revision_members__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.revision_members
    ADD CONSTRAINT fk_revision_members__identities FOREIGN KEY (plan_id, entity_id) REFERENCES planner_planning.plan_entity_identities(plan_id, entity_id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.revision_specs
    ADD CONSTRAINT fk_revision_specs__design_brief FOREIGN KEY (workspace_id, plan_id, design_brief_id) REFERENCES planner_planning.plan_design_briefs(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.revision_specs
    ADD CONSTRAINT fk_revision_specs__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.phase_specs
    ADD CONSTRAINT fk_phase_specs__member FOREIGN KEY (workspace_id, plan_id, revision_id, phase_id, entity_kind) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.batch_specs
    ADD CONSTRAINT fk_batch_specs__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.batch_specs
    ADD CONSTRAINT fk_batch_specs__phase FOREIGN KEY (revision_id, phase_id) REFERENCES planner_planning.phase_specs(revision_id, phase_id);

ALTER TABLE ONLY planner_planning.item_specs
    ADD CONSTRAINT fk_item_specs__member FOREIGN KEY (workspace_id, plan_id, revision_id, item_id, entity_kind) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.item_specs
    ADD CONSTRAINT fk_item_specs__phase FOREIGN KEY (revision_id, phase_id) REFERENCES planner_planning.phase_specs(revision_id, phase_id);

ALTER TABLE ONLY planner_planning.unit_specs
    ADD CONSTRAINT fk_unit_specs__member FOREIGN KEY (workspace_id, plan_id, revision_id, unit_id, entity_kind) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.unit_specs
    ADD CONSTRAINT fk_unit_specs__item FOREIGN KEY (revision_id, item_id) REFERENCES planner_planning.item_specs(revision_id, item_id);

ALTER TABLE ONLY planner_planning.unit_specs
    ADD CONSTRAINT fk_unit_specs__parent FOREIGN KEY (revision_id, item_id, parent_unit_id) REFERENCES planner_planning.unit_specs(revision_id, item_id, unit_id);

ALTER TABLE ONLY planner_planning.requirement_specs
    ADD CONSTRAINT fk_requirement_specs__member FOREIGN KEY (workspace_id, plan_id, revision_id, requirement_id, entity_kind) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.check_specs
    ADD CONSTRAINT fk_check_specs__member FOREIGN KEY (workspace_id, plan_id, revision_id, check_id, entity_kind) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.check_specs
    ADD CONSTRAINT fk_check_specs__owner FOREIGN KEY (workspace_id, plan_id, revision_id, owner_entity_id, owner_kind) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.acceptance_criteria
    ADD CONSTRAINT fk_acceptance_criteria__member FOREIGN KEY (workspace_id, plan_id, revision_id, criterion_id, entity_kind) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.acceptance_criteria
    ADD CONSTRAINT fk_acceptance_criteria__owner FOREIGN KEY (workspace_id, plan_id, revision_id, owner_entity_id, owner_kind) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.decision_specs
    ADD CONSTRAINT fk_decision_specs__member FOREIGN KEY (workspace_id, plan_id, revision_id, decision_id, entity_kind) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.decision_supersessions
    ADD CONSTRAINT fk_decision_supersessions__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.decision_supersessions
    ADD CONSTRAINT fk_decision_supersessions__decision FOREIGN KEY (revision_id, decision_id) REFERENCES planner_planning.decision_specs(revision_id, decision_id);

ALTER TABLE ONLY planner_planning.decision_supersessions
    ADD CONSTRAINT fk_decision_supersessions__superseded FOREIGN KEY (revision_id, superseded_decision_id) REFERENCES planner_planning.decision_specs(revision_id, decision_id);

ALTER TABLE ONLY planner_planning.decision_bindings
    ADD CONSTRAINT fk_decision_bindings__decision FOREIGN KEY (revision_id, decision_id) REFERENCES planner_planning.decision_specs(revision_id, decision_id);

ALTER TABLE ONLY planner_planning.decision_bindings
    ADD CONSTRAINT fk_decision_bindings__entity FOREIGN KEY (workspace_id, plan_id, revision_id, entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.material_specs
    ADD CONSTRAINT fk_material_specs__member FOREIGN KEY (workspace_id, plan_id, revision_id, material_id, entity_kind) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.material_bindings
    ADD CONSTRAINT fk_material_bindings__material FOREIGN KEY (revision_id, material_id) REFERENCES planner_planning.material_specs(revision_id, material_id);

ALTER TABLE ONLY planner_planning.material_bindings
    ADD CONSTRAINT fk_material_bindings__entity FOREIGN KEY (workspace_id, plan_id, revision_id, entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.entity_requirement_links
    ADD CONSTRAINT fk_entity_requirement_links__entity FOREIGN KEY (workspace_id, plan_id, revision_id, entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.entity_requirement_links
    ADD CONSTRAINT fk_entity_requirement_links__requirement FOREIGN KEY (revision_id, requirement_id) REFERENCES planner_planning.requirement_specs(revision_id, requirement_id);

ALTER TABLE ONLY planner_planning.dependency_edges
    ADD CONSTRAINT fk_dependency_edges__dependent FOREIGN KEY (workspace_id, plan_id, revision_id, dependent_entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.dependency_edges
    ADD CONSTRAINT fk_dependency_edges__prerequisite FOREIGN KEY (workspace_id, plan_id, revision_id, prerequisite_entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.entity_relations
    ADD CONSTRAINT fk_entity_relations__source FOREIGN KEY (workspace_id, plan_id, revision_id, source_entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.entity_relations
    ADD CONSTRAINT fk_entity_relations__target FOREIGN KEY (workspace_id, plan_id, revision_id, target_entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.batch_members
    ADD CONSTRAINT fk_batch_members__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.batch_members
    ADD CONSTRAINT fk_batch_members__batch FOREIGN KEY (revision_id, phase_id, batch_key) REFERENCES planner_planning.batch_specs(revision_id, phase_id, batch_key);

ALTER TABLE ONLY planner_planning.batch_members
    ADD CONSTRAINT fk_batch_members__item FOREIGN KEY (revision_id, item_id) REFERENCES planner_planning.item_specs(revision_id, item_id);

ALTER TABLE ONLY planner_planning.entity_check_bindings
    ADD CONSTRAINT fk_entity_check_bindings__entity FOREIGN KEY (workspace_id, plan_id, revision_id, entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.entity_check_bindings
    ADD CONSTRAINT fk_entity_check_bindings__check FOREIGN KEY (revision_id, check_id) REFERENCES planner_planning.check_specs(revision_id, check_id);

ALTER TABLE ONLY planner_planning.criterion_check_bindings
    ADD CONSTRAINT fk_criterion_check_bindings__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.criterion_check_bindings
    ADD CONSTRAINT fk_criterion_check_bindings__criterion FOREIGN KEY (revision_id, criterion_id) REFERENCES planner_planning.acceptance_criteria(revision_id, criterion_id);

ALTER TABLE ONLY planner_planning.criterion_check_bindings
    ADD CONSTRAINT fk_criterion_check_bindings__check FOREIGN KEY (revision_id, check_id) REFERENCES planner_planning.check_specs(revision_id, check_id);

ALTER TABLE ONLY planner_planning.review_requirements
    ADD CONSTRAINT fk_review_requirements__owner FOREIGN KEY (workspace_id, plan_id, revision_id, owner_entity_id, owner_kind) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind);

ALTER TABLE ONLY planner_planning.entity_path_specs
    ADD CONSTRAINT fk_entity_path_specs__entity FOREIGN KEY (workspace_id, plan_id, revision_id, entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.artifact_specs
    ADD CONSTRAINT fk_artifact_specs__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.artifact_specs
    ADD CONSTRAINT fk_artifact_specs__item FOREIGN KEY (revision_id, item_id) REFERENCES planner_planning.item_specs(revision_id, item_id);

ALTER TABLE ONLY planner_planning.entity_read_specs
    ADD CONSTRAINT fk_entity_read_specs__entity FOREIGN KEY (workspace_id, plan_id, revision_id, entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.entity_read_specs
    ADD CONSTRAINT fk_entity_read_specs__material FOREIGN KEY (revision_id, material_id) REFERENCES planner_planning.material_specs(revision_id, material_id);

ALTER TABLE ONLY planner_planning.entity_read_specs
    ADD CONSTRAINT fk_entity_read_specs__target FOREIGN KEY (workspace_id, plan_id, revision_id, target_entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.entity_skill_requirements
    ADD CONSTRAINT fk_entity_skill_requirements__entity FOREIGN KEY (workspace_id, plan_id, revision_id, entity_id) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id);

ALTER TABLE ONLY planner_planning.plan_relations
    ADD CONSTRAINT fk_plan_relations__revision FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id);

ALTER TABLE ONLY planner_planning.plan_relations
    ADD CONSTRAINT fk_plan_relations__target FOREIGN KEY (workspace_id, target_plan_id) REFERENCES planner_planning.plans(workspace_id, id);

ALTER TABLE ONLY planner_planning.revision_file_bindings
    ADD CONSTRAINT fk_revision_file_bindings__material FOREIGN KEY (workspace_id, plan_id, revision_id, material_id) REFERENCES planner_planning.material_specs(workspace_id, plan_id, revision_id, material_id);

ALTER TABLE ONLY planner_planning.revision_file_bindings
    ADD CONSTRAINT fk_revision_file_bindings__file_version FOREIGN KEY (workspace_id, file_version_id) REFERENCES planner_artifacts.file_versions(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_design_brief_rag_bindings
    ADD CONSTRAINT fk_design_brief_rag__brief FOREIGN KEY (workspace_id, plan_id, design_brief_id) REFERENCES planner_planning.plan_design_briefs(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_design_brief_rag_bindings
    ADD CONSTRAINT fk_design_brief_rag__file_version FOREIGN KEY (workspace_id, file_version_id) REFERENCES planner_artifacts.file_versions(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.plan_design_brief_research_references
    ADD CONSTRAINT fk_design_brief_research__brief FOREIGN KEY (workspace_id, plan_id, design_brief_id) REFERENCES planner_planning.plan_design_briefs(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_extensions.pack_versions
    ADD CONSTRAINT fk_pack_versions__packs FOREIGN KEY (pack_id) REFERENCES planner_extensions.packs(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_extensions.pack_versions
    ADD CONSTRAINT fk_pack_versions__principals FOREIGN KEY (installed_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_extensions.resources
    ADD CONSTRAINT fk_resources__packs FOREIGN KEY (first_pack_id) REFERENCES planner_extensions.packs(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_extensions.resource_versions
    ADD CONSTRAINT fk_resource_versions__resources FOREIGN KEY (resource_id) REFERENCES planner_extensions.resources(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_extensions.resource_versions
    ADD CONSTRAINT fk_resource_versions__pack_versions FOREIGN KEY (pack_version_id) REFERENCES planner_extensions.pack_versions(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_extensions.resource_files
    ADD CONSTRAINT fk_resource_files__resource_versions FOREIGN KEY (resource_version_id) REFERENCES planner_extensions.resource_versions(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_extensions.resource_quarantine
    ADD CONSTRAINT fk_resource_quarantine__resource_versions FOREIGN KEY (resource_version_id) REFERENCES planner_extensions.resource_versions(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_extensions.resource_quarantine
    ADD CONSTRAINT fk_resource_quarantine__created_by FOREIGN KEY (created_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_extensions.resource_quarantine
    ADD CONSTRAINT fk_resource_quarantine__released_by FOREIGN KEY (released_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_extensions.pinned_resources
    ADD CONSTRAINT fk_pinned_resources__scope FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_extensions.pinned_resources
    ADD CONSTRAINT fk_pinned_resources__pinned_by FOREIGN KEY (pinned_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.agent_types
    ADD CONSTRAINT fk_agent_types__scope FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.agent_types
    ADD CONSTRAINT fk_agent_types__created_by FOREIGN KEY (created_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.agent_types
    ADD CONSTRAINT fk_agent_types__updated_by FOREIGN KEY (updated_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

CREATE INDEX ix_pack_versions__pack_id_semver ON planner_extensions.pack_versions USING btree (pack_id, version_major DESC, version_minor DESC, version_patch DESC, ((prerelease IS NULL)) DESC, prerelease DESC);

CREATE INDEX ix_resource_versions__pack_version_id ON planner_extensions.resource_versions USING btree (pack_version_id);

CREATE INDEX ix_resource_versions__resource_id_digest ON planner_extensions.resource_versions USING btree (resource_id, digest);

CREATE UNIQUE INDEX uq_resource_quarantine__resource_version_id_active ON planner_extensions.resource_quarantine USING btree (resource_version_id) WHERE (released_at IS NULL);

CREATE INDEX ix_acceptance_criteria__revision_id_owner_entity_id ON planner_planning.acceptance_criteria USING btree (revision_id, owner_entity_id);

CREATE INDEX ix_check_specs__revision_id_owner_entity_id ON planner_planning.check_specs USING btree (revision_id, owner_entity_id);

CREATE INDEX ix_decision_bindings__revision_id_entity_id ON planner_planning.decision_bindings USING btree (revision_id, entity_id);

CREATE INDEX ix_dependency_edges__revision_id_prerequisite ON planner_planning.dependency_edges USING btree (revision_id, prerequisite_entity_id);

CREATE INDEX ix_entity_requirement_links__revision_id_requirement_id ON planner_planning.entity_requirement_links USING btree (revision_id, requirement_id);

CREATE INDEX ix_item_specs__revision_id_phase_id_position ON planner_planning.item_specs USING btree (revision_id, phase_id, "position", item_id);

CREATE INDEX ix_plan_aliases__plan_id ON planner_planning.plan_aliases USING btree (plan_id);

CREATE INDEX ix_plan_design_brief_rag__version ON planner_planning.plan_design_brief_rag_bindings USING btree (workspace_id, file_version_id);

CREATE INDEX ix_plan_drafts__plan_id_state ON planner_planning.plan_drafts USING btree (plan_id, state);

CREATE INDEX ix_plan_relations__target_plan_id ON planner_planning.plan_relations USING btree (target_plan_id) WHERE (target_plan_id IS NOT NULL);

CREATE INDEX ix_plans__workspace_id_project_id_lifecycle_state_updated_at_id ON planner_planning.plans USING btree (workspace_id, project_id, lifecycle_state, updated_at DESC, id DESC);

CREATE INDEX ix_revision_file_bindings__file_version_id ON planner_planning.revision_file_bindings USING btree (file_version_id);

CREATE INDEX ix_revision_members__revision_id_entity_kind_position ON planner_planning.revision_members USING btree (revision_id, entity_kind, "position");

CREATE INDEX ix_unit_specs__revision_id_item_id_position ON planner_planning.unit_specs USING btree (revision_id, item_id, "position", unit_id);

CREATE UNIQUE INDEX uq_artifact_specs__output_key ON planner_planning.artifact_specs USING btree (revision_id, artifact_key) WHERE ((role = 'output'::text) AND (artifact_key IS NOT NULL));

CREATE UNIQUE INDEX uq_plan_aliases__plan_id_short ON planner_planning.plan_aliases USING btree (plan_id) WHERE (alias_kind = ANY (ARRAY['short'::text, 'system'::text]));

CREATE UNIQUE INDEX uq_plans__project_id_review_requests ON planner_planning.plans USING btree (project_id) WHERE (purpose = 'review_requests'::text);

CREATE INDEX ix_pinned_resources__scope_kind_key
    ON planner_extensions.pinned_resources USING btree (scope_id, kind, key, pinned_at DESC, id DESC);

CREATE INDEX ix_agent_types__scope_state_key
    ON planner_planning.agent_types USING btree (scope_id, state, key);

CREATE TRIGGER tg_pack_versions__state_only BEFORE DELETE OR UPDATE ON planner_extensions.pack_versions FOR EACH ROW EXECUTE FUNCTION planner_extensions.tg_pack_versions__state_only();

CREATE TRIGGER tg_packs__immutable BEFORE DELETE OR UPDATE ON planner_extensions.packs FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_update();

CREATE TRIGGER tg_resource_files__immutable BEFORE DELETE OR UPDATE ON planner_extensions.resource_files FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_update();

CREATE TRIGGER tg_resource_versions__immutable BEFORE DELETE OR UPDATE ON planner_extensions.resource_versions FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_update();

CREATE TRIGGER tg_resources__immutable BEFORE DELETE OR UPDATE ON planner_extensions.resources FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_update();

CREATE TRIGGER tg_acceptance_criteria__immutable BEFORE DELETE OR UPDATE ON planner_planning.acceptance_criteria FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_artifact_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.artifact_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_batch_members__immutable BEFORE DELETE OR UPDATE ON planner_planning.batch_members FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_batch_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.batch_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_check_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.check_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_criterion_check_bindings__immutable BEFORE DELETE OR UPDATE ON planner_planning.criterion_check_bindings FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_decision_bindings__immutable BEFORE DELETE OR UPDATE ON planner_planning.decision_bindings FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_decision_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.decision_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_decision_supersessions__immutable BEFORE DELETE OR UPDATE ON planner_planning.decision_supersessions FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_dependency_edges__immutable BEFORE DELETE OR UPDATE ON planner_planning.dependency_edges FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_design_brief_rag__immutable BEFORE DELETE OR UPDATE ON planner_planning.plan_design_brief_rag_bindings FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_design_brief_research__immutable BEFORE DELETE OR UPDATE ON planner_planning.plan_design_brief_research_references FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_entity_check_bindings__immutable BEFORE DELETE OR UPDATE ON planner_planning.entity_check_bindings FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_entity_path_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.entity_path_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_entity_read_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.entity_read_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_entity_relations__immutable BEFORE DELETE OR UPDATE ON planner_planning.entity_relations FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_entity_requirement_links__immutable BEFORE DELETE OR UPDATE ON planner_planning.entity_requirement_links FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_entity_skill_requirements__immutable BEFORE DELETE OR UPDATE ON planner_planning.entity_skill_requirements FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_item_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.item_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_material_bindings__immutable BEFORE DELETE OR UPDATE ON planner_planning.material_bindings FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE CONSTRAINT TRIGGER tg_material_specs__has_pin AFTER INSERT ON planner_planning.material_specs DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_material_has_pin();

CREATE TRIGGER tg_material_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.material_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_phase_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.phase_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_plan_design_briefs__immutable BEFORE DELETE OR UPDATE ON planner_planning.plan_design_briefs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_plan_entity_identities__immutable BEFORE DELETE OR UPDATE ON planner_planning.plan_entity_identities FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_plan_relations__immutable BEFORE DELETE OR UPDATE ON planner_planning.plan_relations FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_plan_revisions__immutable BEFORE DELETE OR UPDATE ON planner_planning.plan_revisions FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_requirement_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.requirement_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_review_requirements__immutable BEFORE DELETE OR UPDATE ON planner_planning.review_requirements FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_revision_file_bindings__immutable BEFORE DELETE OR UPDATE ON planner_planning.revision_file_bindings FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_revision_members__immutable BEFORE DELETE OR UPDATE ON planner_planning.revision_members FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_revision_members__kind BEFORE INSERT ON planner_planning.revision_members FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_member_kind_matches_identity();

CREATE TRIGGER tg_revision_payloads__immutable BEFORE DELETE OR UPDATE ON planner_planning.revision_payloads FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_revision_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.revision_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_unit_specs__immutable BEFORE DELETE OR UPDATE ON planner_planning.unit_specs FOR EACH ROW EXECUTE FUNCTION planner_planning.tg_immutable();

CREATE TRIGGER tg_pinned_resources__immutable
    BEFORE DELETE OR UPDATE ON planner_extensions.pinned_resources
    FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();

GRANT USAGE ON SCHEMA planner_extensions TO planner_app;

GRANT USAGE ON SCHEMA planner_planning TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_extensions.pack_versions TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_extensions.packs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_extensions.resource_files TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_extensions.resource_quarantine TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_extensions.resource_versions TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_extensions.resources TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.acceptance_criteria TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.artifact_specs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.batch_members TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.batch_specs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.check_specs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.criterion_check_bindings TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.decision_bindings TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.decision_specs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.decision_supersessions TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.dependency_edges TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.entity_check_bindings TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.entity_path_specs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.entity_read_specs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.entity_relations TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.entity_requirement_links TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.entity_skill_requirements TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.item_specs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.material_bindings TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.material_specs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.phase_specs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.plan_aliases TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.plan_design_brief_rag_bindings TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.plan_design_brief_research_references TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.plan_design_briefs TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_planning.plan_drafts TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.plan_entity_identities TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.plan_relations TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.plan_revisions TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_planning.plans TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_planning.project_plan_counters TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.requirement_specs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.review_requirements TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.revision_file_bindings TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.revision_members TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.revision_payloads TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.revision_specs TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_planning.unit_specs TO planner_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA planner_extensions GRANT SELECT,INSERT ON TABLES TO planner_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA planner_planning GRANT SELECT,INSERT ON TABLES TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_extensions.pinned_resources TO planner_app;

GRANT SELECT,INSERT,UPDATE ON TABLE planner_planning.agent_types TO planner_app;

-- Policy module schema (tool intents, human/system approvals, decision audit).
CREATE SCHEMA planner_policy;

CREATE FUNCTION planner_policy.tg_approvals__append_only() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'approvals are append-only' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.used_at IS NOT NULL OR NEW.used_at IS NULL
        OR (to_jsonb(NEW) - 'used_at') IS DISTINCT FROM (to_jsonb(OLD) - 'used_at') THEN
        RAISE EXCEPTION 'approvals allow only a single used_at update' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE TABLE planner_policy.tool_intents (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    scope_id uuid NOT NULL,
    subject_ref text NOT NULL,
    actor_id uuid NOT NULL,
    kind text NOT NULL,
    normalized_args jsonb NOT NULL,
    args_digest text NOT NULL,
    risk text NOT NULL,
    reason text NOT NULL,
    state text DEFAULT 'proposed'::text NOT NULL,
    denied_reason text,
    receipt jsonb,
    row_version bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_tool_intents__args_digest CHECK ((args_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_tool_intents__denied_reason CHECK ((((state = 'denied'::text) = (denied_reason IS NOT NULL)) AND ((denied_reason IS NULL) OR (denied_reason = ANY (ARRAY['not_permitted'::text, 'forbidden_args'::text, 'by_approver'::text, 'revoked'::text]))))),
    CONSTRAINT ck_tool_intents__expiry CHECK ((expires_at > created_at)),
    CONSTRAINT ck_tool_intents__kind CHECK ((kind = ANY (ARRAY['git_commit'::text, 'git_push'::text, 'pr_create'::text, 'message'::text, 'publish'::text, 'fs_write_external'::text]))),
    CONSTRAINT ck_tool_intents__normalized_args CHECK ((jsonb_typeof(normalized_args) = 'object'::text)),
    CONSTRAINT ck_tool_intents__reason CHECK (((char_length(reason) >= 1) AND (char_length(reason) <= 1000))),
    CONSTRAINT ck_tool_intents__receipt CHECK (((receipt IS NULL) OR ((jsonb_typeof(receipt) = 'object'::text) AND (octet_length((receipt)::text) <= 16384)))),
    CONSTRAINT ck_tool_intents__risk CHECK ((risk = ANY (ARRAY['low'::text, 'medium'::text, 'high'::text, 'critical'::text]))),
    CONSTRAINT ck_tool_intents__row_version CHECK ((row_version >= 1)),
    CONSTRAINT ck_tool_intents__state CHECK ((state = ANY (ARRAY['proposed'::text, 'approved'::text, 'denied'::text, 'expired'::text, 'executing'::text, 'succeeded'::text, 'failed'::text, 'outcome_unknown'::text]))),
    CONSTRAINT ck_tool_intents__subject_ref CHECK (((char_length(subject_ref) >= 1) AND (char_length(subject_ref) <= 200)))
);

CREATE TABLE planner_policy.approvals (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    intent_id uuid NOT NULL,
    approver_id uuid NOT NULL,
    decision text NOT NULL,
    args_digest text NOT NULL,
    single_use boolean DEFAULT true NOT NULL,
    reason text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    used_at timestamp with time zone,
    CONSTRAINT ck_approvals__args_digest CHECK ((args_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_approvals__decision CHECK ((decision = ANY (ARRAY['approve'::text, 'deny'::text]))),
    CONSTRAINT ck_approvals__expiry CHECK ((expires_at > created_at)),
    CONSTRAINT ck_approvals__reason CHECK ((char_length(reason) <= 1000)),
    CONSTRAINT ck_approvals__used CHECK (((used_at IS NULL) OR ((decision = 'approve'::text) AND (used_at >= created_at))))
);

CREATE TABLE planner_policy.decision_audit (
    id uuid NOT NULL,
    workspace_id uuid,
    scope_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    source text NOT NULL,
    at timestamp with time zone NOT NULL,
    tool text NOT NULL,
    call_summary text NOT NULL,
    outcome text NOT NULL,
    code text,
    rule text,
    operation text,
    recorded_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_decision_audit__call_summary CHECK ((char_length(call_summary) <= 500)),
    CONSTRAINT ck_decision_audit__code CHECK (((code IS NULL) OR (code = ANY (ARRAY['tool_not_allowed'::text, 'path_protected'::text, 'path_outside_scope'::text, 'path_denied'::text, 'commands_disabled'::text, 'command_denied'::text, 'rm_outside_write_scope'::text, 'operation_denied'::text, 'requires_intent'::text, 'requires_task_authority'::text, 'capability_not_granted'::text, 'network_denied'::text, 'approval_unavailable_unattended'::text])))),
    CONSTRAINT ck_decision_audit__deny_code CHECK (((outcome = 'deny'::text) = (code IS NOT NULL))),
    CONSTRAINT ck_decision_audit__operation CHECK (((operation IS NULL) OR (operation = ANY (ARRAY['modify_write_set'::text, 'modify_outside_write_set'::text, 'delete_tracked'::text, 'delete_own_untracked'::text, 'delete_foreign_untracked'::text, 'modify_git_dir'::text, 'git_discard'::text, 'git_push'::text, 'git_force_push'::text, 'forge_write'::text, 'release_publish'::text, 'secrets_access'::text, 'docker_socket'::text, 'external_services'::text])))),
    CONSTRAINT ck_decision_audit__outcome CHECK ((outcome = ANY (ARRAY['allow'::text, 'ask'::text, 'deny'::text, 'warn'::text]))),
    CONSTRAINT ck_decision_audit__source CHECK ((source = ANY (ARRAY['hook'::text, 'worker'::text]))),
    CONSTRAINT ck_decision_audit__tool CHECK (((char_length(tool) >= 1) AND (char_length(tool) <= 200)))
);

ALTER TABLE ONLY planner_policy.approvals
    ADD CONSTRAINT approvals_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_policy.decision_audit
    ADD CONSTRAINT decision_audit_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_policy.tool_intents
    ADD CONSTRAINT tool_intents_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_policy.tool_intents
    ADD CONSTRAINT uq_tool_intents__workspace_id_id UNIQUE (workspace_id, id);

ALTER TABLE ONLY planner_policy.tool_intents
    ADD CONSTRAINT fk_tool_intents__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_policy.tool_intents
    ADD CONSTRAINT fk_tool_intents__scopes FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_policy.tool_intents
    ADD CONSTRAINT fk_tool_intents__principals FOREIGN KEY (actor_id) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_policy.approvals
    ADD CONSTRAINT fk_approvals__tool_intents FOREIGN KEY (workspace_id, intent_id) REFERENCES planner_policy.tool_intents(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_policy.decision_audit
    ADD CONSTRAINT fk_decision_audit__scopes FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_policy.decision_audit
    ADD CONSTRAINT fk_decision_audit__principals FOREIGN KEY (principal_id) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

CREATE INDEX ix_approvals__intent_id_created_at ON planner_policy.approvals USING btree (intent_id, created_at);

CREATE INDEX ix_decision_audit__at ON planner_policy.decision_audit USING btree (at);

CREATE INDEX ix_decision_audit__scope_id_at ON planner_policy.decision_audit USING btree (scope_id, at);

CREATE INDEX ix_decision_audit__scope_id_operation ON planner_policy.decision_audit USING btree (scope_id, operation) WHERE (operation IS NOT NULL);

CREATE INDEX ix_tool_intents__expires_at_open ON planner_policy.tool_intents USING btree (expires_at) WHERE (state = ANY (ARRAY['proposed'::text, 'approved'::text]));

CREATE INDEX ix_tool_intents__scope_id_state ON planner_policy.tool_intents USING btree (scope_id, state);

CREATE INDEX ix_tool_intents__workspace_id_created_at ON planner_policy.tool_intents USING btree (workspace_id, created_at, id);

CREATE UNIQUE INDEX uq_tool_intents__scope_id_kind_args_digest_active ON planner_policy.tool_intents USING btree (scope_id, kind, args_digest) WHERE (state = ANY (ARRAY['proposed'::text, 'approved'::text, 'executing'::text]));

CREATE TRIGGER tg_approvals__append_only BEFORE DELETE OR UPDATE ON planner_policy.approvals FOR EACH ROW EXECUTE FUNCTION planner_policy.tg_approvals__append_only();

GRANT USAGE ON SCHEMA planner_policy TO planner_app;

GRANT SELECT,INSERT,UPDATE ON TABLE planner_policy.approvals TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_policy.decision_audit TO planner_app;

GRANT SELECT,INSERT,UPDATE ON TABLE planner_policy.tool_intents TO planner_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA planner_policy GRANT SELECT,INSERT ON TABLES TO planner_app;

-- Runtimes module schema (host runtime registry, capability verifications, model catalogs, project policies).
CREATE SCHEMA planner_runtimes;

CREATE TABLE planner_runtimes.host_runtimes (
    workspace_id uuid NOT NULL,
    host_id uuid NOT NULL,
    runtime_id text NOT NULL,
    adapter_version text NOT NULL,
    auth_state text NOT NULL,
    binary_version text,
    capabilities text[] DEFAULT '{}'::text[] NOT NULL,
    reported_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_host_runtimes__auth_state CHECK ((auth_state = ANY (ARRAY['ok'::text, 'expired'::text, 'missing'::text, 'unknown'::text]))),
    CONSTRAINT ck_host_runtimes__runtime_id CHECK ((char_length(runtime_id) >= 1) AND (char_length(runtime_id) <= 100))
);

CREATE TABLE planner_runtimes.host_model_availability (
    workspace_id uuid NOT NULL,
    host_id uuid NOT NULL,
    runtime_id text NOT NULL,
    model_id text NOT NULL,
    effort text NOT NULL,
    available boolean DEFAULT true NOT NULL,
    observed_at timestamp with time zone NOT NULL
);

CREATE TABLE planner_runtimes.capability_verifications (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    host_id uuid NOT NULL,
    runtime_id text NOT NULL,
    adapter_version text NOT NULL,
    capability text NOT NULL,
    status text NOT NULL,
    evidence_digest text,
    details jsonb DEFAULT '{}'::jsonb NOT NULL,
    verified_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_capability_verifications__status CHECK ((status = ANY (ARRAY['native'::text, 'adapted'::text, 'unsupported'::text, 'unknown'::text]))),
    CONSTRAINT ck_capability_verifications__digest CHECK ((evidence_digest IS NULL) OR (evidence_digest ~ '^sha256:[0-9a-f]{64}$'::text))
);

CREATE TABLE planner_runtimes.model_catalogs (
    workspace_id uuid NOT NULL,
    catalog_version text NOT NULL,
    digest text NOT NULL,
    document jsonb NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_model_catalogs__digest CHECK ((digest ~ '^sha256:[0-9a-f]{64}$'::text))
);

CREATE TABLE planner_runtimes.project_runtime_policies (
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    allowed_runtimes text[] DEFAULT '{}'::text[] NOT NULL,
    preferred_runtimes text[] DEFAULT '{}'::text[] NOT NULL,
    required_capabilities text[] DEFAULT '{}'::text[] NOT NULL,
    config_isolation_required boolean DEFAULT true NOT NULL,
    degraded_allow text[] DEFAULT '{}'::text[] NOT NULL,
    unknown_model text DEFAULT 'warn'::text NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_project_runtime_policies__row_version CHECK ((row_version >= 1))
);

ALTER TABLE ONLY planner_runtimes.host_runtimes
    ADD CONSTRAINT pk_host_runtimes PRIMARY KEY (workspace_id, host_id, runtime_id);

ALTER TABLE ONLY planner_runtimes.host_model_availability
    ADD CONSTRAINT pk_host_model_availability PRIMARY KEY (workspace_id, host_id, runtime_id, model_id, effort);

ALTER TABLE ONLY planner_runtimes.capability_verifications
    ADD CONSTRAINT pk_capability_verifications PRIMARY KEY (id);

ALTER TABLE ONLY planner_runtimes.model_catalogs
    ADD CONSTRAINT pk_model_catalogs PRIMARY KEY (workspace_id);

ALTER TABLE ONLY planner_runtimes.project_runtime_policies
    ADD CONSTRAINT pk_project_runtime_policies PRIMARY KEY (project_id);

ALTER TABLE ONLY planner_runtimes.host_runtimes
    ADD CONSTRAINT fk_host_runtimes__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_runtimes.host_runtimes
    ADD CONSTRAINT fk_host_runtimes__hosts FOREIGN KEY (host_id) REFERENCES planner_workspace.hosts(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_runtimes.host_model_availability
    ADD CONSTRAINT fk_host_model_availability__host_runtimes FOREIGN KEY (workspace_id, host_id, runtime_id) REFERENCES planner_runtimes.host_runtimes(workspace_id, host_id, runtime_id) ON DELETE CASCADE;

ALTER TABLE ONLY planner_runtimes.capability_verifications
    ADD CONSTRAINT fk_capability_verifications__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_runtimes.capability_verifications
    ADD CONSTRAINT fk_capability_verifications__hosts FOREIGN KEY (host_id) REFERENCES planner_workspace.hosts(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_runtimes.model_catalogs
    ADD CONSTRAINT fk_model_catalogs__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_runtimes.project_runtime_policies
    ADD CONSTRAINT fk_project_runtime_policies__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

CREATE INDEX ix_capability_verifications__host_runtime ON planner_runtimes.capability_verifications USING btree (workspace_id, host_id, runtime_id, adapter_version, verified_at);

-- Execution module schema (runs, frozen ExecutionBundles, tasks, edges, attempts, fenced leases, decisions, governance).
CREATE SCHEMA planner_execution;

CREATE TABLE planner_execution.runs (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    scope_id uuid NOT NULL,
    kind text NOT NULL,
    status text NOT NULL,
    plan_id uuid,
    revision_id uuid,
    spec_id text NOT NULL,
    spec_digest text NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    emergency_stopped boolean DEFAULT false NOT NULL,
    max_units integer DEFAULT 2 NOT NULL,
    deadline_at timestamp with time zone,
    idempotency_key text,
    request_digest text,
    row_version bigint DEFAULT 1 NOT NULL,
    CONSTRAINT ck_runs__kind CHECK ((kind = ANY (ARRAY['plan'::text, 'adhoc'::text, 'review_request'::text, 'plan_audit'::text]))),
    CONSTRAINT ck_runs__status CHECK ((status = ANY (ARRAY['created'::text, 'ready'::text, 'running'::text, 'paused'::text, 'waiting'::text, 'completed'::text, 'failed'::text, 'cancelled'::text]))),
    CONSTRAINT ck_runs__plan_binding CHECK ((((kind = ANY (ARRAY['plan'::text, 'plan_audit'::text])) AND (plan_id IS NOT NULL) AND (revision_id IS NOT NULL)) OR ((kind = ANY (ARRAY['adhoc'::text, 'review_request'::text])) AND (plan_id IS NULL) AND (revision_id IS NULL)))),
    CONSTRAINT ck_runs__spec_digest CHECK ((spec_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_runs__max_units CHECK ((max_units >= 1)),
    CONSTRAINT ck_runs__row_version CHECK ((row_version >= 1))
);

CREATE TABLE planner_execution.execution_bundles (
    run_id uuid NOT NULL,
    spec_id text NOT NULL,
    spec_digest text NOT NULL,
    spec_document jsonb NOT NULL,
    workflow_definition jsonb NOT NULL,
    config_snapshot jsonb NOT NULL,
    config_digest text NOT NULL,
    policy_digest text NOT NULL,
    resource_pins jsonb DEFAULT '[]'::jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_execution_bundles__digests CHECK (((spec_digest ~ '^sha256:[0-9a-f]{64}$'::text) AND (config_digest ~ '^sha256:[0-9a-f]{64}$'::text) AND (policy_digest ~ '^sha256:[0-9a-f]{64}$'::text)))
);

CREATE TABLE planner_execution.run_tasks (
    id uuid NOT NULL,
    run_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    plan_id uuid,
    revision_id uuid,
    spec_entity_id uuid,
    spec_entity_kind text,
    display_key text NOT NULL,
    spec_entity_key text GENERATED ALWAYS AS (
        CASE
            WHEN (spec_entity_id IS NULL) THEN NULL::text
            WHEN (right(display_key, 5) = ANY (ARRAY['#gate'::text, ':gate'::text])) THEN left(display_key, (length(display_key) - 5))
            ELSE display_key
        END
    ) STORED,
    position integer NOT NULL,
    kind text NOT NULL,
    status text NOT NULL,
    work_kind text NOT NULL,
    profile text NOT NULL,
    review_mode text NOT NULL,
    review_profile text,
    declared_write_scope jsonb,
    checks text[] DEFAULT '{}'::text[] NOT NULL,
    task_digest text NOT NULL,
    required_host_id uuid,
    current_attempt_id uuid,
    attempt_count integer DEFAULT 0 NOT NULL,
    check_fix_rounds integer DEFAULT 0 NOT NULL,
    review_rounds integer DEFAULT 0 NOT NULL,
    fencing_epoch bigint DEFAULT 0 NOT NULL,
    carried_forward_from_task_id uuid,
    output_digest text,
    last_activity_at timestamp with time zone,
    row_version bigint DEFAULT 1 NOT NULL,
    CONSTRAINT ck_run_tasks__kind CHECK ((kind = ANY (ARRAY['adhoc'::text, 'unit'::text, 'item'::text, 'item_gate'::text, 'phase_gate'::text, 'group_review'::text, 'plan_acceptance'::text, 'integration'::text, 'followup'::text, 'plan_audit'::text]))),
    CONSTRAINT ck_run_tasks__status CHECK ((status = ANY (ARRAY['blocked'::text, 'ready'::text, 'assigned'::text, 'executing'::text, 'checking'::text, 'manual_pending'::text, 'reviewing'::text, 'rework_required'::text, 'awaiting_decision'::text, 'integrating'::text, 'accepted'::text, 'failed'::text, 'skipped'::text, 'cancelled'::text, 'superseded'::text]))),
    CONSTRAINT ck_run_tasks__plan_pair CHECK (((plan_id IS NULL) = (revision_id IS NULL))),
    CONSTRAINT ck_run_tasks__entity_pair CHECK (((spec_entity_id IS NULL) = (spec_entity_kind IS NULL))),
    CONSTRAINT ck_run_tasks__entity_requires_plan CHECK (((spec_entity_id IS NULL) OR ((plan_id IS NOT NULL) AND (revision_id IS NOT NULL)))),
    CONSTRAINT ck_run_tasks__plan_entity_required CHECK ((((kind = ANY (ARRAY['unit'::text, 'item'::text, 'item_gate'::text, 'phase_gate'::text])) AND (plan_id IS NOT NULL) AND (revision_id IS NOT NULL) AND (spec_entity_id IS NOT NULL) AND (spec_entity_kind IS NOT NULL)) OR ((kind = ANY (ARRAY['adhoc'::text, 'plan_audit'::text])) AND (spec_entity_id IS NULL) AND (spec_entity_kind IS NULL)) OR (kind = ANY (ARRAY['group_review'::text, 'plan_acceptance'::text, 'integration'::text, 'followup'::text])))),
    CONSTRAINT ck_run_tasks__fencing_epoch CHECK ((fencing_epoch >= 0)),
    CONSTRAINT ck_run_tasks__row_version CHECK ((row_version >= 1))
);

CREATE TABLE planner_execution.run_task_edges (
    run_id uuid NOT NULL,
    dependent_task_id uuid NOT NULL,
    prerequisite_task_id uuid NOT NULL,
    kind text DEFAULT 'blocks'::text NOT NULL,
    CONSTRAINT ck_run_task_edges__kind CHECK ((kind = ANY (ARRAY['blocks'::text, 'batch'::text, 'integration'::text, 'gate_member'::text]))),
    CONSTRAINT ck_run_task_edges__no_self CHECK ((dependent_task_id <> prerequisite_task_id))
);

CREATE TABLE planner_execution.attempts (
    id uuid NOT NULL,
    run_id uuid NOT NULL,
    task_id uuid NOT NULL,
    attempt_no integer NOT NULL,
    state text NOT NULL,
    started_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone,
    output_digest text,
    output_payload jsonb,
    CONSTRAINT ck_attempts__attempt_no CHECK ((attempt_no >= 1)),
    CONSTRAINT ck_attempts__state CHECK ((state = ANY (ARRAY['running'::text, 'succeeded'::text, 'failed'::text, 'cancelled'::text, 'timed_out'::text])))
);

CREATE TABLE planner_execution.attempt_stages (
    id uuid NOT NULL,
    run_id uuid NOT NULL,
    task_id uuid NOT NULL,
    attempt_id uuid NOT NULL,
    stage_id text NOT NULL,
    stage_type text NOT NULL,
    round_no integer NOT NULL,
    state text NOT NULL,
    fencing_token bigint NOT NULL,
    started_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone,
    result_payload jsonb,
    error_code text,
    seq integer DEFAULT 1 NOT NULL,
    mode text DEFAULT 'normal'::text NOT NULL,
    outcome_kind text,
    decision_id uuid,
    CONSTRAINT ck_attempt_stages__fencing CHECK ((fencing_token >= 1)),
    CONSTRAINT ck_attempt_stages__round_no CHECK ((round_no >= 1)),
    CONSTRAINT ck_attempt_stages__seq CHECK ((seq >= 1)),
    CONSTRAINT ck_attempt_stages__state CHECK ((state = ANY (ARRAY['running'::text, 'succeeded'::text, 'failed'::text, 'cancelled'::text, 'timed_out'::text])))
);

CREATE TABLE planner_execution.assignments (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    run_id uuid NOT NULL,
    task_id uuid NOT NULL,
    attempt_id uuid NOT NULL,
    worker_id uuid NOT NULL,
    host_id uuid NOT NULL,
    fencing_token bigint NOT NULL,
    state text NOT NULL,
    claimed_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone,
    row_version bigint DEFAULT 1 NOT NULL,
    CONSTRAINT ck_assignments__fencing CHECK ((fencing_token >= 1)),
    CONSTRAINT ck_assignments__state CHECK ((state = ANY (ARRAY['active'::text, 'completed'::text, 'expired'::text, 'released'::text, 'superseded'::text]))),
    CONSTRAINT ck_assignments__row_version CHECK ((row_version >= 1))
);

CREATE TABLE planner_execution.assignment_leases (
    assignment_id uuid NOT NULL,
    fencing_token bigint NOT NULL,
    heartbeat_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_assignment_leases__expiry CHECK ((expires_at > heartbeat_at))
);

CREATE TABLE planner_execution.decision_records (
    id uuid NOT NULL,
    run_id uuid NOT NULL,
    task_id uuid NOT NULL,
    expected_state_version bigint NOT NULL,
    action text NOT NULL,
    advance_rule text NOT NULL,
    stage_id text,
    round_no integer,
    reason_codes text[] DEFAULT '{}'::text[] NOT NULL,
    blocking_code text,
    decided_at timestamp with time zone NOT NULL,
    decision_payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    attempt_id uuid,
    resulting_state_version bigint
);

CREATE TABLE planner_execution.budget_accounts (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    run_id uuid,
    max_tokens bigint NOT NULL,
    used_tokens bigint DEFAULT 0 NOT NULL,
    reserved_tokens bigint DEFAULT 0 NOT NULL,
    max_cost_microusd bigint NOT NULL,
    used_cost_microusd bigint DEFAULT 0 NOT NULL,
    reserved_cost_microusd bigint DEFAULT 0 NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    CONSTRAINT ck_budget_accounts__non_negative CHECK (((max_tokens >= 0) AND (used_tokens >= 0) AND (reserved_tokens >= 0) AND (max_cost_microusd >= 0) AND (used_cost_microusd >= 0) AND (reserved_cost_microusd >= 0)))
);

CREATE TABLE planner_execution.budget_reservations (
    id uuid NOT NULL,
    account_id uuid NOT NULL,
    run_id uuid NOT NULL,
    task_id uuid NOT NULL,
    tokens bigint NOT NULL,
    cost_microusd bigint NOT NULL,
    released boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_budget_reservations__non_negative CHECK (((tokens >= 0) AND (cost_microusd >= 0)))
);

CREATE TABLE planner_execution.decision_requests (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    run_id uuid NOT NULL,
    task_id uuid NOT NULL,
    prompt text NOT NULL,
    options text[] NOT NULL,
    status text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    answered_at timestamp with time zone,
    row_version bigint DEFAULT 1 NOT NULL,
    criterion_id text,
    CONSTRAINT ck_decision_requests__criterion_id_nonempty CHECK (((criterion_id IS NULL) OR (btrim(criterion_id) <> ''::text))),
    CONSTRAINT ck_decision_requests__status CHECK ((status = ANY (ARRAY['open'::text, 'answered'::text, 'cancelled'::text])))
);

CREATE TABLE planner_execution.decision_answers (
    id uuid NOT NULL,
    request_id uuid NOT NULL,
    answered_by uuid NOT NULL,
    chosen_option text NOT NULL,
    rationale text DEFAULT ''::text NOT NULL,
    answered_at timestamp with time zone NOT NULL
);

CREATE TABLE planner_execution.review_requests (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    run_id uuid NOT NULL,
    plan_id uuid,
    revision_id uuid,
    repository text NOT NULL,
    tree_digest text NOT NULL,
    base_ref text,
    head_ref text,
    working_tree boolean DEFAULT false NOT NULL,
    profile text NOT NULL,
    idempotency_key text,
    request_digest text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_review_requests__tree_digest CHECK ((tree_digest ~ '^sha256:[0-9a-f]{64}$'::text))
);

CREATE TABLE planner_execution.reviews (
    id uuid NOT NULL,
    run_id uuid NOT NULL,
    task_id uuid NOT NULL,
    profile text NOT NULL,
    verdict text NOT NULL,
    tree_digest text NOT NULL,
    open_blockers integer DEFAULT 0 NOT NULL,
    summary text DEFAULT ''::text NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    attempt_id uuid,
    CONSTRAINT ck_reviews__verdict CHECK ((verdict = ANY (ARRAY['green'::text, 'attention'::text, 'red'::text]))),
    CONSTRAINT ck_reviews__tree_digest CHECK ((tree_digest ~ '^sha256:[0-9a-f]{64}$'::text))
);

CREATE TABLE planner_execution.result_carry_forwards (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    target_run_id uuid NOT NULL,
    target_task_id uuid NOT NULL,
    source_run_id uuid NOT NULL,
    source_task_id uuid NOT NULL,
    task_digest text NOT NULL,
    output_digest text NOT NULL,
    carried_at timestamp with time zone NOT NULL
);

CREATE TABLE planner_execution.acceptance_decisions (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    run_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    accepted boolean NOT NULL,
    reasons text[] DEFAULT '{}'::text[] NOT NULL,
    decided_by uuid NOT NULL,
    decided_at timestamp with time zone NOT NULL
);

CREATE TABLE planner_execution.check_executions (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    run_id uuid NOT NULL,
    task_id uuid NOT NULL,
    revision_id uuid,
    check_spec_id uuid,
    check_key text NOT NULL,
    outcome text NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_check_executions__outcome CHECK ((outcome = ANY (ARRAY['passed'::text, 'failed'::text, 'error'::text])))
);

ALTER TABLE ONLY planner_execution.runs
    ADD CONSTRAINT pk_runs PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.runs
    ADD CONSTRAINT uq_runs__id_workspace UNIQUE (id, workspace_id);

ALTER TABLE ONLY planner_execution.runs
    ADD CONSTRAINT uq_runs__id_workspace_plan_rev UNIQUE (id, workspace_id, plan_id, revision_id);

ALTER TABLE ONLY planner_execution.execution_bundles
    ADD CONSTRAINT pk_execution_bundles PRIMARY KEY (run_id);

ALTER TABLE ONLY planner_execution.run_tasks
    ADD CONSTRAINT pk_run_tasks PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.run_tasks
    ADD CONSTRAINT uq_run_tasks__run_task UNIQUE (run_id, id);

ALTER TABLE ONLY planner_execution.run_tasks
    ADD CONSTRAINT uq_run_tasks__workspace_run_task UNIQUE (workspace_id, run_id, id);

ALTER TABLE ONLY planner_execution.run_task_edges
    ADD CONSTRAINT pk_run_task_edges PRIMARY KEY (run_id, dependent_task_id, prerequisite_task_id, kind);

ALTER TABLE ONLY planner_execution.attempts
    ADD CONSTRAINT pk_attempts PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.attempts
    ADD CONSTRAINT uq_attempts__run_task_attempt UNIQUE (run_id, task_id, id);

ALTER TABLE ONLY planner_execution.attempt_stages
    ADD CONSTRAINT pk_attempt_stages PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.attempt_stages
    ADD CONSTRAINT uq_attempt_stages__attempt_seq UNIQUE (attempt_id, seq);

ALTER TABLE ONLY planner_execution.assignments
    ADD CONSTRAINT pk_assignments PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.assignments
    ADD CONSTRAINT uq_assignments__id_fencing_token UNIQUE (id, fencing_token);

ALTER TABLE ONLY planner_execution.assignment_leases
    ADD CONSTRAINT pk_assignment_leases PRIMARY KEY (assignment_id);

ALTER TABLE ONLY planner_execution.decision_records
    ADD CONSTRAINT pk_decision_records PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.decision_records
    ADD CONSTRAINT uq_decision_records__run_task_id UNIQUE (run_id, task_id, id);

ALTER TABLE ONLY planner_execution.budget_accounts
    ADD CONSTRAINT pk_budget_accounts PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.budget_accounts
    ADD CONSTRAINT uq_budget_accounts__id_run UNIQUE (id, run_id);

ALTER TABLE ONLY planner_execution.budget_reservations
    ADD CONSTRAINT pk_budget_reservations PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.decision_requests
    ADD CONSTRAINT pk_decision_requests PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.decision_answers
    ADD CONSTRAINT pk_decision_answers PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.review_requests
    ADD CONSTRAINT pk_review_requests PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.reviews
    ADD CONSTRAINT pk_reviews PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.result_carry_forwards
    ADD CONSTRAINT pk_result_carry_forwards PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.acceptance_decisions
    ADD CONSTRAINT pk_acceptance_decisions PRIMARY KEY (id);

ALTER TABLE ONLY planner_execution.check_executions
    ADD CONSTRAINT pk_check_executions PRIMARY KEY (id);

-- Strict SQL foreign keys for planner_execution (preserving planning FKs while allowing adhoc/review without plan rows).
ALTER TABLE ONLY planner_execution.runs
    ADD CONSTRAINT fk_runs__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.runs
    ADD CONSTRAINT fk_runs__scopes FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.runs
    ADD CONSTRAINT fk_runs__principals FOREIGN KEY (created_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.runs
    ADD CONSTRAINT fk_runs__plans FOREIGN KEY (workspace_id, project_id, plan_id) REFERENCES planner_planning.plans(workspace_id, project_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.runs
    ADD CONSTRAINT fk_runs__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.execution_bundles
    ADD CONSTRAINT fk_execution_bundles__runs FOREIGN KEY (run_id) REFERENCES planner_execution.runs(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.run_tasks
    ADD CONSTRAINT fk_run_tasks__runs FOREIGN KEY (run_id, workspace_id) REFERENCES planner_execution.runs(id, workspace_id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.run_tasks
    ADD CONSTRAINT fk_run_tasks__runs_revision FOREIGN KEY (run_id, workspace_id, plan_id, revision_id) REFERENCES planner_execution.runs(id, workspace_id, plan_id, revision_id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_planning.revision_members
    ADD CONSTRAINT uq_revision_members__scope_entity_kind_key UNIQUE (workspace_id, plan_id, revision_id, entity_id, entity_kind, display_key);

ALTER TABLE ONLY planner_execution.run_tasks
    ADD CONSTRAINT fk_run_tasks__revision_members FOREIGN KEY (workspace_id, plan_id, revision_id, spec_entity_id, spec_entity_kind, spec_entity_key) REFERENCES planner_planning.revision_members(workspace_id, plan_id, revision_id, entity_id, entity_kind, display_key) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.run_tasks
    ADD CONSTRAINT fk_run_tasks__carried_from FOREIGN KEY (carried_forward_from_task_id) REFERENCES planner_execution.run_tasks(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.run_task_edges
    ADD CONSTRAINT fk_run_task_edges__runs FOREIGN KEY (run_id) REFERENCES planner_execution.runs(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.run_task_edges
    ADD CONSTRAINT fk_run_task_edges__dependent FOREIGN KEY (run_id, dependent_task_id) REFERENCES planner_execution.run_tasks(run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.run_task_edges
    ADD CONSTRAINT fk_run_task_edges__prerequisite FOREIGN KEY (run_id, prerequisite_task_id) REFERENCES planner_execution.run_tasks(run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.attempts
    ADD CONSTRAINT fk_attempts__runs FOREIGN KEY (run_id) REFERENCES planner_execution.runs(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.attempts
    ADD CONSTRAINT fk_attempts__tasks FOREIGN KEY (run_id, task_id) REFERENCES planner_execution.run_tasks(run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.attempt_stages
    ADD CONSTRAINT fk_attempt_stages__attempts FOREIGN KEY (run_id, task_id, attempt_id) REFERENCES planner_execution.attempts(run_id, task_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.attempt_stages
    ADD CONSTRAINT fk_attempt_stages__decision_records FOREIGN KEY (run_id, task_id, decision_id) REFERENCES planner_execution.decision_records(run_id, task_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.assignments
    ADD CONSTRAINT fk_assignments__runs FOREIGN KEY (run_id, workspace_id) REFERENCES planner_execution.runs(id, workspace_id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.assignments
    ADD CONSTRAINT fk_assignments__tasks FOREIGN KEY (workspace_id, run_id, task_id) REFERENCES planner_execution.run_tasks(workspace_id, run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.assignments
    ADD CONSTRAINT fk_assignments__attempts FOREIGN KEY (run_id, task_id, attempt_id) REFERENCES planner_execution.attempts(run_id, task_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.assignments
    ADD CONSTRAINT fk_assignments__workers FOREIGN KEY (workspace_id, worker_id) REFERENCES planner_workspace.workers(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.assignments
    ADD CONSTRAINT fk_assignments__hosts FOREIGN KEY (host_id) REFERENCES planner_workspace.hosts(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.assignment_leases
    ADD CONSTRAINT fk_assignment_leases__assignments FOREIGN KEY (assignment_id, fencing_token) REFERENCES planner_execution.assignments(id, fencing_token) ON DELETE CASCADE;

ALTER TABLE ONLY planner_execution.decision_records
    ADD CONSTRAINT fk_decision_records__tasks FOREIGN KEY (run_id, task_id) REFERENCES planner_execution.run_tasks(run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.decision_records
    ADD CONSTRAINT fk_decision_records__attempts FOREIGN KEY (run_id, task_id, attempt_id) REFERENCES planner_execution.attempts(run_id, task_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.budget_accounts
    ADD CONSTRAINT fk_budget_accounts__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.budget_accounts
    ADD CONSTRAINT fk_budget_accounts__runs FOREIGN KEY (run_id) REFERENCES planner_execution.runs(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.budget_reservations
    ADD CONSTRAINT fk_budget_reservations__accounts FOREIGN KEY (account_id, run_id) REFERENCES planner_execution.budget_accounts(id, run_id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.budget_reservations
    ADD CONSTRAINT fk_budget_reservations__tasks FOREIGN KEY (run_id, task_id) REFERENCES planner_execution.run_tasks(run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.decision_requests
    ADD CONSTRAINT fk_decision_requests__tasks FOREIGN KEY (workspace_id, run_id, task_id) REFERENCES planner_execution.run_tasks(workspace_id, run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.decision_answers
    ADD CONSTRAINT fk_decision_answers__requests FOREIGN KEY (request_id) REFERENCES planner_execution.decision_requests(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.decision_answers
    ADD CONSTRAINT fk_decision_answers__principals FOREIGN KEY (answered_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.review_requests
    ADD CONSTRAINT fk_review_requests__runs FOREIGN KEY (run_id, workspace_id) REFERENCES planner_execution.runs(id, workspace_id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.review_requests
    ADD CONSTRAINT fk_review_requests__plans FOREIGN KEY (workspace_id, project_id, plan_id) REFERENCES planner_planning.plans(workspace_id, project_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.review_requests
    ADD CONSTRAINT fk_review_requests__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.reviews
    ADD CONSTRAINT fk_reviews__tasks FOREIGN KEY (run_id, task_id) REFERENCES planner_execution.run_tasks(run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.reviews
    ADD CONSTRAINT fk_reviews__attempts FOREIGN KEY (run_id, task_id, attempt_id) REFERENCES planner_execution.attempts(run_id, task_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.result_carry_forwards
    ADD CONSTRAINT fk_result_carry_forwards__target FOREIGN KEY (workspace_id, target_run_id, target_task_id) REFERENCES planner_execution.run_tasks(workspace_id, run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.result_carry_forwards
    ADD CONSTRAINT fk_result_carry_forwards__source FOREIGN KEY (workspace_id, source_run_id, source_task_id) REFERENCES planner_execution.run_tasks(workspace_id, run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.acceptance_decisions
    ADD CONSTRAINT fk_acceptance_decisions__runs FOREIGN KEY (run_id, workspace_id, plan_id, revision_id) REFERENCES planner_execution.runs(id, workspace_id, plan_id, revision_id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.acceptance_decisions
    ADD CONSTRAINT fk_acceptance_decisions__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.acceptance_decisions
    ADD CONSTRAINT fk_acceptance_decisions__principals FOREIGN KEY (decided_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.check_executions
    ADD CONSTRAINT fk_check_executions__tasks FOREIGN KEY (workspace_id, run_id, task_id) REFERENCES planner_execution.run_tasks(workspace_id, run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_execution.check_executions
    ADD CONSTRAINT fk_check_executions__check_specs FOREIGN KEY (revision_id, check_spec_id) REFERENCES planner_planning.check_specs(revision_id, check_id) ON DELETE RESTRICT;

CREATE UNIQUE INDEX uq_runs__project_idempotency ON planner_execution.runs USING btree (project_id, idempotency_key) WHERE (idempotency_key IS NOT NULL);
CREATE UNIQUE INDEX uq_assignments__task_active ON planner_execution.assignments USING btree (task_id) WHERE (state = 'active'::text);
CREATE UNIQUE INDEX uq_attempt_stages__decision_id ON planner_execution.attempt_stages USING btree (decision_id) WHERE (decision_id IS NOT NULL);
CREATE UNIQUE INDEX uq_attempt_stages__attempt_running ON planner_execution.attempt_stages USING btree (attempt_id) WHERE (state = 'running'::text);
CREATE INDEX ix_runs__project_status ON planner_execution.runs USING btree (project_id, status);
CREATE INDEX ix_runs__active_deadline ON planner_execution.runs USING btree (deadline_at, id) WHERE ((deadline_at IS NOT NULL) AND (status = ANY (ARRAY['created'::text, 'ready'::text, 'running'::text, 'paused'::text, 'waiting'::text])));
CREATE INDEX ix_run_tasks__run_position ON planner_execution.run_tasks USING btree (run_id, position);
CREATE INDEX ix_assignment_leases__expires_at ON planner_execution.assignment_leases USING btree (expires_at);

CREATE TRIGGER tg_execution_bundles__immutable BEFORE DELETE OR UPDATE ON planner_execution.execution_bundles FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();
CREATE TRIGGER tg_decision_records__append_only BEFORE DELETE OR UPDATE ON planner_execution.decision_records FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();
CREATE TRIGGER tg_decision_answers__append_only BEFORE DELETE OR UPDATE ON planner_execution.decision_answers FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();
CREATE TRIGGER tg_result_carry_forwards__append_only BEFORE DELETE OR UPDATE ON planner_execution.result_carry_forwards FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();
CREATE TRIGGER tg_acceptance_decisions__append_only BEFORE DELETE OR UPDATE ON planner_execution.acceptance_decisions FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();

-- Context module schema (Phase-A drafts and orch_native verified Phase-B manifests).
CREATE SCHEMA planner_context;

CREATE TABLE planner_context.context_manifests (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    plan_id uuid,
    revision_id uuid,
    run_id uuid,
    task_id uuid,
    attempt_id uuid,
    state text NOT NULL,
    draft_digest text NOT NULL,
    estimator_id text NOT NULL,
    assembler_version integer NOT NULL,
    total_limit integer NOT NULL,
    manifest_document jsonb NOT NULL,
    block_texts jsonb DEFAULT '{}'::jsonb NOT NULL,
    host_rows jsonb DEFAULT '[]'::jsonb NOT NULL,
    finalization_digest text,
    prompt_digest text,
    prompt_file_version_id uuid,
    created_at timestamp with time zone NOT NULL,
    finalized_at timestamp with time zone,
    row_version bigint DEFAULT 1 NOT NULL,
    CONSTRAINT ck_context_manifests__state CHECK ((state = ANY (ARRAY['draft'::text, 'final'::text]))),
    CONSTRAINT ck_context_manifests__plan_pair CHECK (((plan_id IS NULL) = (revision_id IS NULL))),
    CONSTRAINT ck_context_manifests__task_requires_run CHECK (((task_id IS NULL) OR (run_id IS NOT NULL))),
    CONSTRAINT ck_context_manifests__attempt_requires_task CHECK (((attempt_id IS NULL) OR ((run_id IS NOT NULL) AND (task_id IS NOT NULL)))),
    CONSTRAINT ck_context_manifests__draft_digest CHECK ((draft_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_context_manifests__finalization_digest CHECK (((finalization_digest IS NULL) OR (finalization_digest ~ '^sha256:[0-9a-f]{64}$'::text))),
    CONSTRAINT ck_context_manifests__final_fields CHECK (((state = 'draft'::text) OR ((finalization_digest IS NOT NULL) AND (prompt_digest IS NOT NULL) AND (finalized_at IS NOT NULL))))
);

ALTER TABLE ONLY planner_context.context_manifests
    ADD CONSTRAINT pk_context_manifests PRIMARY KEY (id);

ALTER TABLE ONLY planner_context.context_manifests
    ADD CONSTRAINT fk_context_manifests__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_context.context_manifests
    ADD CONSTRAINT fk_context_manifests__plans FOREIGN KEY (workspace_id, project_id, plan_id) REFERENCES planner_planning.plans(workspace_id, project_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_context.context_manifests
    ADD CONSTRAINT fk_context_manifests__plan_revisions FOREIGN KEY (workspace_id, plan_id, revision_id) REFERENCES planner_planning.plan_revisions(workspace_id, plan_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_context.context_manifests
    ADD CONSTRAINT fk_context_manifests__runs FOREIGN KEY (run_id, workspace_id) REFERENCES planner_execution.runs(id, workspace_id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_context.context_manifests
    ADD CONSTRAINT fk_context_manifests__tasks FOREIGN KEY (workspace_id, run_id, task_id) REFERENCES planner_execution.run_tasks(workspace_id, run_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_context.context_manifests
    ADD CONSTRAINT fk_context_manifests__attempts FOREIGN KEY (run_id, task_id, attempt_id) REFERENCES planner_execution.attempts(run_id, task_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_context.context_manifests
    ADD CONSTRAINT fk_context_manifests__prompt_file_version FOREIGN KEY (workspace_id, prompt_file_version_id) REFERENCES planner_artifacts.file_versions(workspace_id, id) ON DELETE RESTRICT;

CREATE INDEX ix_context_manifests__run_id ON planner_context.context_manifests USING btree (run_id, created_at);
CREATE INDEX ix_context_manifests__task_id ON planner_context.context_manifests USING btree (task_id, created_at);

GRANT USAGE ON SCHEMA planner_runtimes TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_runtimes.host_runtimes TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_runtimes.host_model_availability TO planner_app;
GRANT SELECT,INSERT ON TABLE planner_runtimes.capability_verifications TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_runtimes.model_catalogs TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_runtimes.project_runtime_policies TO planner_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA planner_runtimes GRANT SELECT,INSERT ON TABLES TO planner_app;

GRANT USAGE ON SCHEMA planner_execution TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_execution.runs TO planner_app;
GRANT SELECT,INSERT ON TABLE planner_execution.execution_bundles TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_execution.run_tasks TO planner_app;
GRANT SELECT,INSERT ON TABLE planner_execution.run_task_edges TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_execution.attempts TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_execution.attempt_stages TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_execution.assignments TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_execution.assignment_leases TO planner_app;
GRANT SELECT,INSERT ON TABLE planner_execution.decision_records TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_execution.budget_accounts TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_execution.budget_reservations TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_execution.decision_requests TO planner_app;
GRANT SELECT,INSERT ON TABLE planner_execution.decision_answers TO planner_app;
GRANT SELECT,INSERT ON TABLE planner_execution.review_requests TO planner_app;
GRANT SELECT,INSERT ON TABLE planner_execution.reviews TO planner_app;
GRANT SELECT,INSERT ON TABLE planner_execution.result_carry_forwards TO planner_app;
GRANT SELECT,INSERT ON TABLE planner_execution.acceptance_decisions TO planner_app;
GRANT SELECT,INSERT ON TABLE planner_execution.check_executions TO planner_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA planner_execution GRANT SELECT,INSERT ON TABLES TO planner_app;

GRANT USAGE ON SCHEMA planner_context TO planner_app;
GRANT SELECT,INSERT,UPDATE ON TABLE planner_context.context_manifests TO planner_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA planner_context GRANT SELECT,INSERT ON TABLES TO planner_app;

-- Optional modules: knowledge, learning, exports
CREATE SCHEMA planner_exports;

CREATE SCHEMA planner_knowledge;

CREATE SCHEMA planner_learning;

CREATE TABLE planner_exports.vault_note_writes (
    note_id uuid NOT NULL,
    vault_id uuid NOT NULL,
    generation bigint NOT NULL,
    host_id uuid NOT NULL,
    relative_path text NOT NULL,
    expected_digest text NOT NULL,
    observed_digest text NOT NULL,
    outcome text NOT NULL,
    written_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_vault_note_writes__expected_digest CHECK ((expected_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_vault_note_writes__generation CHECK ((generation > 0)),
    CONSTRAINT ck_vault_note_writes__observed_digest CHECK ((observed_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_vault_note_writes__outcome CHECK ((outcome = ANY (ARRAY['created'::text, 'verified_existing'::text, 'modified_existing'::text]))),
    CONSTRAINT ck_vault_note_writes__outcome_digest CHECK ((((outcome = ANY (ARRAY['created'::text, 'verified_existing'::text])) AND (observed_digest = expected_digest)) OR ((outcome = 'modified_existing'::text) AND (observed_digest <> expected_digest)))),
    CONSTRAINT ck_vault_note_writes__relative_path CHECK ((((char_length(relative_path) >= 1) AND (char_length(relative_path) <= 1024)) AND (relative_path !~ '(^/|(^|/)\.\.(/|$))'::text)))
);

CREATE TABLE planner_exports.vault_notes (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    kind text NOT NULL,
    event_id uuid NOT NULL,
    source_id uuid NOT NULL,
    name text NOT NULL,
    subfolder text NOT NULL,
    body text NOT NULL,
    body_digest text NOT NULL,
    generation bigint DEFAULT 1 NOT NULL,
    state text DEFAULT 'pending'::text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    requeued_at timestamp with time zone,
    CONSTRAINT ck_vault_notes__body CHECK ((octet_length(body) <= 262144)),
    CONSTRAINT ck_vault_notes__body_digest CHECK ((body_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_vault_notes__generation CHECK ((generation > 0)),
    CONSTRAINT ck_vault_notes__kind CHECK ((kind = ANY (ARRAY['plan_archived'::text, 'run_finished'::text]))),
    CONSTRAINT ck_vault_notes__name CHECK ((((octet_length(name) >= 4) AND (octet_length(name) <= 240)) AND (name ~~ '%.md'::text) AND (POSITION(('/'::text) IN (name)) = 0))),
    CONSTRAINT ck_vault_notes__state CHECK ((state = ANY (ARRAY['pending'::text, 'cancelled'::text, 'expired'::text]))),
    CONSTRAINT ck_vault_notes__subfolder CHECK ((subfolder = ANY (ARRAY['plans'::text, 'runs'::text])))
);

CREATE TABLE planner_knowledge.graph_edges (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    src_node_id uuid NOT NULL,
    dst_node_id uuid NOT NULL,
    type text NOT NULL,
    attrs jsonb DEFAULT '{}'::jsonb NOT NULL,
    source text NOT NULL,
    source_key text DEFAULT ''::text NOT NULL,
    repository_id uuid,
    basis text,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_graph_edges__attrs CHECK (((jsonb_typeof(attrs) = 'object'::text) AND (octet_length((attrs)::text) < 8192))),
    CONSTRAINT ck_graph_edges__basis CHECK (((basis IS NULL) OR (basis = ANY (ARRAY['declared'::text, 'lsp'::text, 'ast'::text, 'text'::text, 'heuristic'::text])))),
    CONSTRAINT ck_graph_edges__source CHECK ((source ~ '^[a-z][a-z0-9-]{1,40}$'::text)),
    CONSTRAINT ck_graph_edges__source_key CHECK ((char_length(source_key) <= 300)),
    CONSTRAINT ck_graph_edges__type CHECK ((type = ANY (ARRAY['uses'::text, 'knows'::text, 'relates_to'::text, 'belongs_to'::text, 'depends_on'::text, 'provided_by'::text, 'requires'::text, 'references'::text])))
);

CREATE TABLE planner_knowledge.graph_indexes (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid,
    repository_id uuid,
    source text NOT NULL,
    generation integer NOT NULL,
    revision text,
    dirty boolean DEFAULT false NOT NULL,
    languages text[] DEFAULT '{}'::text[] NOT NULL,
    basis_default text NOT NULL,
    tool_name text NOT NULL,
    tool_version text NOT NULL,
    indexed_at timestamp with time zone NOT NULL,
    completeness text NOT NULL,
    limitations jsonb DEFAULT '[]'::jsonb NOT NULL,
    files_indexed integer DEFAULT 0 NOT NULL,
    files_skipped integer DEFAULT 0 NOT NULL,
    nodes integer DEFAULT 0 NOT NULL,
    edges integer DEFAULT 0 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_graph_indexes__basis_default CHECK ((basis_default = ANY (ARRAY['declared'::text, 'lsp'::text, 'ast'::text, 'text'::text, 'heuristic'::text]))),
    CONSTRAINT ck_graph_indexes__completeness CHECK ((completeness = ANY (ARRAY['complete'::text, 'partial'::text, 'unknown'::text]))),
    CONSTRAINT ck_graph_indexes__counts CHECK (((files_indexed >= 0) AND (files_skipped >= 0) AND (nodes >= 0) AND (edges >= 0))),
    CONSTRAINT ck_graph_indexes__generation CHECK ((generation >= 1)),
    CONSTRAINT ck_graph_indexes__limitations CHECK ((jsonb_typeof(limitations) = 'array'::text)),
    CONSTRAINT ck_graph_indexes__revision CHECK (((revision IS NULL) OR (revision ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'::text))),
    CONSTRAINT ck_graph_indexes__source CHECK ((source ~ '^[a-z][a-z0-9-]{1,40}$'::text))
);

CREATE TABLE planner_knowledge.graph_nodes (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid,
    repository_id uuid,
    node_key text NOT NULL,
    type text NOT NULL,
    attrs jsonb DEFAULT '{}'::jsonb NOT NULL,
    source text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_graph_nodes__attrs CHECK (((jsonb_typeof(attrs) = 'object'::text) AND (octet_length((attrs)::text) < 16384))),
    CONSTRAINT ck_graph_nodes__node_key CHECK ((((char_length(node_key) >= 3) AND (char_length(node_key) <= 340)) AND (node_key ~~ (type || ':%'::text)))),
    CONSTRAINT ck_graph_nodes__source CHECK ((source ~ '^[a-z][a-z0-9-]{1,40}$'::text)),
    CONSTRAINT ck_graph_nodes__type CHECK ((type = ANY (ARRAY['project'::text, 'agent'::text, 'memory'::text, 'skill'::text, 'entity'::text, 'tool'::text, 'package'::text, 'doc'::text, 'symbol'::text])))
);

CREATE TABLE planner_knowledge.lessons (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    scope_id uuid NOT NULL,
    kind text NOT NULL,
    trigger text NOT NULL,
    action text NOT NULL,
    evidence jsonb DEFAULT '[]'::jsonb NOT NULL,
    confidence double precision NOT NULL,
    confidence_tier text NOT NULL,
    state text DEFAULT 'curated'::text NOT NULL,
    candidate_id uuid NOT NULL,
    promoted_by uuid NOT NULL,
    promoted_at timestamp with time zone NOT NULL,
    deprecated_by uuid,
    deprecated_at timestamp with time zone,
    deprecation_reason text,
    supersedes_id uuid,
    review_flag text DEFAULT 'none'::text NOT NULL,
    applicability jsonb DEFAULT '{}'::jsonb NOT NULL,
    row_version bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_lessons__action CHECK (((char_length(action) >= 1) AND (char_length(action) <= 1000))),
    CONSTRAINT ck_lessons__applicability CHECK (((jsonb_typeof(applicability) = 'object'::text) AND (octet_length((applicability)::text) <= 16384))),
    CONSTRAINT ck_lessons__confidence CHECK (((confidence >= (0)::double precision) AND (confidence < (1)::double precision))),
    CONSTRAINT ck_lessons__confidence_tier CHECK ((confidence_tier = ANY (ARRAY['none'::text, 'tentative'::text, 'moderate'::text, 'strong'::text, 'core'::text]))),
    CONSTRAINT ck_lessons__deprecation CHECK ((((state = 'curated'::text) AND (deprecated_at IS NULL) AND (deprecated_by IS NULL) AND (deprecation_reason IS NULL)) OR ((state = 'deprecated'::text) AND (deprecated_at IS NOT NULL) AND (deprecated_by IS NOT NULL) AND ((char_length(deprecation_reason) >= 1) AND (char_length(deprecation_reason) <= 500))))),
    CONSTRAINT ck_lessons__evidence CHECK (((jsonb_typeof(evidence) = 'array'::text) AND (jsonb_array_length(evidence) <= 50))),
    CONSTRAINT ck_lessons__kind CHECK ((kind = ANY (ARRAY['heuristic'::text, 'procedure'::text, 'gotcha'::text]))),
    CONSTRAINT ck_lessons__review_flag CHECK ((review_flag = ANY (ARRAY['none'::text, 'decay'::text]))),
    CONSTRAINT ck_lessons__state CHECK ((state = ANY (ARRAY['curated'::text, 'deprecated'::text]))),
    CONSTRAINT ck_lessons__trigger CHECK (((char_length(trigger) >= 1) AND (char_length(trigger) <= 500)))
);

CREATE TABLE planner_knowledge.memory_entries (
    id uuid NOT NULL,
    scope_kind text NOT NULL,
    scope_id uuid,
    namespace text,
    workspace_id uuid,
    kind text NOT NULL,
    body text NOT NULL,
    state text DEFAULT 'live'::text NOT NULL,
    writer text NOT NULL,
    source text NOT NULL,
    created_by uuid NOT NULL,
    supersedes_id uuid,
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    state_changed_at timestamp with time zone,
    row_version bigint DEFAULT 1 NOT NULL,
    CONSTRAINT ck_memory_entries__body CHECK ((((char_length(body) >= 1) AND (char_length(body) <= 2000)) AND (body = btrim(body)))),
    CONSTRAINT ck_memory_entries__kind CHECK ((kind = ANY (ARRAY['context'::text, 'fact'::text, 'blocker'::text, 'coordination'::text, 'active_handoff'::text, 'health_probe'::text]))),
    CONSTRAINT ck_memory_entries__namespace CHECK (((namespace IS NULL) OR (namespace ~ '^[a-z][a-z0-9-]{1,40}$'::text))),
    CONSTRAINT ck_memory_entries__scope_kind CHECK ((scope_kind = ANY (ARRAY['project'::text, 'namespace'::text, 'global'::text]))),
    CONSTRAINT ck_memory_entries__scope_shape CHECK ((((scope_kind = 'project'::text) AND (scope_id IS NOT NULL) AND (namespace IS NULL) AND (workspace_id IS NOT NULL)) OR ((scope_kind = 'namespace'::text) AND (scope_id IS NULL) AND (namespace IS NOT NULL) AND (workspace_id IS NOT NULL)) OR ((scope_kind = 'global'::text) AND (scope_id IS NULL) AND (namespace IS NULL) AND (workspace_id IS NULL)))),
    CONSTRAINT ck_memory_entries__source CHECK ((source = ANY (ARRAY['cli'::text, 'mcp'::text, 'hook'::text, 'api'::text, 'internal'::text]))),
    CONSTRAINT ck_memory_entries__state CHECK ((state = ANY (ARRAY['live'::text, 'forgotten'::text, 'expired'::text, 'superseded'::text]))),
    CONSTRAINT ck_memory_entries__state_changed_at CHECK (((state = 'live'::text) = (state_changed_at IS NULL))),
    CONSTRAINT ck_memory_entries__ttl CHECK (((expires_at > created_at) AND (expires_at <= (created_at + '72:00:00'::interval)))),
    CONSTRAINT ck_memory_entries__writer CHECK ((writer ~ '^[a-z][a-z0-9_]{1,31}$'::text))
);

CREATE TABLE planner_learning.activity_records (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    scope_id uuid NOT NULL,
    source_kind text NOT NULL,
    source_key text NOT NULL,
    run_id uuid,
    task_id uuid,
    attempt_id uuid,
    outcome text NOT NULL,
    task_outcome text,
    exposure_coverage text DEFAULT 'unknown'::text NOT NULL,
    exposed_lesson_refs jsonb DEFAULT '[]'::jsonb NOT NULL,
    detector_evidence jsonb DEFAULT '[]'::jsonb NOT NULL,
    pathology_codes text[] DEFAULT '{}'::text[] NOT NULL,
    summary_digest text NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_activity_records__detector_evidence CHECK (((jsonb_typeof(detector_evidence) = 'array'::text) AND (octet_length((detector_evidence)::text) <= 65536))),
    CONSTRAINT ck_activity_records__exposure CHECK (((exposure_coverage = ANY (ARRAY['complete'::text, 'unknown'::text])) AND (jsonb_typeof(exposed_lesson_refs) = 'array'::text))),
    CONSTRAINT ck_activity_records__outcome CHECK ((outcome = ANY (ARRAY['success'::text, 'failure'::text, 'unknown'::text]))),
    CONSTRAINT ck_activity_records__pathology_codes CHECK ((pathology_codes <@ ARRAY['file_reread'::text, 'tool_error_loop'::text, 'no_op_run'::text, 'no_verify'::text, 'cache_miss'::text, 'retrieval_stuffing'::text, 'protected_write'::text, 'static_context'::text, 'fanout'::text])),
    CONSTRAINT ck_activity_records__source_kind CHECK ((source_kind = ANY (ARRAY['attempt'::text, 'client_session'::text]))),
    CONSTRAINT ck_activity_records__source_shape CHECK ((((source_kind = 'attempt'::text) AND (attempt_id IS NOT NULL) AND (task_id IS NOT NULL) AND (run_id IS NOT NULL) AND (source_key = (attempt_id)::text)) OR ((source_kind = 'client_session'::text) AND (attempt_id IS NULL) AND (source_key ~ '^[a-z][a-z0-9_]{1,31}:[^\s]{1,200}$'::text)))),
    CONSTRAINT ck_activity_records__summary_digest CHECK ((summary_digest ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_activity_records__task_outcome CHECK (((task_outcome IS NULL) OR (task_outcome = ANY (ARRAY['success'::text, 'failure'::text, 'unknown'::text]))))
);

CREATE TABLE planner_learning.candidate_proposals (
    id uuid NOT NULL,
    scope_id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    source_candidate_id uuid NOT NULL,
    source_activity_id uuid NOT NULL,
    source_key text NOT NULL,
    kind text NOT NULL,
    trigger text NOT NULL,
    action text NOT NULL,
    fingerprint text NOT NULL,
    detector_version text NOT NULL,
    relation text NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    received_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_candidate_proposals__action CHECK (((char_length(action) >= 1) AND (char_length(action) <= 1000))),
    CONSTRAINT ck_candidate_proposals__detector_version CHECK (((char_length(detector_version) >= 1) AND (char_length(detector_version) <= 100))),
    CONSTRAINT ck_candidate_proposals__fingerprint CHECK ((fingerprint ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_candidate_proposals__kind CHECK ((kind = ANY (ARRAY['heuristic'::text, 'procedure'::text, 'gotcha'::text]))),
    CONSTRAINT ck_candidate_proposals__not_self CHECK ((candidate_id <> source_candidate_id)),
    CONSTRAINT ck_candidate_proposals__relation CHECK ((relation = ANY (ARRAY['update'::text, 'conflict'::text]))),
    CONSTRAINT ck_candidate_proposals__trigger CHECK (((char_length(trigger) >= 1) AND (char_length(trigger) <= 500)))
);

CREATE TABLE planner_learning.candidate_reviews (
    id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    proposal_id uuid,
    reviewer_id uuid NOT NULL,
    reviewer_kind text NOT NULL,
    verdict text NOT NULL,
    note text,
    edited_trigger text,
    edited_action text,
    edited_kind text,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_candidate_reviews__edit CHECK (((verdict = 'edit'::text) = ((edited_trigger IS NOT NULL) OR (edited_action IS NOT NULL) OR (edited_kind IS NOT NULL)))),
    CONSTRAINT ck_candidate_reviews__edited_kind CHECK (((edited_kind IS NULL) OR (edited_kind = ANY (ARRAY['heuristic'::text, 'procedure'::text, 'gotcha'::text])))),
    CONSTRAINT ck_candidate_reviews__human_only CHECK (((reviewer_kind = 'human'::text) OR (verdict = ANY (ARRAY['approve'::text, 'comment'::text])))),
    CONSTRAINT ck_candidate_reviews__note CHECK (((note IS NULL) OR (char_length(note) <= 2000))),
    CONSTRAINT ck_candidate_reviews__reviewer_kind CHECK ((reviewer_kind = ANY (ARRAY['human'::text, 'service'::text, 'worker'::text]))),
    CONSTRAINT ck_candidate_reviews__verdict CHECK ((verdict = ANY (ARRAY['approve'::text, 'reject'::text, 'edit'::text, 'comment'::text])))
);

CREATE TABLE planner_learning.candidates (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    scope_id uuid NOT NULL,
    display_key text NOT NULL,
    detector text NOT NULL,
    pathology_code text,
    kind text NOT NULL,
    trigger text NOT NULL,
    action text NOT NULL,
    review_hint text,
    meta jsonb DEFAULT '{}'::jsonb NOT NULL,
    evidence jsonb DEFAULT '[]'::jsonb NOT NULL,
    fingerprint text NOT NULL,
    state text DEFAULT 'observed'::text NOT NULL,
    s_total integer DEFAULT 0 NOT NULL,
    n_total integer DEFAULT 0 NOT NULL,
    known_outcome_total integer DEFAULT 0 NOT NULL,
    unknown_outcome_total integer DEFAULT 0 NOT NULL,
    independent_known_total integer DEFAULT 0 NOT NULL,
    independent_success_total integer DEFAULT 0 NOT NULL,
    exposed_total integer DEFAULT 0 NOT NULL,
    exposure_unknown_total integer DEFAULT 0 NOT NULL,
    support_score double precision DEFAULT 0 NOT NULL,
    freshness double precision DEFAULT 0 NOT NULL,
    stale boolean DEFAULT false NOT NULL,
    tests_total integer DEFAULT 0 NOT NULL,
    tests_passed integer DEFAULT 0 NOT NULL,
    days_since integer DEFAULT 0 NOT NULL,
    confidence double precision DEFAULT 0 NOT NULL,
    confidence_tier text DEFAULT 'none'::text NOT NULL,
    curated_ready boolean DEFAULT false NOT NULL,
    conflicts_with_id uuid,
    lesson_id uuid,
    recomputed_at timestamp with time zone,
    row_version bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_candidates__action CHECK (((char_length(action) >= 1) AND (char_length(action) <= 1000))),
    CONSTRAINT ck_candidates__confidence CHECK (((confidence >= (0)::double precision) AND (confidence < (1)::double precision) AND (support_score >= (0)::double precision) AND (support_score < (1)::double precision) AND ((freshness >= (0)::double precision) AND (freshness <= (1)::double precision)))),
    CONSTRAINT ck_candidates__confidence_tier CHECK ((confidence_tier = ANY (ARRAY['none'::text, 'tentative'::text, 'moderate'::text, 'strong'::text, 'core'::text]))),
    CONSTRAINT ck_candidates__counters CHECK (((n_total >= 0) AND (known_outcome_total >= 0) AND (unknown_outcome_total >= 0) AND ((known_outcome_total + unknown_outcome_total) = n_total) AND ((s_total >= 0) AND (s_total <= known_outcome_total)) AND ((independent_known_total >= 0) AND (independent_known_total <= known_outcome_total)) AND ((independent_success_total >= 0) AND (independent_success_total <= independent_known_total)) AND (independent_success_total <= s_total) AND (exposed_total >= 0) AND (exposure_unknown_total >= 0) AND ((exposed_total + exposure_unknown_total) <= n_total) AND (independent_known_total <= ((n_total - exposed_total) - exposure_unknown_total)) AND (tests_total >= 0) AND ((tests_passed >= 0) AND (tests_passed <= tests_total)) AND (days_since >= 0))),
    CONSTRAINT ck_candidates__detector CHECK ((detector = ANY (ARRAY['resolved_failure'::text, 'workaround'::text, 'pathology'::text, 'workflow_relaunch'::text]))),
    CONSTRAINT ck_candidates__display_key CHECK ((display_key ~ '^LC-[1-9][0-9]*$'::text)),
    CONSTRAINT ck_candidates__evidence CHECK (((jsonb_typeof(evidence) = 'array'::text) AND (jsonb_array_length(evidence) <= 50))),
    CONSTRAINT ck_candidates__fingerprint CHECK ((fingerprint ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_candidates__kind CHECK ((kind = ANY (ARRAY['heuristic'::text, 'procedure'::text, 'gotcha'::text]))),
    CONSTRAINT ck_candidates__meta CHECK (((jsonb_typeof(meta) = 'object'::text) AND (octet_length((meta)::text) < 16384))),
    CONSTRAINT ck_candidates__no_self_conflict CHECK (((conflicts_with_id IS NULL) OR (conflicts_with_id <> id))),
    CONSTRAINT ck_candidates__pathology_code CHECK ((((detector = 'pathology'::text) = (pathology_code IS NOT NULL)) AND ((pathology_code IS NULL) OR (pathology_code = ANY (ARRAY['file_reread'::text, 'tool_error_loop'::text, 'no_verify'::text, 'protected_write'::text]))))),
    CONSTRAINT ck_candidates__promoted CHECK (((state = 'promoted'::text) = (lesson_id IS NOT NULL))),
    CONSTRAINT ck_candidates__review_hint CHECK (((review_hint IS NULL) OR (char_length(review_hint) <= 300))),
    CONSTRAINT ck_candidates__state CHECK ((state = ANY (ARRAY['observed'::text, 'candidate'::text, 'promoted'::text, 'rejected'::text, 'deprecated'::text]))),
    CONSTRAINT ck_candidates__trigger CHECK (((char_length(trigger) >= 1) AND (char_length(trigger) <= 500)))
);

CREATE TABLE planner_learning.signals (
    id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    activity_record_id uuid NOT NULL,
    source text NOT NULL,
    sessions_total integer DEFAULT 1 NOT NULL,
    sessions_known integer NOT NULL,
    sessions_success integer NOT NULL,
    evidence_dependency text NOT NULL,
    tests_total integer DEFAULT 0 NOT NULL,
    tests_passed integer DEFAULT 0 NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_signals__counters CHECK (((sessions_total = 1) AND (sessions_known = ANY (ARRAY[0, 1])) AND ((sessions_success >= 0) AND (sessions_success <= sessions_known)) AND (tests_total >= 0) AND ((tests_passed >= 0) AND (tests_passed <= tests_total)))),
    CONSTRAINT ck_signals__dependency CHECK ((evidence_dependency = ANY (ARRAY['independent'::text, 'exposed'::text, 'unknown'::text]))),
    CONSTRAINT ck_signals__source CHECK ((source = 'extract'::text))
);

ALTER TABLE ONLY planner_exports.vault_note_writes
    ADD CONSTRAINT pk_vault_note_writes PRIMARY KEY (note_id, vault_id, generation);

ALTER TABLE ONLY planner_exports.vault_notes
    ADD CONSTRAINT uq_vault_notes__event_id_kind UNIQUE (event_id, kind);

ALTER TABLE ONLY planner_exports.vault_notes
    ADD CONSTRAINT vault_notes_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_knowledge.graph_edges
    ADD CONSTRAINT graph_edges_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_knowledge.graph_indexes
    ADD CONSTRAINT graph_indexes_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_knowledge.graph_nodes
    ADD CONSTRAINT graph_nodes_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_knowledge.lessons
    ADD CONSTRAINT lessons_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_knowledge.memory_entries
    ADD CONSTRAINT memory_entries_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_knowledge.graph_edges
    ADD CONSTRAINT uq_graph_edges__identity UNIQUE (src_node_id, dst_node_id, type, source, source_key);

ALTER TABLE ONLY planner_knowledge.graph_indexes
    ADD CONSTRAINT uq_graph_indexes__generation UNIQUE NULLS NOT DISTINCT (workspace_id, source, repository_id, generation);

ALTER TABLE ONLY planner_knowledge.graph_nodes
    ADD CONSTRAINT uq_graph_nodes__workspace_id_id UNIQUE (workspace_id, id);

ALTER TABLE ONLY planner_knowledge.graph_nodes
    ADD CONSTRAINT uq_graph_nodes__workspace_id_node_key UNIQUE (workspace_id, node_key);

ALTER TABLE ONLY planner_knowledge.lessons
    ADD CONSTRAINT uq_lessons__candidate_id UNIQUE (candidate_id);

ALTER TABLE ONLY planner_learning.activity_records
    ADD CONSTRAINT activity_records_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_learning.candidate_proposals
    ADD CONSTRAINT candidate_proposals_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_learning.candidate_reviews
    ADD CONSTRAINT candidate_reviews_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_learning.candidates
    ADD CONSTRAINT candidates_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_learning.signals
    ADD CONSTRAINT signals_pkey PRIMARY KEY (id);

ALTER TABLE ONLY planner_learning.activity_records
    ADD CONSTRAINT uq_activity_records__workspace_id_source_key UNIQUE (workspace_id, source_key);

ALTER TABLE ONLY planner_learning.candidate_proposals
    ADD CONSTRAINT uq_candidate_proposals__identity UNIQUE (candidate_id, source_activity_id, fingerprint);

ALTER TABLE ONLY planner_learning.candidates
    ADD CONSTRAINT uq_candidates__project_id_display_key UNIQUE (project_id, display_key);

ALTER TABLE ONLY planner_learning.candidates
    ADD CONSTRAINT uq_candidates__scope_id_fingerprint UNIQUE (scope_id, fingerprint);

ALTER TABLE ONLY planner_learning.candidates
    ADD CONSTRAINT uq_candidates__scope_id_id UNIQUE (scope_id, id);

ALTER TABLE ONLY planner_learning.signals
    ADD CONSTRAINT uq_signals__identity UNIQUE NULLS NOT DISTINCT (candidate_id, activity_record_id, source);

CREATE INDEX ix_vault_notes__project_id_pending_since ON planner_exports.vault_notes USING btree (project_id, COALESCE(requeued_at, created_at)) WHERE (state = 'pending'::text);

CREATE INDEX ix_graph_edges__dst ON planner_knowledge.graph_edges USING btree (workspace_id, dst_node_id, type);

CREATE INDEX ix_graph_edges__source_repository ON planner_knowledge.graph_edges USING btree (workspace_id, source, repository_id);

CREATE INDEX ix_graph_edges__src ON planner_knowledge.graph_edges USING btree (workspace_id, src_node_id, type);

CREATE INDEX ix_graph_indexes__latest ON planner_knowledge.graph_indexes USING btree (workspace_id, source, repository_id, generation DESC);

CREATE INDEX ix_graph_nodes__source_repository ON planner_knowledge.graph_nodes USING btree (workspace_id, source, repository_id);

CREATE INDEX ix_lessons__workspace_scope_state ON planner_knowledge.lessons USING btree (workspace_id, scope_id, state, updated_at, id);

CREATE INDEX ix_memory_entries__body_fts ON planner_knowledge.memory_entries USING gin (to_tsvector('simple'::regconfig, body));

CREATE INDEX ix_memory_entries__expires_at_live ON planner_knowledge.memory_entries USING btree (expires_at) WHERE (state = 'live'::text);

CREATE INDEX ix_memory_entries__scope_live ON planner_knowledge.memory_entries USING btree (scope_kind, scope_id, namespace, workspace_id, expires_at) WHERE (state = 'live'::text);

CREATE INDEX ix_memory_entries__state_changed_at ON planner_knowledge.memory_entries USING btree (state_changed_at) WHERE (state <> 'live'::text);

CREATE UNIQUE INDEX uq_memory_entries__live_handoff ON planner_knowledge.memory_entries USING btree (scope_kind, scope_id, namespace, workspace_id) NULLS NOT DISTINCT WHERE ((state = 'live'::text) AND (kind = 'active_handoff'::text));

CREATE INDEX ix_activity_records__project_id_observed_at ON planner_learning.activity_records USING btree (project_id, observed_at DESC);

CREATE INDEX ix_activity_records__scope_id_observed_at ON planner_learning.activity_records USING btree (scope_id, observed_at DESC, id);

CREATE INDEX ix_candidate_proposals__target_observed ON planner_learning.candidate_proposals USING btree (candidate_id, observed_at DESC, source_key DESC, fingerprint DESC);

CREATE INDEX ix_candidate_reviews__candidate_id_created_at ON planner_learning.candidate_reviews USING btree (candidate_id, created_at);

CREATE INDEX ix_candidates__scope_state_updated ON planner_learning.candidates USING btree (scope_id, state, updated_at DESC, id);

CREATE INDEX ix_candidates__workspace_id_id ON planner_learning.candidates USING btree (workspace_id, id);

CREATE INDEX ix_signals__candidate_id_observed_at ON planner_learning.signals USING btree (candidate_id, observed_at, id);

CREATE TRIGGER tg_vault_note_writes__no_update BEFORE UPDATE ON planner_exports.vault_note_writes FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_row_update();

CREATE TRIGGER tg_activity_records__append_only BEFORE UPDATE ON planner_learning.activity_records FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();

CREATE TRIGGER tg_candidate_proposals__append_only BEFORE UPDATE ON planner_learning.candidate_proposals FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();

CREATE TRIGGER tg_candidate_reviews__append_only BEFORE UPDATE ON planner_learning.candidate_reviews FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();

CREATE TRIGGER tg_signals__append_only BEFORE UPDATE ON planner_learning.signals FOR EACH ROW EXECUTE FUNCTION planner_core.forbid_mutation();

ALTER TABLE ONLY planner_knowledge.memory_entries
    ADD CONSTRAINT fk_memory_entries__scopes FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.memory_entries
    ADD CONSTRAINT fk_memory_entries__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.memory_entries
    ADD CONSTRAINT fk_memory_entries__principals FOREIGN KEY (created_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.memory_entries
    ADD CONSTRAINT fk_memory_entries__supersedes FOREIGN KEY (supersedes_id) REFERENCES planner_knowledge.memory_entries(id) ON DELETE SET NULL;

ALTER TABLE ONLY planner_knowledge.lessons
    ADD CONSTRAINT fk_lessons__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.lessons
    ADD CONSTRAINT fk_lessons__scopes FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.lessons
    ADD CONSTRAINT fk_lessons__promoted_by FOREIGN KEY (promoted_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.lessons
    ADD CONSTRAINT fk_lessons__deprecated_by FOREIGN KEY (deprecated_by) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.lessons
    ADD CONSTRAINT fk_lessons__supersedes FOREIGN KEY (supersedes_id) REFERENCES planner_knowledge.lessons(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.graph_indexes
    ADD CONSTRAINT fk_graph_indexes__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.graph_indexes
    ADD CONSTRAINT fk_graph_indexes__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.graph_indexes
    ADD CONSTRAINT fk_graph_indexes__repositories FOREIGN KEY (workspace_id, repository_id) REFERENCES planner_workspace.repositories(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.graph_nodes
    ADD CONSTRAINT fk_graph_nodes__workspaces FOREIGN KEY (workspace_id) REFERENCES planner_workspace.workspaces(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.graph_nodes
    ADD CONSTRAINT fk_graph_nodes__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.graph_nodes
    ADD CONSTRAINT fk_graph_nodes__repositories FOREIGN KEY (workspace_id, repository_id) REFERENCES planner_workspace.repositories(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_knowledge.graph_edges
    ADD CONSTRAINT fk_graph_edges__src FOREIGN KEY (workspace_id, src_node_id) REFERENCES planner_knowledge.graph_nodes(workspace_id, id) ON DELETE CASCADE;

ALTER TABLE ONLY planner_knowledge.graph_edges
    ADD CONSTRAINT fk_graph_edges__dst FOREIGN KEY (workspace_id, dst_node_id) REFERENCES planner_knowledge.graph_nodes(workspace_id, id) ON DELETE CASCADE;

ALTER TABLE ONLY planner_knowledge.graph_edges
    ADD CONSTRAINT fk_graph_edges__repositories FOREIGN KEY (workspace_id, repository_id) REFERENCES planner_workspace.repositories(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_learning.activity_records
    ADD CONSTRAINT fk_activity_records__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_learning.activity_records
    ADD CONSTRAINT fk_activity_records__scopes FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_learning.candidates
    ADD CONSTRAINT fk_candidates__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_learning.candidates
    ADD CONSTRAINT fk_candidates__scopes FOREIGN KEY (scope_id) REFERENCES planner_core.scopes(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_learning.candidates
    ADD CONSTRAINT fk_candidates__conflicts_with FOREIGN KEY (scope_id, conflicts_with_id) REFERENCES planner_learning.candidates(scope_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_learning.candidates
    ADD CONSTRAINT fk_candidates__lessons FOREIGN KEY (lesson_id) REFERENCES planner_knowledge.lessons(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_learning.signals
    ADD CONSTRAINT fk_signals__candidates FOREIGN KEY (candidate_id) REFERENCES planner_learning.candidates(id) ON DELETE CASCADE;

ALTER TABLE ONLY planner_learning.signals
    ADD CONSTRAINT fk_signals__activity_records FOREIGN KEY (activity_record_id) REFERENCES planner_learning.activity_records(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_learning.candidate_proposals
    ADD CONSTRAINT fk_candidate_proposals__target FOREIGN KEY (scope_id, candidate_id) REFERENCES planner_learning.candidates(scope_id, id) ON DELETE CASCADE;

ALTER TABLE ONLY planner_learning.candidate_proposals
    ADD CONSTRAINT fk_candidate_proposals__source FOREIGN KEY (scope_id, source_candidate_id) REFERENCES planner_learning.candidates(scope_id, id) ON DELETE CASCADE;

ALTER TABLE ONLY planner_learning.candidate_proposals
    ADD CONSTRAINT fk_candidate_proposals__activity FOREIGN KEY (source_activity_id) REFERENCES planner_learning.activity_records(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_learning.candidate_reviews
    ADD CONSTRAINT fk_candidate_reviews__candidates FOREIGN KEY (candidate_id) REFERENCES planner_learning.candidates(id) ON DELETE CASCADE;

ALTER TABLE ONLY planner_learning.candidate_reviews
    ADD CONSTRAINT fk_candidate_reviews__proposals FOREIGN KEY (proposal_id) REFERENCES planner_learning.candidate_proposals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_learning.candidate_reviews
    ADD CONSTRAINT fk_candidate_reviews__principals FOREIGN KEY (reviewer_id) REFERENCES planner_access.principals(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_exports.vault_notes
    ADD CONSTRAINT fk_vault_notes__projects FOREIGN KEY (workspace_id, project_id) REFERENCES planner_workspace.projects(workspace_id, id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_exports.vault_notes
    ADD CONSTRAINT fk_vault_notes__domain_events FOREIGN KEY (event_id) REFERENCES planner_core.domain_events(id) ON DELETE RESTRICT;

ALTER TABLE ONLY planner_exports.vault_note_writes
    ADD CONSTRAINT fk_vault_note_writes__vault_notes FOREIGN KEY (note_id) REFERENCES planner_exports.vault_notes(id) ON DELETE CASCADE;

ALTER TABLE ONLY planner_exports.vault_note_writes
    ADD CONSTRAINT fk_vault_note_writes__hosts FOREIGN KEY (host_id) REFERENCES planner_workspace.hosts(id) ON DELETE RESTRICT;

GRANT USAGE ON SCHEMA planner_exports TO planner_app;

GRANT USAGE ON SCHEMA planner_knowledge TO planner_app;

GRANT USAGE ON SCHEMA planner_learning TO planner_app;

GRANT SELECT,INSERT,DELETE ON TABLE planner_exports.vault_note_writes TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_exports.vault_notes TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_knowledge.graph_edges TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_knowledge.graph_indexes TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_knowledge.graph_nodes TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_knowledge.lessons TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_knowledge.memory_entries TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_learning.activity_records TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_learning.candidate_proposals TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_learning.candidate_reviews TO planner_app;

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE planner_learning.candidates TO planner_app;

GRANT SELECT,INSERT ON TABLE planner_learning.signals TO planner_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA planner_exports GRANT SELECT,INSERT ON TABLES TO planner_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA planner_knowledge GRANT SELECT,INSERT ON TABLES TO planner_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA planner_learning GRANT SELECT,INSERT ON TABLES TO planner_app;

-- Wave 3 index remediation: unindexed foreign keys, hot scheduler/sweeper/outbox partial indexes,
-- keyset pagination indexes, and DESC/DESC sort alignment.
-- Strictly transactional DDL (no CONCURRENTLY, no BEGIN/COMMIT, no grant_app()).

CREATE INDEX ix_memory_entries__supersedes_id
    ON planner_knowledge.memory_entries USING btree (supersedes_id)
    WHERE (supersedes_id IS NOT NULL);

CREATE INDEX ix_lessons__supersedes_id
    ON planner_knowledge.lessons USING btree (supersedes_id)
    WHERE (supersedes_id IS NOT NULL);

CREATE INDEX ix_candidate_proposals__source_candidate_id
    ON planner_learning.candidate_proposals USING btree (source_candidate_id)
    WHERE (source_candidate_id IS NOT NULL);

CREATE INDEX ix_candidate_reviews__proposal_id
    ON planner_learning.candidate_reviews USING btree (proposal_id)
    WHERE (proposal_id IS NOT NULL);

CREATE INDEX ix_vault_notes__project_id_created_at
    ON planner_exports.vault_notes USING btree (project_id, created_at, id);

CREATE INDEX ix_vault_notes__pending_cutoff
    ON planner_exports.vault_notes USING btree (COALESCE(requeued_at, created_at), id)
    WHERE (state = 'pending'::text);

CREATE INDEX ix_vault_notes__purge_cutoff
    ON planner_exports.vault_notes USING btree (COALESCE(requeued_at, created_at), id)
    WHERE (state = ANY (ARRAY['written'::text, 'expired'::text, 'dropped'::text]));

CREATE INDEX ix_lessons__scope_state_updated
    ON planner_knowledge.lessons USING btree (scope_id, state, updated_at DESC, id DESC);

CREATE INDEX ix_memory_entries__scope_created_at
    ON planner_knowledge.memory_entries USING btree (scope_kind, scope_id, created_at DESC, id DESC);

CREATE INDEX ix_candidates__scope_updated_at_id
    ON planner_learning.candidates USING btree (scope_id, updated_at DESC, id DESC);

-- Initial values for the configuration generation and primary artifact backend.
INSERT INTO planner_config.generation (id, value) VALUES (1, 0);

INSERT INTO planner_artifacts.storage_backends (id, kind, config_ref)
VALUES ('local-primary', 'local', 'paths.blobs_root');
