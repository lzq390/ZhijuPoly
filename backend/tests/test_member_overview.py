"""Private overview projection, independent source errors and concurrent read authorization."""
import asyncio
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import psycopg
import pytest

from app.auth.context import Identity, current_owner_id, user_context
from app.auth.policy import route_policy
from app.models import MonomerMdJobListItemResponse, MonomerMdJobPageResponse
from app.routers import overview
from app.services.monomer_dft_models import MonomerDftJobListResponse, MonomerDftJobResponse
from app.services.schema_readiness import read_schema_ready
from app.services.usage_statistics import UsageStatistics
from test_usage_repository import A, B, T0, enabled, usage_db
from test_usage_statistics import prepare


def test_job_pages_only_return_presentation_fields_and_preserve_pagination():
    job_id = str(uuid4())
    fields = dict(job_id=job_id, status="running", created_at=T0, updated_at=T0, finished_at=None)
    dft = MonomerDftJobResponse(**fields, calculation_type="single_point", stage="single_point", progress_percent=34.,
        attempt=1, request_sha256="a"*64, request={"calculation_type": "single_point", "input": {"smiles": "CC"},
        "single_point": {}}, result={"private_artifact": "result"}, provenance={"host": "internal"})
    page = overview._task_page(MonomerDftJobListResponse(items=[dft], total=126, page=1, page_size=100))
    assert page == {"items": [{**fields, "stage": "single_point", "calculation_type": "single_point", "progress_percent": 34.}],
                    "total": 126, "page": 1, "page_size": 100}
    md_fields = dict(job_id=job_id, status="running", created_at=T0.isoformat(), updated_at=T0.isoformat(),
                     finished_at=None, protocol="Density", run_mode="formal", progress_stage="qm", progress_percent=27)
    md = MonomerMdJobListItemResponse(**md_fields, input_smiles="CC", canonical_smiles="CC", requested_steps=100,
                                      completed_steps=27, progress_message="private log", engine="worker", artifact_root="/private")
    page = overview._task_page(MonomerMdJobPageResponse(items=[md], page=1, page_size=100, total=1))
    assert page["items"] == [md_fields]
    polymer = {**fields, "quality_status": "warning", "stage": "eq1", "scientific_request": {"calculation": "basic_tc", "smiles": "CC"}}
    compact = overview._task_page({"items": [polymer], "page": 1, "page_size": 100, "total": 1})
    assert compact["items"] == [{**polymer, "scientific_request": {"calculation": "basic_tc"}}]
    batch = {**fields, "target_class": "polyimide", "stage": "export"}
    assert overview._task_page({"items": [{**batch, "artifacts": {"results": "private"}, "summary": {"extra": 4}}],
               "total": 112, "next_offset": 100, "internal": "debug"}) == {"items": [batch], "total": 112, "next_offset": 100}


def test_partial_overview_preserves_owner_filters_and_failures(monkeypatch):
    async def jobs(request, **kwargs):
        assert current_owner_id() == A
        return {"total": 0, "items": [], **kwargs}

    async def md(request, **kwargs):
        assert kwargs["run_mode"] == "formal" and kwargs["include_result"] is False
        return await jobs(request, **kwargs)

    async def polymer(request, **kwargs):
        assert kwargs["view"] == "overview"
        return await jobs(request, **kwargs)

    async def unavailable(*args, **kwargs):
        raise HTTPException(503, "private diagnostic")

    monkeypatch.setattr(overview.monomer_md, "list_monomer_md_jobs", md)
    monkeypatch.setattr(overview.polymer_md, "list_jobs", polymer)
    monkeypatch.setattr(overview.monomer_dft, "list_jobs", unavailable)
    monkeypatch.setattr(overview.monomer_polymerization_batch, "list_jobs", jobs)
    monkeypatch.setattr(overview.knowledge, "get_knowledge_sources", unavailable)
    monkeypatch.setattr(overview, "_structures", lambda *_: {"owner": current_owner_id()})
    monkeypatch.setattr(overview, "_daily", lambda *_: {"daily": []})
    monkeypatch.setattr(overview, "_recent", lambda *_: (_ for _ in ()).throw(RuntimeError("private")))
    assert route_policy("/api/v1/overview", "GET") == "member"
    with pytest.raises(HTTPException, match="401"):
        asyncio.run(overview.member_overview(None, T0, T0 + timedelta(days=1)))
    with user_context(Identity(A)):
        result = asyncio.run(overview.member_overview(None, T0, T0 + timedelta(days=1)))
        with pytest.raises(HTTPException, match="422"):
            asyncio.run(overview.member_overview(None, T0, T0))
    assert result["structures"] == {"owner": A} and result["tasks"]["monomerDft"] is None
    assert result["tasks"]["monomerMd"]["total"] == 0 and result["tasks"]["polymerMd"]["items"] == []
    assert result["knowledge"] is None and result["recent"] is None and result["summary"] == {"daily": []}


def test_knowledge_heatmap_matches_summary_and_retains_all_time_history(usage_db):
    start, end = T0 + timedelta(hours=15), T0 + timedelta(days=1)
    with psycopg.connect(usage_db) as c:
        prepare(c, "knowledge", task="old", at=start - timedelta(days=500))
        prepare(c, "knowledge", task="root", at=start, attempt_id="1")
        prepare(c, "knowledge", task="root", at=end, attempt_id="2")
        prepare(c, "online_knowledge", task="next-beijing-day", at=T0+timedelta(hours=17))
        prepare(c, "knowledge", task="excluded-end", at=end)
        prepare(c, "knowledge", task="foreign", owner=B, at=start)
        prepare(c, "monomer_md", task="different-module", at=start)
    with user_context(Identity(A)):
        stats = UsageStatistics(usage_db)
        daily = stats.knowledge_daily(start, end)
        full = stats.summary(start=start, end=end, module_group="knowledge", timezone="Asia/Shanghai")
        assert daily == [{"date": row["date"], "tasks": row["tasks"]} for row in full["daily"]]
        assert [row["tasks"] for row in daily] == [1, 1]
        names = {row["task_id"] for row in stats.activity(module_group="knowledge")["items"]}
        assert "knowledge:old" in names and "knowledge:foreign" not in names


def test_overlapping_schema_checks_share_only_current_probe_and_survive_waiter_cancellation():
    async def run():
        entered, release = Event(), Event()
        calls = []
        def probe():
            calls.append(1)
            entered.set()
            assert release.wait(3)
            return len(calls) != 1

        req = SimpleNamespace(method="GET", app=object())
        repo = SimpleNamespace(schema_ready=probe)
        with user_context(Identity(A)):
            a = asyncio.create_task(read_schema_ready(req, repo))
        assert await asyncio.to_thread(entered.wait, 3)
        with user_context(Identity(B)):
            b = asyncio.create_task(read_schema_ready(req, repo))
        await asyncio.sleep(0)
        a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await a
        release.set()
        assert await b is False and len(calls) == 1
        assert await read_schema_ready(req, repo) is True and len(calls) == 2
        def broken():
            raise RuntimeError("failed probe")
        repo.schema_ready = broken
        with pytest.raises(RuntimeError, match="failed probe"):
            await read_schema_ready(req, repo)
        repo.schema_ready = probe
        assert await read_schema_ready(req, repo) is True
    asyncio.run(run())


def test_writes_and_distinct_database_settings_never_share_a_read_probe():
    async def run():
        first_probe_started, release_first = Event(), Event()
        first_owner_settings = object()
        request = SimpleNamespace(method="GET", app=object())

        def probe():
            if not first_probe_started.is_set():
                first_probe_started.set()
                assert release_first.wait(5)
                return False
            return True

        repository = SimpleNamespace(schema_ready=probe)
        with user_context(Identity(A), first_owner_settings):
            first = asyncio.create_task(read_schema_ready(request, repository))
        assert await asyncio.to_thread(first_probe_started.wait, 3)
        try:
            with user_context(Identity(B), object()):
                assert await read_schema_ready(request, repository) is True
            with user_context(Identity(A), first_owner_settings):
                write_request = SimpleNamespace(method="POST", app=request.app)
                assert await read_schema_ready(write_request, repository) is True
        finally:
            release_first.set()
        assert await first is False

    asyncio.run(run())
