-- Disposable 9001 assistant rehearsal only. No legacy candidate or knowledge schema.
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'nexpoly_dev9001_test' OR current_user <> 'm2_admin'
       OR session_user <> current_user OR inet_server_addr() IS NOT NULL
       OR current_setting('unix_socket_directories') <> '/m2pg'
       OR current_setting('listen_addresses') <> ''
       OR current_setting('server_version_num')::int / 10000 <> 16
       OR EXISTS (SELECT FROM openscience_m2.environments)
       OR EXISTS (SELECT FROM openscience_m3.operations)
       OR EXISTS (SELECT FROM openscience_m4.model_requests)
       OR to_regnamespace('openscience_m4_knowledge') IS NOT NULL THEN
        RAISE EXCEPTION 'Expected the fresh disposable 9001 test authority';
    END IF;
END
$$;
ALTER TABLE openscience_m2.environments DROP CONSTRAINT environments_environment_check,
    ADD CONSTRAINT dev9001_only CHECK (environment='dev-9001');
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
        (method='POST' AND path='/api/v1/predict' AND query='')));
ALTER TABLE openscience_m4.model_requests DROP CONSTRAINT model_requests_environment_check,
    ALTER COLUMN workspace_generation_fingerprint SET NOT NULL,
    ALTER COLUMN request_tag SET NOT NULL,
    ADD CONSTRAINT dev9001_only CHECK (environment='dev-9001' AND workspace_user_id=owner_id::text
        AND model='qwen2.5-7b-instruct'),
    ADD FOREIGN KEY (environment, owner_id) REFERENCES openscience_m2.workspace_bindings;
COMMIT;
