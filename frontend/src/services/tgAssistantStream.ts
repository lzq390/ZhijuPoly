import type { TgAssistantStreamRequest } from "../types";
import { streamAssistantRequest, type AssistantImages } from "./assistantStream";
import type { SseEvent } from "./sse";
export { parseSseBlock as parseTgAssistantSseBlock } from "./sse";

export type TgAssistantSseEvent = SseEvent;
export type TgAssistantImageAttachments = AssistantImages;

export function streamTgAssistant(
  payload: TgAssistantStreamRequest,
  onEvent: (event: SseEvent) => void,
  signal: AbortSignal,
  images?: AssistantImages,
  usageIntent?: string
) {
  return streamAssistantRequest("tg", payload, onEvent, signal, images, usageIntent);
}
