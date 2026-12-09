"""The authenticated member's overview. Independent sources retain their own availability."""
import asyncio
from datetime import datetime
import logging

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.auth.context import current_owner_id
from app.routers import knowledge, monomer_dft, monomer_md, monomer_polymerization_batch, polymer_md, structure_library, usage
from app.services import structure_library as library

router = APIRouter(prefix="/api/v1/overview", tags=["overview"])
logger = logging.getLogger("nexpoly.overview")
PAGE_SIZE = 100
TASK_FIELDS = frozenset(("job_id", "status", "created_at", "updated_at", "finished_at", "protocol", "run_mode",
                         "progress_percent", "progress_stage", "stage", "quality_status", "calculation_type", "target_class"))


def _structures(request):
    with structure_library.database(request) as connection:
        return library.list_records(connection, current_owner_id(), "", PAGE_SIZE, None, overview=True)


def _task_page(page):
    # Keep cursor, total, and every row. Fields such as artifact metadata and SMILES
    # are unused on the overview and can dominate a full job-list response.
    pagination = ("total", "page", "page_size", "next_offset")
    if hasattr(page, "model_dump"):
        fields = {**dict.fromkeys(TASK_FIELDS, True), "scientific_request": {"calculation"}}
        page = page.model_dump(include={**dict.fromkeys(pagination, True), "items": {"__all__": fields}})
    items = []
    for item in page["items"]:
        row = {key: item[key] for key in TASK_FIELDS if key in item}
        spec = item.get("scientific_request")
        if isinstance(spec, dict):
            row["scientific_request"] = {"calculation": spec.get("calculation")}
        items.append(row)
    return {**{key: page[key] for key in pagination if key in page}, "items": items}


def _daily(request, start, end):
    stats = usage._ready(request)
    return {"daily": stats.knowledge_daily(start, end), "coverage": {"warnings": usage._coverage(request)["warnings"]}}


def _recent(request):
    stats = usage._ready(request)
    recent = stats.activity(module_group="knowledge", offset=0, limit=25)
    fields = ("module", "task_id", "status", "submitted_at", "updated_at")
    return {"items": [{key: row[key] for key in fields} for row in recent["items"]],
            "warnings": usage.activity_warnings(request)}


@router.get("")
async def member_overview(request: Request, start: datetime, end: datetime):
    current_owner_id()
    start, end = usage._range(start, end)
    # At most three source reads per accepted request. No cross-user data cache
    # or shared transaction/connection across the concurrently running sources.
    slots = asyncio.Semaphore(3)

    async def read(name, reader, *args, task_page=False, **kwargs):
        async with slots:
            try:
                result = await reader(*args, **kwargs)
                return _task_page(result) if task_page else result
            except HTTPException:
                return None
            except Exception:
                logger.warning("overview_source_unavailable source=%s", name)
                return None

    structures, md, dft, polymer, batch, sources, daily, recent = await asyncio.gather(
        read("structures", run_in_threadpool, _structures, request),
        read("monomer_md", monomer_md.list_monomer_md_jobs, request, run_mode="formal", active_only=False,
             include_result=False, protocol=None, job_status=None, page=1, page_size=PAGE_SIZE, task_page=True),
        read("monomer_dft", monomer_dft.list_jobs, request, page=1, page_size=PAGE_SIZE, task_page=True),
        read("polymer_md", polymer_md.list_jobs, request, page=1, page_size=PAGE_SIZE, view="overview", task_page=True),
        read("polymerization_batch", monomer_polymerization_batch.list_jobs, request, offset=0, limit=PAGE_SIZE, task_page=True),
        read("knowledge", knowledge.get_knowledge_sources, request),
        read("daily", run_in_threadpool, _daily, request, start, end),
        read("recent", run_in_threadpool, _recent, request),
    )
    return {"structures": structures, "tasks": {"monomerMd": md, "monomerDft": dft, "polymerMd": polymer,
                                                "polymerizationBatch": batch},
            "knowledge": sources, "summary": daily, "recent": recent}
