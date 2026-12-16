from __future__ import annotations

from app.services.entitlement_sync import entitled_sync

from contextlib import asynccontextmanager
from dataclasses import asdict
from time import monotonic
from uuid import UUID
from starlette.concurrency import run_in_threadpool

from fastapi import APIRouter, Header, HTTPException, Request

from app.auth.context import current_identity, current_owner_id
from app.task_control import authorize_prediction_start
from app.services import prediction_queue as rf

from app.models import PredictRequest, PredictResponse
from app.services.predictor import get_available_properties, predict as predict_properties
from app.utils.exceptions import InvalidSmilesError, ModelArtifactError, UnsupportedPredictionPropertyError


router = APIRouter(prefix="/api/v1", tags=["predict"])


def confirm_http_identity(request: Request):
    identity = current_identity()
    session = request.app.state.auth.resolve(request.state.auth_token)
    if not session or str(session["session_id"]) != identity.session_id or str(session["user_id"]) != identity.user_id:
        raise HTTPException(401, {"code":"prediction_session_expired", "message":"登录已失效，排队的性质预测已停止。"})
    if session["must_change_password"]:
        raise HTTPException(403, {"code":"password_change_required", "message":"请先修改初始密码。"})


@asynccontextmanager
async def prepare_prediction(request: Request, arguments):
    queue = rf.prediction_queue
    if queue is None:
        yield
        return
    owner = current_owner_id()
    slot = queue.register(owner, arguments.get("x_prediction_request_id"))
    try:
        await queue.wait_http(slot, request)
        def confirm_access():
            before = monotonic()
            confirm_http_identity(request)
            if not authorize_prediction_start(owner):
                raise HTTPException(403, "此账号已无法使用性质预测。")
            if slot.timings is not None:
                slot.timings.dispatch_auth_ms = (monotonic() - before) * 1000
                slot.timings.authorization_ms += slot.timings.dispatch_auth_ms
        await run_in_threadpool(confirm_access)
        request.state.prediction_slot = slot
        yield
    finally:
        queue.release(slot)


def predict_for_request(request: Request, smiles: str, properties: list[str]) -> dict[str, float]:
    """Run after HTTP admission, including a new session check after any compute wait."""
    slot = getattr(request.state, "prediction_slot", None)
    model_dir = request.app.state.settings.model_dir_path
    if slot is None:
        return predict_properties(smiles, properties, model_dir=model_dir)
    try:
        if slot.timings is None:
            confirm_http_identity(request)
            return predict_properties(smiles, properties, model_dir=model_dir, slot=slot)
        return predict_properties(
            smiles, properties, model_dir=model_dir, slot=slot,
            confirm_session=lambda: confirm_http_identity(request),
        )
    finally:
        # Free the RF dispatch place before any later database work in this request.
        rf.prediction_queue.finish_compute(slot)


@router.post("/predict", response_model=PredictResponse, response_model_exclude_none=True)
@entitled_sync("predict", prepare=prepare_prediction)
async def predict(request_body: PredictRequest, request: Request,
                  x_prediction_request_id: UUID | None = Header(default=None)) -> PredictResponse:
    slot = getattr(request.state, "prediction_slot", None)
    started_at = slot.submitted if slot is not None else monotonic()
    settings = request.app.state.settings

    if not settings.model_enabled:
        raise HTTPException(status_code=503, detail="prediction service is disabled")

    timings = {}
    try:
        available_properties = set(get_available_properties(settings.model_dir_path))
        invalid = [value for value in request_body.properties if value not in available_properties]
        if invalid:
            raise UnsupportedPredictionPropertyError(
                "unsupported prediction properties: " + ", ".join(invalid)
            )

        compute_started = monotonic()
        predictions = await run_in_threadpool(
            predict_for_request, request, request_body.smiles, request_body.properties,
        )
        if slot is not None:
            timings = {"queue_wait_ms":(slot.started - slot.submitted) * 1000,
                       "execution_ms":(monotonic() - compute_started) * 1000}
            if slot.timings is not None:
                timings.update(asdict(slot.timings))
    except (InvalidSmilesError, UnsupportedPredictionPropertyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ModelArtifactError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return PredictResponse(
        predictions=predictions,
        query_time_ms=(monotonic() - started_at) * 1000,
        **timings,
    )


@router.get("/predict/queue/{request_id}")
async def queue_status(request_id: UUID):
    queue = rf.prediction_queue
    return queue.status(current_owner_id(), request_id) if queue else {"state":"disabled"}


@router.delete("/predict/queue/{request_id}")
async def cancel_queued(request_id: UUID):
    queue = rf.prediction_queue
    if queue is None or not queue.cancel(current_owner_id(), request_id):
        raise HTTPException(409, {"code":"prediction_not_queued", "message":"当前请求已离开等待队列。"})
    return {"state":"cancelled"}
