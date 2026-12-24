from __future__ import annotations

from contextvars import copy_context
from contextlib import closing
from io import BytesIO
from app.services.private_execution import bounded_stream, PrivateStreamingResponse
from app.services.assistant_entitlements import prepare_chat, wrap_chat
from app.services.assistant_completion import mark_assistant_result
from app.usage_context import mark_current_usage_outcome, retain_usage_execution, _status_for_exception

import json
import logging
import queue
from collections.abc import Iterable
import threading
from time import perf_counter
from uuid import uuid4

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from PIL import Image, UnidentifiedImageError
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.formparsers import MultiPartParser

from app.models import (
    AssistantChatStreamRequest,
    TgAssistantChatStreamRequest,
    TgAssistantGuideResponse,
    TgAssistantStatusResponse,
    WorkbenchAssistantRequest,
)
from app.services.assistant_chat import AssistantChatConfigError, AssistantChatModelError, stream_assistant_image_chat
from app.services.ai_client import clean_ai_provider_error, model_proxy_url
from app.postgres_database import PostgresUnavailableError
from app.services.assistant_orchestrator import stream_assistant_events
from app.services.postgres_smiles_to_iupac import find_iupac_smiles_matches_postgres
from app.services.image_recognition import validate_structure_image
from app.services.private_quotas import PrivateQuotaSettings
from app.services.workbench_assistant import workbench_events
from app.utils.exceptions import InvalidImageError
from app.services.tg_assistant import (
    TG_GUIDE_VERSION,
    TgAssistantEvent,
    TgAssistantImageInput,
    TgAssistantProviderError,
    build_tg_image_data_url,
    derive_tg_phase,
    get_tg_guide,
    sanitize_tg_context,
    stream_tg_assistant_events,
    tg_assistant_configured,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/assistant", tags=["assistant"])
POSTGRES_ONLY_DETAIL = "Postgres runtime is required; set STRUCTURED_DATA_BACKEND=postgres."
TG_ASSISTANT_HEARTBEAT_SECONDS = 15.0
TG_ASSISTANT_IMAGE_MIME_TYPES = ("image/png", "image/jpeg", "image/webp")
TG_ASSISTANT_DEFAULT_IMAGE_MAX_BYTES = 5 * 1024 * 1024

# Starlette otherwise rolls multipart files over 1 MiB into a temporary file.
# Keep every accepted default-size assistant image in memory; handlers still
# enforce their own byte limits before any model request is started.
if hasattr(MultiPartParser, "spool_max_size"):
    MultiPartParser.spool_max_size = max(  # type: ignore[attr-defined]
        MultiPartParser.spool_max_size,  # type: ignore[attr-defined]
        TG_ASSISTANT_DEFAULT_IMAGE_MAX_BYTES,
    )
if hasattr(MultiPartParser, "max_file_size"):
    MultiPartParser.max_file_size = max(
        MultiPartParser.max_file_size,
        TG_ASSISTANT_DEFAULT_IMAGE_MAX_BYTES,
    )


@router.get("/tg/status", response_model=TgAssistantStatusResponse)
def get_tg_assistant_status(request: Request) -> TgAssistantStatusResponse:
    settings = request.app.state.settings
    return TgAssistantStatusResponse(
        enabled=settings.tg_assistant_enabled,
        configured=tg_assistant_configured(
            api_key=settings.tg_assistant_api_key,
            base_url=settings.tg_assistant_base_url,
            model=settings.tg_assistant_model,
        ),
        image={
            "supported": True,
            "max_files": 2,
            "max_canvas_snapshots": 1,
            "max_user_upload_files": 1,
            "max_bytes": getattr(
                settings,
                "tg_assistant_image_max_bytes",
                TG_ASSISTANT_DEFAULT_IMAGE_MAX_BYTES,
            ),
            "max_total_bytes": 2 * getattr(
                settings,
                "tg_assistant_image_max_bytes",
                TG_ASSISTANT_DEFAULT_IMAGE_MAX_BYTES,
            ),
            "accepted_mime_types": list(TG_ASSISTANT_IMAGE_MIME_TYPES),
        },
    )


@router.get("/tg/guide", response_model=TgAssistantGuideResponse)
def get_tg_assistant_guide() -> TgAssistantGuideResponse:
    return get_tg_guide()


@router.post("/tg/chat/stream")
def stream_tg_chat(
    request_body: TgAssistantChatStreamRequest,
    request: Request,
) -> StreamingResponse:
    return _stream_tg_chat_response(request_body=request_body, request=request)


@router.post("/tg/chat/image-stream")
async def stream_tg_image_chat(
    request: Request,
    payload: str = Form(...),
    canvas_images: list[UploadFile] | None = File(default=None, alias="canvas_image"),
    images: list[UploadFile] | None = File(default=None, alias="image"),
) -> StreamingResponse:
    request_body, canvas_image, user_image = await _read_assistant_images(
        request, payload, canvas_images, images, TgAssistantChatStreamRequest,
        getattr(request.app.state.settings, "tg_assistant_image_max_bytes", TG_ASSISTANT_DEFAULT_IMAGE_MAX_BYTES),
    )
    return _stream_tg_chat_response(
        request_body=request_body, request=request, canvas_image=canvas_image, user_image=user_image,
    )


async def _read_assistant_images(request, payload, canvas_images, images, request_model, image_max_bytes):
    canvas_images = canvas_images or []
    images = images or []
    all_images = [*canvas_images, *images]
    raw_form = await request.form()
    if request_model is WorkbenchAssistantRequest and (
        len(raw_form.getlist("payload")) != 1 or set(raw_form.keys()) - {"payload", "canvas_image", "image"}
    ):
        for _, value in raw_form.multi_items():
            if isinstance(value, StarletteUploadFile):
                await value.close()
        raise HTTPException(status_code=422, detail="unexpected or duplicated workbench form field")
    unexpected_images = [
        value
        for key, value in raw_form.multi_items()
        if isinstance(value, StarletteUploadFile) and key not in {"canvas_image", "image"}
    ]
    if unexpected_images:
        for uploaded_image in [*all_images, *unexpected_images]:
            await uploaded_image.close()
        raise HTTPException(status_code=422, detail="unexpected image source field")
    if not all_images:
        raise HTTPException(status_code=422, detail="at least one image file is required")
    if len(canvas_images) > 1 or len(images) > 1 or len(all_images) > 2:
        for uploaded_image in all_images:
            await uploaded_image.close()
        raise HTTPException(
            status_code=422,
            detail="at most one canvas image and one user image are allowed",
        )
    try:
        request_body = request_model.model_validate_json(payload)
    except (ValidationError, ValueError) as exc:
        for uploaded_image in all_images:
            await uploaded_image.close()
        raise HTTPException(status_code=422, detail="invalid assistant payload") from exc
    if canvas_images and request_body.page_context is None:
        for uploaded_image in all_images:
            await uploaded_image.close()
        raise HTTPException(
            status_code=422,
            detail="canvas_image requires page_context authorization",
        )

    validated: list[tuple[bytes, str]] = []
    try:
        for uploaded_image in all_images:
            image_bytes = await uploaded_image.read(image_max_bytes + 1)
            detected_type, _suffix = validate_structure_image(
                image_bytes,
                content_type=uploaded_image.content_type,
                max_bytes=image_max_bytes,
            )
            if detected_type not in TG_ASSISTANT_IMAGE_MIME_TYPES:
                raise InvalidImageError("unsupported image type", status_code=415)
            validated.append((image_bytes, detected_type))
    except InvalidImageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    finally:
        for uploaded_image in all_images:
            await uploaded_image.close()

    if sum(len(image_bytes) for image_bytes, _ in validated) > image_max_bytes * 2:
        raise HTTPException(status_code=413, detail="combined image payload is too large")

    canvas_image = validated[0] if canvas_images else None
    user_image = validated[-1] if images else None

    return request_body, canvas_image, user_image


def _stream_tg_chat_response(
    *,
    request_body: TgAssistantChatStreamRequest,
    request: Request,
    canvas_image: tuple[bytes, str] | None = None,
    user_image: tuple[bytes, str] | None = None,
) -> StreamingResponse:
    attached = [(image, source) for image, source in ((canvas_image, "canvas"), (user_image, "user")) if image is not None]
    operation = prepare_chat(request, request_body, "tg_assistant",
        images=[image for image, _ in attached], image_sources=[source for _, source in attached], lookup_only=True)
    if operation is not None and operation.replay is not None:
        return PrivateStreamingResponse(operation.replay_frames(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **operation.headers})
    settings = request.app.state.settings
    configured = tg_assistant_configured(
        api_key=settings.tg_assistant_api_key,
        base_url=settings.tg_assistant_base_url,
        model=settings.tg_assistant_model,
    )
    if not settings.tg_assistant_enabled:
        if operation is not None:
            operation.abort()
        raise HTTPException(status_code=503, detail="Tg assistant is disabled")
    if not configured:
        if operation is not None:
            operation.abort()
        raise HTTPException(status_code=503, detail="Tg assistant is not configured")

    request_id = uuid4().hex
    request_bytes = len(request_body.model_dump_json().encode("utf-8"))
    image_inputs: list[TgAssistantImageInput] = []
    if canvas_image is not None:
        image_inputs.append(
            TgAssistantImageInput(
                source="canvas",
                data_url=build_tg_image_data_url(canvas_image[0], canvas_image[1]),
            )
        )
    if user_image is not None:
        image_inputs.append(
            TgAssistantImageInput(
                source="user",
                data_url=build_tg_image_data_url(user_image[0], user_image[1]),
            )
        )
    image_attached = bool(image_inputs)
    context_payload, trimmed_fields, context_bytes = sanitize_tg_context(
        request_body.page_context,
        image_inputs=image_inputs,
    )
    phase = derive_tg_phase(request_body.page_context)
    operation = prepare_chat(request, request_body, "tg_assistant",
        images=[image for image, _ in attached], image_sources=[source for _, source in attached])

    def events() -> Iterable[str]:
        started_at = perf_counter()
        first_token_at: float | None = None
        first_summary_at: float | None = None
        summary_started_at: dict[str, float] = {}
        summary_done_at: dict[str, float] = {}
        route_ms: float | None = None
        terminal = "disconnect"
        terminal_sent = False
        action_types: set[str] = set()
        event_queue: queue.Queue[TgAssistantEvent | BaseException | None] = queue.Queue()
        cancelled = threading.Event()
        dispatch_gate = threading.Event() if operation is not None else None
        dispatch_allowed = False

        def note_route_complete(elapsed_ms: float) -> None:
            nonlocal route_ms
            route_ms = round(elapsed_ms, 1)

        def worker() -> None:
            try:
                if dispatch_gate is not None:
                    dispatch_gate.wait()
                    if not dispatch_allowed:
                        return
                with closing(wrap_chat(stream_tg_assistant_events(
                    messages=request_body.messages,
                    page_context=request_body.page_context,
                    api_key=settings.tg_assistant_api_key,
                    base_url=settings.tg_assistant_base_url,
                    model=settings.tg_assistant_model,
                    proxy_url=model_proxy_url(settings),
                    image_inputs=image_inputs,
                    reasoning_effort=getattr(
                        settings,
                        "tg_assistant_reasoning_effort",
                        "medium",
                    ),
                    transport=getattr(settings, "tg_assistant_transport", "auto"),
                    cancelled=cancelled.is_set,
                    on_route_complete=note_route_complete,
                ), operation)) as stream:
                    for event in stream:
                        if cancelled.is_set():
                            break
                        event_queue.put(event)
            except BaseException as exc:  # passed back to the response generator
                if not cancelled.is_set():
                    event_queue.put(exc)
            finally:
                try:
                    if not cancelled.is_set():
                        event_queue.put(None)
                finally:
                    worker_usage_retention.release()

        yield _sse(
            "meta",
            {
                "request_id": request_id,
                "guide_version": TG_GUIDE_VERSION,
                "context_attached": context_payload is not None,
                "context_trimmed": trimmed_fields,
                "image_attached": image_attached,
                "image_count": len(image_inputs),
                "canvas_image_attached": canvas_image is not None,
                "user_image_attached": user_image is not None,
            },
        )
        context = copy_context()
        worker_usage_retention = retain_usage_execution()
        thread = threading.Thread(target=lambda: context.run(worker), name=f"tg-assistant-{request_id[:8]}", daemon=True)
        try:
            if operation is not None:
                operation.dispatch()
            thread.start()
        except BaseException:
            try:
                if operation is not None and operation.operation["state"] == "dispatching":
                    # Even an ambiguous Thread.start exception cannot execute:
                    # our worker has not been allowed past the closed gate.
                    operation.dispatch_rejected_before_execution()
            finally:
                if dispatch_gate is not None:
                    dispatch_gate.set()
                worker_usage_retention.release()
            raise
        else:
            dispatch_allowed = True
            if dispatch_gate is not None:
                dispatch_gate.set()
        try:
            while True:
                try:
                    item = event_queue.get(timeout=TG_ASSISTANT_HEARTBEAT_SECONDS)
                except queue.Empty:
                    yield ": heartbeat\n\n"
                    continue
                if item is None:
                    if not terminal_sent:
                        terminal = "incomplete_stream"
                        mark_current_usage_outcome("interrupted")
                        terminal_sent = True
                        yield _sse(
                            "error",
                            {
                                "request_id": request_id,
                                "code": "incomplete_stream",
                                "message": "AI 响应未完整结束，请重试。",
                                "retryable": True,
                            },
                        )
                    break
                if isinstance(item, BaseException):
                    raise item
                if item.event == "token" and first_token_at is None:
                    first_token_at = perf_counter()
                if item.event == "reasoning_summary_delta" and first_summary_at is None:
                    first_summary_at = perf_counter()
                if item.event == "reasoning_summary_delta":
                    summary_phase = item.payload.get("phase")
                    if summary_phase in {"intent", "answer"}:
                        summary_started_at.setdefault(str(summary_phase), perf_counter())
                if item.event == "reasoning_summary_done":
                    summary_phase = item.payload.get("phase")
                    if summary_phase in {"intent", "answer"}:
                        summary_done_at[str(summary_phase)] = perf_counter()
                if item.event == "action_proposal":
                    operations = item.payload.get("operations")
                    if isinstance(operations, list):
                        action_types.update(
                            str(operation.get("type"))
                            for operation in operations
                            if isinstance(operation, dict) and operation.get("type")
                        )
                if item.event in {"done", "error"}:
                    if terminal_sent:
                        continue
                    terminal_sent = True
                    terminal = item.event
                    if item.event == "error":
                        mark_current_usage_outcome("failed")
                yield _sse(item.event, item.payload)
                if terminal_sent:
                    break
        except HTTPException as exc:
            mark_current_usage_outcome("rejected" if 400 <= exc.status_code < 500 else _status_for_exception(exc))
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            capacity = detail.get("code") if exc.status_code == 429 else None
            if capacity in {"user_capacity", "channel_capacity"}:
                terminal = capacity
                message = ("此计算通道已有未完成任务。" if capacity == "user_capacity"
                           else "计算通道繁忙，请稍后重试。")
            else:
                terminal = "internal_error"
                message = "AI 助手发生内部错误，请稍后重试。"
            terminal_sent = True
            yield _sse("error", {"request_id": request_id, "code": terminal,
                                 "message": message, "retryable": True})
        except TgAssistantProviderError:
            mark_current_usage_outcome("failed")
            terminal = "provider_error"
            terminal_sent = True
            logger.warning("Tg assistant provider failure request_id=%s code=provider_error", request_id)
            yield _sse(
                "error",
                {
                    "request_id": request_id,
                    "code": "provider_error",
                    "message": "AI 服务暂时无法完成请求，请稍后重试。",
                    "retryable": True,
                },
            )
        except Exception:
            mark_current_usage_outcome("failed")
            terminal = "internal_error"
            terminal_sent = True
            logger.exception("Tg assistant stream failed request_id=%s", request_id)
            yield _sse(
                "error",
                {
                    "request_id": request_id,
                    "code": "internal_error",
                    "message": "AI 助手发生内部错误，请稍后重试。",
                    "retryable": True,
                },
            )
        finally:
            if terminal == "disconnect":
                mark_current_usage_outcome("interrupted")
            cancelled.set()
            elapsed = perf_counter() - started_at
            first_token_ms = (
                round((first_token_at - started_at) * 1000, 1) if first_token_at is not None else None
            )
            first_summary_ms = (
                round((first_summary_at - started_at) * 1000, 1)
                if first_summary_at is not None
                else None
            )
            attached_images = [image for image in (canvas_image, user_image) if image is not None]
            intent_reasoning_ms = (
                round((summary_done_at["intent"] - summary_started_at["intent"]) * 1000, 1)
                if "intent" in summary_started_at and "intent" in summary_done_at
                else None
            )
            answer_reasoning_ms = (
                round((summary_done_at["answer"] - summary_started_at["answer"]) * 1000, 1)
                if "answer" in summary_started_at and "answer" in summary_done_at
                else None
            )
            logger.info(
                "Tg assistant request request_id=%s phase=%s request_bytes=%s "
                "context_bytes=%s context_attached=%s trimmed=%s image_attached=%s "
                "image_count=%s canvas_image_attached=%s user_image_attached=%s "
                "image_bytes=%s image_mime=%s route_ms=%s first_summary_ms=%s first_token_ms=%s "
                "intent_reasoning_ms=%s answer_reasoning_ms=%s "
                "total_ms=%.1f terminal=%s action_types=%s",
                request_id,
                phase,
                request_bytes,
                context_bytes,
                context_payload is not None,
                bool(trimmed_fields),
                image_attached,
                len(attached_images),
                canvas_image is not None,
                user_image is not None,
                sum(len(image[0]) for image in attached_images),
                ",".join(image[1] for image in attached_images) or "none",
                route_ms,
                first_summary_ms,
                first_token_ms,
                intent_reasoning_ms,
                answer_reasoning_ms,
                elapsed * 1000,
                terminal,
                ",".join(sorted(action_types)) or "none",
            )

    return PrivateStreamingResponse(
        wrap_chat(events(), operation, producer=False),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **(operation.headers if operation is not None else {}),
        },
    )


@router.post("/chat/stream")
def stream_chat(
    request_body: AssistantChatStreamRequest,
    request: Request,
) -> StreamingResponse:
    settings = request.app.state.settings
    if settings.structured_data_backend != "postgres":
        raise HTTPException(status_code=503, detail=POSTGRES_ONLY_DETAIL)

    operation = prepare_chat(request, request_body)

    def events() -> Iterable[str]:
        try:
            def iupac_match_finder(text: str):
                with request.app.state.postgres_connection_factory(settings.pi_postgres_dsn) as connection:
                    return find_iupac_smiles_matches_postgres(connection, text)

            with closing(stream_assistant_events(
                messages=request_body.messages,
                modules=request_body.context.modules,
                active_module=request_body.context.active_module,
                api_key=settings.assistant_api_key,
                base_url=settings.assistant_base_url,
                model=settings.assistant_model,
                model_enabled=settings.model_enabled,
                model_dir=settings.model_dir_path,
                proxy_url=model_proxy_url(settings),
                **({"transport": settings.assistant_transport}
                   if getattr(settings, "assistant_transport", "chat_completions") != "chat_completions" else {}),
                iupac_match_finder=iupac_match_finder,
            )) as stream:
                for event in stream:
                    yield _sse(event.event, event.payload)
        except AssistantChatConfigError as exc:
            mark_current_usage_outcome("failed")
            yield _sse("error", {"detail": str(exc)})
        except PostgresUnavailableError as exc:
            mark_current_usage_outcome("failed")
            yield _sse("error", {"detail": str(exc)})
        except AssistantChatModelError as exc:
            mark_current_usage_outcome("failed")
            yield _sse("error", {"detail": f"Assistant model call failed: {_safe_error_detail(str(exc))}"})
        except Exception:
            mark_current_usage_outcome("failed")
            logger.exception("Assistant chat stream failed")
            yield _sse("error", {"detail": "Assistant chat failed. Check backend logs for details."})

    return PrivateStreamingResponse(
        wrap_chat(events(), operation),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **(operation.headers if operation is not None else {}),
        },
    )


@router.post("/chat/image-stream")
async def stream_image_chat(
    request: Request,
    payload: str = Form(...),
    image: UploadFile = File(...),
) -> StreamingResponse:
    settings = request.app.state.settings

    try:
        request_body = AssistantChatStreamRequest.model_validate_json(payload)
    except (ValidationError, ValueError) as exc:
        await image.close()
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        image_bytes = await image.read(settings.assistant_image_max_bytes + 1)
        detected_type, _suffix = validate_structure_image(
            image_bytes,
            content_type=image.content_type,
            max_bytes=settings.assistant_image_max_bytes,
        )
    except InvalidImageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    finally:
        await image.close()

    operation = prepare_chat(request, request_body, images=[(image_bytes, detected_type)])

    @bounded_stream("ai")
    def events() -> Iterable[str]:
        full_message: list[str] = []
        try:
            for token in stream_assistant_image_chat(
                messages=request_body.messages,
                modules=request_body.context.modules,
                active_module=request_body.context.active_module,
                image_bytes=image_bytes,
                content_type=detected_type,
                api_key=settings.assistant_api_key,
                base_url=settings.assistant_base_url,
                model=settings.assistant_model,
                proxy_url=model_proxy_url(settings),
                **({"transport": settings.assistant_transport}
                   if getattr(settings, "assistant_transport", "chat_completions") != "chat_completions" else {}),
            ):
                full_message.append(token)
                yield _sse("token", {"content": token})
            mark_assistant_result(validated=bool("".join(full_message).strip()))
            yield _sse("done", {"message": "".join(full_message)})
        except AssistantChatConfigError as exc:
            mark_current_usage_outcome("failed")
            yield _sse("error", {"detail": str(exc)})
        except PostgresUnavailableError as exc:
            mark_current_usage_outcome("failed")
            yield _sse("error", {"detail": str(exc)})
        except AssistantChatModelError as exc:
            mark_current_usage_outcome("failed")
            yield _sse("error", {"detail": f"Assistant model call failed: {_safe_error_detail(str(exc))}"})
        except Exception:
            mark_current_usage_outcome("failed")
            logger.exception("Assistant image chat stream failed")
            yield _sse("error", {"detail": "Assistant image chat failed. Check backend logs for details."})

    return PrivateStreamingResponse(
        wrap_chat(events, operation),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **(operation.headers if operation is not None else {}),
        },
    )


def _sse(event: str, payload: dict[str, object]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _safe_error_detail(detail: str) -> str:
    return clean_ai_provider_error(AssistantChatModelError(detail))


@router.get("/workbench/status", response_model=TgAssistantStatusResponse)
def workbench_status(request: Request):
    settings = request.app.state.settings
    size = min(settings.assistant_image_max_bytes, TG_ASSISTANT_DEFAULT_IMAGE_MAX_BYTES)
    return TgAssistantStatusResponse(
        enabled=True,
        # Both intent classification and answers require the Responses API.
        configured=(getattr(settings, "assistant_transport", None) == "responses"
                    and tg_assistant_configured(api_key=settings.assistant_api_key,
                                                base_url=settings.assistant_base_url, model=settings.assistant_model)),
        image={"supported": True, "max_files": 2, "max_canvas_snapshots": 1, "max_user_upload_files": 1,
               "max_bytes": size, "max_total_bytes": 2 * size, "accepted_mime_types": list(TG_ASSISTANT_IMAGE_MIME_TYPES)},
    )


@router.post("/workbench/chat/stream")
def stream_workbench_chat(request_body: WorkbenchAssistantRequest, request: Request):
    return _workbench_response(request_body, request, [])


@router.post("/workbench/chat/image-stream")
async def stream_workbench_images(
    request: Request, payload: str = Form(...),
    canvas_images: list[UploadFile] | None = File(default=None, alias="canvas_image"),
    images: list[UploadFile] | None = File(default=None, alias="image"),
):
    size = min(request.app.state.settings.assistant_image_max_bytes, TG_ASSISTANT_DEFAULT_IMAGE_MAX_BYTES)
    body, canvas, user = await _read_assistant_images(request, payload, canvas_images, images, WorkbenchAssistantRequest, size)
    if canvas:
        state = body.page_context.structure
        if (canvas[1] != "image/png" or state.view_mode != "2d" or not state.editor_ready or state.busy
                or state.canvas_dirty or state.draft_state != "synced"):
            raise HTTPException(422, "canvas_image must be a synchronized, authorized 2D PNG snapshot")
    tagged = [(source, image) for source, image in (("canvas", canvas), ("user", user)) if image]
    # Keep image verification and synchronous entitlement lookups off the ASGI
    # loop, like the regular (sync) workbench endpoint.
    return await run_in_threadpool(_workbench_response, body, request, tagged)


def _workbench_response(body, request, images):
    if len(body.model_dump_json()) > PrivateQuotaSettings.from_environment().model_input_characters:
        raise HTTPException(413, "workbench context exceeds input limit")
    for _, (data, _) in images:
        try:
            with Image.open(BytesIO(data)) as image:
                if image.width * image.height > 20_000_000:
                    raise HTTPException(413, "assistant image is too large")
                image.verify()
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError):
            raise HTTPException(422, "assistant image data is invalid") from None
    settings = request.app.state.settings
    attachments = {"images": [image for _, image in images], "image_sources": [source for source, _ in images]}
    replay = prepare_chat(request, body, "assistant", lookup_only=True, **attachments)
    headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    if replay and replay.replay is not None:
        return PrivateStreamingResponse(replay.replay_frames(), media_type="text/event-stream", headers={**headers, **replay.headers})
    if not workbench_status(request).configured:
        raise HTTPException(503, "workbench assistant is not configured")
    operation = prepare_chat(request, body, "assistant", **attachments)

    @bounded_stream("ai")
    def produce():
        with closing(workbench_events(body, images, settings)) as stream:
            for kind, payload in stream:
                yield _sse(kind, payload)

    def events():
        yield _sse("meta", {"request_id": uuid4().hex, "context_attached": body.page_context is not None,
                            "canvas_image_attached": any(source == "canvas" for source, _ in images),
                            "user_image_attached": any(source == "user" for source, _ in images)})
        stream = None
        try:
            # bounded_stream acquires admission synchronously. A later 429
            # from pulling the iterator is not proof of non-execution.
            stream = produce()
            with closing(stream):
                yield from stream
        except HTTPException as exc:
            mark_current_usage_outcome("rejected" if exc.status_code < 500 else "failed")
            if (stream is None and operation is not None and exc.status_code == 429
                    and isinstance(exc.detail, dict) and exc.detail.get("code") in {"user_capacity", "channel_capacity"}):
                operation.abort(workbench_capacity=True)
                if operation.replay is not None:
                    yield from operation.replay_frames()
                    return
            yield _sse("error", {"code": "admission_error", "message": "当前无法继续此请求，请检查账号或稍后重试。"})
        except Exception as exc:
            mark_current_usage_outcome("failed")
            logger.warning("Workbench assistant failed (%s)", type(exc).__name__)
            yield _sse("error", {"code": "provider_error", "message": "模型未能完成本次请求，请重试。"})

    return PrivateStreamingResponse(wrap_chat(events, operation), media_type="text/event-stream",
                                    headers={**headers, **(operation.headers if operation else {})})
