"""Real portal routes and ledger checks for the isolated 20-member business rehearsal."""
from collections import Counter
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _guard():
    flags = ("DEV9001_DISPOSABLE_CI", "DEV9001_CHAIN_BUSINESS", "DEV9001_CHAIN_TWENTY",
             "DEV9001_CHAIN_POOLED", "DEV9001_CHAIN_TG", "DEV9001_CHAIN_ASSISTANT", "DEV9001_CHAIN_MIXED")
    _require(__debug__ and all(os.getenv(flag) == "1" for flag in flags)
             and os.getenv("OPENSCIENCE_M2_ENVIRONMENT") == "dev-9001"
             and {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"},
             "Expected the disconnected, mixed business rehearsal")
    from psycopg.conninfo import conninfo_to_dict
    from tg import DATABASE, policy

    policy()
    dsn = os.environ["APP_POSTGRES_DSN"]
    config = conninfo_to_dict(dsn)
    _require(set(config) == {"host", "dbname", "password", "user"} and config["host"] == "/m2pg"
             and config["dbname"] == DATABASE and config["user"] == "m2_api",
             "Unexpected business database")
    return dsn


def prepare_business(conn, owners):
    """Seed public knowledge only. The authenticated browser creates all private drawings."""
    _guard()
    from tg import check_fixture

    check_fixture(conn, owners)
    _require(conn.execute("""
        SELECT NOT EXISTS (SELECT FROM knowledge.documents),
               NOT EXISTS (SELECT FROM structure_library.records),
               count(*) FROM billing.accounts WHERE owner_user_id=ANY(%s) AND override_tier='member'
    """, (owners,)).fetchone() == (True, True, 21), "Unexpected business fixture")
    inserted = conn.execute("""
        INSERT INTO knowledge.documents (knowledge_id, source_file, source_row_number, title_en, abstract)
        SELECT i, 'capacity-fixture', i, 'Polymer sample ' || i, 'Synthetic material example ' || i
          FROM generate_series(1,2000) AS s(i)
    """)
    _require(inserted.rowcount == 2000, "Incomplete synthetic knowledge fixture")


def _routes():
    from app.billing import router as billing
    from app.routers import entitlements, knowledge, overview, query, structure_library, usage

    # The session route is already on portal_app. Keep payment, search, job
    # submission and exports unreachable even when the business flag is set.
    endpoints = {
        billing.subscription, billing.orders, entitlements.entitlements, entitlements.operations,
        usage.records, structure_library.status, structure_library.records, structure_library.save,
        structure_library.detail, structure_library.rename, knowledge.get_knowledge_sources,
        overview.member_overview, query.standardize_structure_smiles,
    }
    routes = [route for module in (billing, entitlements, usage, structure_library, knowledge, overview, query)
              for route in module.router.routes if route.endpoint in endpoints]
    _require(len(routes) == len(endpoints) and {r.endpoint for r in routes} == endpoints,
             "Unexpected platform route selection")
    return routes


class _BusinessAccess:
    """Inside the installed login middleware. TgCheck already meters RF separately."""

    def __init__(self, app, *, state, routes):
        from app.entitlement_middleware import EntitlementAccessMiddleware
        from app.middleware import BrowserCrossSiteProtectionMiddleware
        from app.usage_middleware import UsageMeteringMiddleware

        self.app = app
        self.routes = routes
        metered = UsageMeteringMiddleware(BrowserCrossSiteProtectionMiddleware(app), collector=state.usage_collector)
        self.business = EntitlementAccessMiddleware(metered, repository=state.entitlement_repository,
                                                    policy=state.entitlement_policy)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and any(scope["method"] in r.methods and r.path_regex.fullmatch(scope["path"])
                                           for r in self.routes):
            return await self.business(scope, receive, send)
        return await self.app(scope, receive, send)


def install_business(portal):
    dsn = _guard()
    from starlette.middleware import Middleware
    from app.auth.middleware import AuthenticationMiddleware
    from app.billing.providers import PaymentGateway
    from app.billing.repository import BillingError, BillingRepository
    from app.billing.router import billing_error_handler
    from app.billing.service import BillingService
    from app.billing.settings import BillingSettings
    from app.postgres_database import runtime_postgres_connection
    from app.services.monomer_dft_repository import MonomerDftRepository
    from app.services.polymer_md_repository import PolymerMdRepository
    from app.services.polymerization_batch.models import BatchSettings
    from app.services.polymerization_batch.service import BatchService
    from tg import TgCheck

    state = portal.state
    _require(os.getuid() != 0 and portal.middleware_stack is None
             and [m.cls for m in portal.user_middleware] == [AuthenticationMiddleware, TgCheck]
             and state.mixed_gate is not None and state.usage_collector.enabled
             and state.auth.settings.application_dsn == state.entitlement_repository.dsn == dsn,
             "Business routes require the private authenticated portal")
    routes = _routes()
    # Only this listener needs the original platform settings for the overview.
    state.settings = SimpleNamespace(**vars(state.settings), app_postgres_dsn=dsn, structure_library_enabled=True,
                                     polymer_md_enabled=True, polymer_md_submit_enabled=False, literature_enabled=False)
    state.postgres_connection_factory = runtime_postgres_connection
    state.monomer_dft_repository = MonomerDftRepository(dsn)
    state.polymer_md_repository = PolymerMdRepository(dsn)
    state.polymerization_batch = BatchService(dsn, BatchSettings())
    settings = BillingSettings()
    state.billing = BillingService(settings, BillingRepository(state.auth.settings), PaymentGateway(settings),
                                   application_settings=state.settings)
    portal.add_exception_handler(BillingError, billing_error_handler)
    portal.user_middleware.append(Middleware(_BusinessAccess, state=state, routes=routes))
    portal.router.routes.extend(routes)


def _check_receipts(receipts, smoke):
    _require(type(receipts) is dict and set(receipts) == {"members"} and type(receipts["members"]) is list
             and len(receipts["members"]) == 20, "Expected one business receipt per active member")
    slots = 20 if smoke else 600
    seen = set()
    for index, row in enumerate(receipts["members"]):
        # The last two slots of a 13-action cycle are standardize and rename.
        # The browser swaps adjacent burst collisions without dropping either.
        counts = Counter((slot + index) % 13 for slot in range(slots))
        _require(type(row) is dict and set(row) == {"id", "revision", "standardized", "requests_sha256"}
                 and type(row["id"]) is str and str(UUID(row["id"])) == row["id"] and row["id"] not in seen
                 and type(row["standardized"]) is int and row["standardized"] == counts[11]
                 and type(row["revision"]) is int and row["revision"] == 1 + counts[12] + len(range(0, slots, 100)),
                 "Business receipt does not match the member schedule")
        seen.add(row["id"])
    return receipts["members"]


def _check_standardizations(row, owner, observations):
    ids = sorted(str(request) for user, request, phase, *_ in observations if phase == "received")
    expected = {(owner, UUID(key), *fields) for key in ids for fields in (
        ("received", None, None, None), ("finished", None, 200, "response_finished"))}
    _require(len(ids) == row["standardized"] and len(expected) == len(observations) == 2 * len(ids)
             and expected == set(observations)
             and hashlib.sha256("/".join(ids).encode("ascii")).hexdigest() == row["requests_sha256"],
             "Standardization request ledger does not match browser receipts")


def _check_owner(api, index, owner, row, predictions, *, nine_waves=0):
    # No WHERE owner_user_id in these queries. PostgreSQL must enforce the
    # private view for each identity, including the inactive control member.
    api.execute("SELECT set_config('app.user_id',%s,true)", (str(owner),))
    _require(api.execute("SELECT owner_user_id,override_tier FROM billing.accounts").fetchall()
             == [(owner, "member")] and not api.execute("SELECT 1 FROM billing.orders").fetchone(),
             "Unexpected billing visibility")
    records = api.execute("""
        SELECT owner_user_id,id,name,metadata_revision,smiles,canonical_smiles,editor_version,ket
          FROM structure_library.records
    """).fetchall()
    operations = api.execute("""
        SELECT owner_user_id,module,tier,state,qualified FROM usage_entitlements.operations
    """).fetchall()
    attempts = api.execute("SELECT owner_user_id,module,kind,status FROM usage.attempts").fetchall()
    observations = api.execute("""
        SELECT owner_user_id,request_id,phase,operation_id,http_status,outcome
          FROM usage_entitlements.request_observations WHERE module='structure'
    """).fetchall()
    if row is None:
        _require(not any((records, operations, attempts, observations)), "Control acquired private business data")
        return
    ket = {"root": {"nodes": [{"$ref": "m"}]}, "m": {"type": "molecule", "atoms": [{"label": "C"}], "bonds": []}}
    name = f"biz-{chr(65 + index)}-{row['revision']}"
    _require(records == [(owner, UUID(row["id"]), name, row["revision"], "C", "C", "capacity-test", ket)],
             "Unexpected structure snapshot, revision or owner")
    _require(operations == [(owner, "predict", "member", "succeeded", True)] * predictions,
             "Unexpected ownership or additional allowance charge")
    _require(Counter(attempts) == {
        (owner, "structure", "task", "completed"): row["standardized"],
        (owner, "predict", "task", "completed"): predictions,
        (owner, "predict", "execution", "completed"): predictions + 8 * nine_waves,
    }, "Unexpected business task ownership, count or status")
    _check_standardizations(row, owner, observations)


def verify_business(conn, owners, receipts):
    dsn = _guard()
    import psycopg
    from tg import DATABASE, check_fixture

    check_fixture(conn, owners)
    smoke = os.getenv("DEV9001_CHAIN_SMOKE", "0")
    _require(smoke in ("0", "1"), "Invalid business schedule")
    members = _check_receipts(receipts, smoke == "1")
    dual = 2 if smoke == "1" else 6
    nine = os.getenv("DEV9001_CHAIN_BUSINESS_NINE", "0")
    _require(nine == "0" or (nine == "1" and smoke == "0" and os.getenv("DEV9001_CHAIN_NINE") == "1"),
             "Unexpected combined business schedule")
    waves = 3 if nine == "1" else 0
    predictions = dual + waves
    total = sum(row["standardized"] for row in members)
    _require(conn.execute("""
        SELECT (SELECT count(*) FROM structure_library.records),
               (SELECT count(*) FROM knowledge.documents WHERE source_file='capacity-fixture'),
               (SELECT count(*) FROM usage.attempts WHERE module='structure'),
               (SELECT count(*) FROM usage_entitlements.request_observations WHERE module='structure')
    """).fetchone() == (20, 2000, total, total * 2), "Unexpected fixture or usage totals")
    with psycopg.connect(dsn, connect_timeout=3, autocommit=True) as api:
        _require(api.execute("""
            SELECT current_database(),current_user,session_user,inet_server_addr(),rolsuper,rolbypassrls,
                   row_security_active('structure_library.records'),row_security_active('billing.accounts'),
                   row_security_active('billing.orders'),row_security_active('usage.attempts'),
                   row_security_active('usage_entitlements.operations'),
                   row_security_active('usage_entitlements.request_observations')
              FROM pg_roles WHERE rolname=current_user
        """).fetchone() == (DATABASE, "m2_api", "m2_api", None, False, False) + (True,) * 6,
                 "Expected a restricted RLS API login")
        for i, owner in enumerate(owners):
            with api.transaction():
                api.execute("SET TRANSACTION READ ONLY")
                _check_owner(api, i, owner, members[i] if i < 20 else None, predictions, nine_waves=waves)
    return dict(owners=20, rls_checked=21, knowledge_documents=2000, structures=20,
                renames=sum(row["revision"] - 1 for row in members), standardizations=total,
                requests_matched=total, prediction_settlements=20 * predictions)
