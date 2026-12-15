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

-- Initial values for the configuration generation and primary artifact backend.
INSERT INTO planner_config.generation (id, value) VALUES (1, 0);

INSERT INTO planner_artifacts.storage_backends (id, kind, config_ref)
VALUES ('local-primary', 'local', 'paths.blobs_root');
