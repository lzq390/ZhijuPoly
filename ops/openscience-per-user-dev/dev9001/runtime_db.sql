-- Only runtime_db.install executes this fragment, after the reviewed M2/M3/M4
-- scripts in the same transaction. The temporary roster never persists.
DO $$
DECLARE
    excluded uuid;
    roster uuid[];
BEGIN
    IF current_database() <> 'nexpoly_dev' OR session_user <> current_user
       OR current_setting('server_version_num')::int / 10000 <> 16
       OR inet_server_addr() IS NOT NULL OR pg_is_in_recovery()
       OR EXISTS (SELECT FROM openscience_m2.environments)
       OR EXISTS (SELECT FROM openscience_m3.operations)
       OR EXISTS (SELECT FROM openscience_m4.model_requests)
       OR to_regnamespace('openscience_m4_knowledge') IS NOT NULL THEN
        RAISE EXCEPTION 'Expected fresh development authority tables';
    END IF;
    SELECT user_id INTO STRICT excluded FROM pg_temp.dev9001_roster WHERE is_control;
    SELECT array_agg(user_id ORDER BY user_id) INTO roster FROM pg_temp.dev9001_roster;
    IF cardinality(roster) IS DISTINCT FROM 21 THEN
        RAISE EXCEPTION 'Expected 20 development owners and one control';
    END IF;

    ALTER TABLE openscience_m2.environments DROP CONSTRAINT environments_environment_check,
        ADD CONSTRAINT dev9001_only CHECK (environment='dev-9001');
    -- Bind the control to its UUID in the schema, independent of the order
    -- of rows or future updates to the environment and binding switches.
    EXECUTE format('ALTER TABLE openscience_m2.workspace_bindings
        ADD COLUMN is_control boolean GENERATED ALWAYS AS (user_id=%L::uuid) STORED,
        ADD CONSTRAINT dev9001_binding CHECK (
            workspace_user_id=user_id::text AND user_id=ANY(%L::uuid[])),
        ADD CONSTRAINT dev9001_control_closed CHECK (NOT is_control OR NOT enabled)',
        excluded, roster);
    EXECUTE format('ALTER TABLE openscience_m2.handoffs
        ADD CONSTRAINT dev9001_owner CHECK (workspace_user_id=owner_id::text AND owner_id<>%L::uuid)', excluded);
    EXECUTE format('ALTER TABLE openscience_m3.operations
        ADD CONSTRAINT dev9001_owner CHECK (owner_id<>%L::uuid)', excluded);
    EXECUTE format('ALTER TABLE openscience_m4.model_requests
        ADD CONSTRAINT dev9001_owner CHECK (owner_id<>%L::uuid)', excluded);
END
$$;

ALTER TABLE openscience_m3.operations DROP CONSTRAINT operations_environment_check,
    DROP CONSTRAINT operations_tool_check,
    ALTER COLUMN workspace_session SET NOT NULL,
    ALTER COLUMN turn_id SET NOT NULL,
    ALTER COLUMN call_id SET NOT NULL,
    ADD CONSTRAINT dev9001_only CHECK (environment='dev-9001' AND workspace_user_id=owner_id::text),
    ADD CONSTRAINT dev9001_prediction CHECK (tool='predict_polymer_properties' AND channel='model'
        AND NOT confirmed AND job_id IS NULL AND draft_id IS NULL AND revision IS NULL),
    ADD FOREIGN KEY (environment, owner_id) REFERENCES openscience_m2.workspace_bindings;
ALTER TABLE openscience_m3.delegations ADD CONSTRAINT dev9001_native CHECK (
    native_key IS NULL AND (audience='capability-gateway' OR
        (method='POST' AND path='/api/v1/predict' AND query='') IS TRUE));
ALTER TABLE openscience_m4.model_requests DROP CONSTRAINT model_requests_environment_check,
    ALTER COLUMN workspace_generation_fingerprint SET NOT NULL,
    ALTER COLUMN request_tag SET NOT NULL,
    ADD CONSTRAINT dev9001_only CHECK (environment='dev-9001' AND workspace_user_id=owner_id::text
        AND model='qwen2.5-7b-instruct'),
    ADD FOREIGN KEY (environment, owner_id) REFERENCES openscience_m2.workspace_bindings;

CREATE TABLE openscience_m2.dev9001_migrations (
    version text PRIMARY KEY, checksum text NOT NULL, catalog_sha256 text NOT NULL
);
REVOKE ALL ON openscience_m2.dev9001_migrations FROM PUBLIC, nexpoly_auth, nexpoly_api, nexpoly_service;
INSERT INTO openscience_m2.environments (environment, enabled) VALUES ('dev-9001', false);
INSERT INTO openscience_m2.workspace_bindings (environment, user_id, workspace_user_id, enabled)
    SELECT 'dev-9001', user_id, user_id::text, false FROM pg_temp.dev9001_roster;
