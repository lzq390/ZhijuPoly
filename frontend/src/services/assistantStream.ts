import { privateFetch } from "../auth/session";
import { confirmUsageResponse } from "../auth/usageAdmission";
import { API_BASE_URL, ApiRequestError } from "./api";
import { parseSseBlock, type SseEvent } from "./sse";

export type AssistantImages = { canvasImage?: Blob; userImage?: File };

async function streamErrorMessage(response: Response) {
  const data = await response.json().catch(() => null);
  return typeof data?.detail === "string"
    ? data.detail
    : `AI request failed with status ${response.status}`;
}

export async function streamAssistantRequest(
  route: "tg" | "workbench",
  payload: { messages: { role: "user" | "assistant"; content: string }[]; page_context?: unknown },
  onEvent: (event: SseEvent) => void,
  signal: AbortSignal,
  images?: AssistantImages,
  usageIntent?: string
) {
  const hasImages = Boolean(images?.canvasImage || images?.userImage);
  const form = hasImages ? new FormData() : null;
  if (form) {
    form.append("payload", JSON.stringify(payload));
    if (images?.canvasImage) form.append("canvas_image", images.canvasImage, `${route}-canvas.png`);
    if (images?.userImage) form.append("image", images.userImage);
  }
  const response = await privateFetch(
    `${API_BASE_URL}/assistant/${route}/chat/${hasImages ? "image-stream" : "stream"}`,
    {
      method: "POST",
      usageIntent,
      ...(form
        ? { body: form }
        : {
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
          }),
      signal
    }
  );
  if (!response.ok) {
    throw new ApiRequestError(response.status, await streamErrorMessage(response));
  }
  if (!response.body) {
    throw new Error("AI stream response did not include a body.");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let terminal = false;
  function deliver(event: SseEvent) {
    if (route === "workbench" && event.event === "error" && event.data.code === "workbench_capacity_released") {
      if (!event.data.operation_id || response.headers.get("X-Usage-Operation-ID") !== event.data.operation_id ||
          response.headers.get("X-Usage-State") === "unknown") {
        throw new Error("无法确认本次请求的用量回执，请重试原请求。");
      }
      // The error callback can throw. Retire only this confirmed ticket first.
      confirmUsageResponse(response);
    }
    onEvent(event);
    if (event.event === "done") confirmUsageResponse(response);
    return event.event === "done" || event.event === "error";
  }
  try {
    while (true) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      buffer = buffer.replace(/\r\n/g, "\n");
      let boundary = buffer.indexOf("\n\n");
      while (boundary >= 0) {
        const block = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const event = parseSseBlock(block);
        if (event && deliver(event)) {
          terminal = true;
          break;
        }
        boundary = buffer.indexOf("\n\n");
      }
      if (terminal) {
        await reader.cancel();
        return;
      }
      if (done) break;
    }
    const finalEvent = parseSseBlock(buffer.trim());
    if (finalEvent) terminal = deliver(finalEvent);
    if (!terminal && !signal.aborted) {
      throw new Error("AI stream ended before a terminal event.");
    }
  } finally {
    reader.releaseLock();
  }
}
