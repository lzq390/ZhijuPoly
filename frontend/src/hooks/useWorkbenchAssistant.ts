import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { getSession, getSessionEpoch, onSessionRetired } from "../auth/session";
import { UsageOperationError } from "../auth/usageAdmission";
import { randomId } from "../auth/randomId";
import { requestServiceAccess } from "../auth/guestAccess";
import { ApiRequestError } from "../services/api";
import { streamAssistantRequest, type AssistantImages } from "../services/assistantStream";
import {
  readWorkbenchProposal, type WorkbenchAssistantAdapter, type WorkbenchPageContext,
  type WorkbenchProposal
} from "../services/workbenchAssistant";

type Message = { role: "user" | "assistant"; content: string };
type Request = { messages: Message[]; page_context?: WorkbenchPageContext };
type Card = { proposal: WorkbenchProposal; state: "pending" | "applying" | "applied" | "ignored" | "expired" | "failed" | "undone"; detail?: string; undoRevision?: string };
export type WorkbenchTurn = {
  id: string; question: string; answer: string;
  status: "working" | "complete" | "error" | "stopped";
  stage?: string; notice?: string; attachment?: string; canvasAttachment?: string; cards: Card[];
  canRefill?: boolean;
};
type Selection = { attachCanvas: boolean; file?: File };
type Attempt = { id: string; messages: Message[]; selection: Selection; request?: Request; images?: AssistantImages; warning?: string };

const HISTORY_KEY = "nexpoly.assistant.workbench.history.v1";
const MAX_TURNS = 15;
// PrivateQuotaSettings defaults to 80,000 serialized characters. Leave room for
// server normalization of omitted fields and timestamp precision.
const REQUEST_CHARACTER_BUDGET = 80_000 - 64;

function prepareRequest(messages: Message[], context?: WorkbenchPageContext): Request {
  const payload = { messages, ...(context ? { page_context: context } : {}) };
  while (payload.messages.length > 1 && JSON.stringify(payload).length > REQUEST_CHARACTER_BUDGET) {
    payload.messages = payload.messages.slice(2);
  }
  return payload;
}

class WorkbenchCapacityReleased extends Error {}

function canRetryRequest(error: unknown) {
  if (error instanceof UsageOperationError || error instanceof WorkbenchCapacityReleased) return false;
  if (error instanceof ApiRequestError) return error.status >= 500 || [408, 429].includes(error.status);
  return true;
}

const processLabels: Record<string, string> = {
  analyzing_structure: "正在分析结构", composing_answer: "正在组织回答"
};
function canvasAttachmentLabel(context?: WorkbenchPageContext, image?: Blob) {
  if (!context) return undefined;
  if (image) return context.structure.smiles ? "已附二维图和 SMILES" : "已附二维图";
  return context.structure.smiles ? "仅附 SMILES" : "仅附画板状态";
}

function owner() {
  const { user, session_id } = getSession();
  return user && session_id ? JSON.stringify([user.id, session_id]) : null;
}
function loadHistory(): WorkbenchTurn[] {
  try {
    const data = JSON.parse(sessionStorage.getItem(HISTORY_KEY) ?? "null");
    if (!owner() || data?.owner !== owner() || !Array.isArray(data.turns)) return [];
    return data.turns.slice(-MAX_TURNS).flatMap((t: WorkbenchTurn) =>
      t && typeof t.id === "string" && typeof t.question === "string" && typeof t.answer === "string"
        ? [{ id: t.id, question: t.question, answer: t.answer, status: "complete" as const, cards: [] }] : []);
  } catch { return []; }
}

export function useWorkbenchAssistant(active: boolean, adapter: WorkbenchAssistantAdapter) {
  const [turns, setTurns] = useState<WorkbenchTurn[]>(loadHistory);
  const [busy, setBusy] = useState(false);
  const [retryId, setRetryId] = useState<string | null>(null);
  const controller = useRef<AbortController | null>(null);
  const action = useRef<AbortController | null>(null);
  const attempt = useRef<Attempt | null>(null);
  const live = useRef(active);
  const startingEpoch = useRef(getSessionEpoch());

  const update = useCallback((id: string, change: (turn: WorkbenchTurn) => WorkbenchTurn) => {
    setTurns(items => items.map(t => t.id === id ? change(t) : t));
  }, []);
  const stop = useCallback(() => {
    controller.current?.abort();
    controller.current = null;
    setBusy(false);
    setTurns(items => items.map(t => t.status === "working" ? { ...t, status: "stopped", stage: undefined, cards: [] } : t));
  }, []);
  const reset = useCallback(() => {
    stop();
    action.current?.abort();
    action.current = null;
    attempt.current = null;
    setRetryId(null);
    setTurns([]);
    try { sessionStorage.removeItem(HISTORY_KEY); } catch { /* Memory-only storage. */ }
  }, [stop]);

  useLayoutEffect(() => {
    live.current = active;
    if (!active) {
      stop();
      action.current?.abort();
      action.current = null;
      attempt.current = null;
      setRetryId(null);
      setTurns(items => items.map(t => ({ ...t, cards: t.cards.map(card =>
        card.state === "pending" || card.state === "applying" || card.undoRevision
          ? { ...card, state: "expired", undoRevision: undefined, detail: "已离开结构工作台，请重新生成建议。" } : card) })));
    }
    return () => {
      live.current = false;
      controller.current?.abort();
      action.current?.abort();
    };
  }, [active, stop]);
  useEffect(() => onSessionRetired(reset), [reset]);
  useEffect(() => {
    const currentOwner = owner();
    if (!currentOwner || startingEpoch.current !== getSessionEpoch()) return;
    const textOnly = turns.filter(t => t.status === "complete").map(({ id, question, answer }) => ({ id, question, answer }));
    try {
      if (textOnly.length) sessionStorage.setItem(HISTORY_KEY, JSON.stringify({ owner: currentOwner, turns: textOnly }));
      else sessionStorage.removeItem(HISTORY_KEY);
    } catch { /* Storage may be disabled or full; retain the in-memory conversation. */ }
  }, [turns]);

  async function run(sent: Attempt) {
    if (controller.current || action.current || !live.current || startingEpoch.current !== getSessionEpoch() || !requestServiceAccess()) return;
    const abort = new AbortController();
    controller.current = abort;
    const current = () => live.current && controller.current === abort && !abort.signal.aborted && startingEpoch.current === getSessionEpoch();
    setBusy(true);
    setRetryId(null);
    attempt.current = sent;
    update(sent.id, t => ({ ...t, status: "working", stage: sent.selection.attachCanvas ? "正在读取画板" : "正在准备请求", answer: "", notice: undefined, cards: [] }));
    try {
      // Reuse the exact payload and files for an explicit retry of the same usage intent.
      if (!sent.request) {
        const capture = sent.selection.attachCanvas ? await adapter.captureContext(abort.signal) : undefined;
        if (!current()) return;
        sent.request = prepareRequest(sent.messages, capture?.context);
        sent.images = { canvasImage: capture?.canvasImage, userImage: sent.selection.file };
        sent.warning = capture?.warning;
      }
      update(sent.id, t => ({ ...t, notice: sent.warning,
        canvasAttachment: canvasAttachmentLabel(sent.request?.page_context, sent.images?.canvasImage) }));
      const cards: Card[] = [];
      await streamAssistantRequest("workbench", sent.request, event => {
        if (!current()) return;
        const { data } = event;
        if (event.event === "token" && typeof data.content === "string") {
          const content = data.content;
          update(sent.id, t => ({ ...t, answer: t.answer + content, stage: "正在生成回答" }));
        } else if (event.event === "stage" && typeof data.code === "string" && processLabels[data.code]) {
          const stage = processLabels[data.code];
          update(sent.id, t => ({ ...t, stage }));
        } else if (event.event === "action_proposal" || event.event === "navigation") {
          const proposal = readWorkbenchProposal(event, sent.request?.page_context);
          if (proposal && !cards.some(card => card.proposal.type === proposal.type)) cards.push({ proposal, state: "pending" });
        } else if (event.event === "error") {
          if (data.code === "workbench_capacity_released") {
            throw new WorkbenchCapacityReleased("AI 通道繁忙，本次请求未执行，未扣次数。请稍后重新提交。" +
              (sent.selection.file ? "如需参考图，请重新选择。" : ""));
          }
          throw new Error(typeof data.message === "string" ? data.message : "结构助手未能完成本次回答。");
        } else if (event.event === "done") {
          const message = typeof data.message === "string" ? data.message : "";
          update(sent.id, t => ({ ...t, answer: message || t.answer, stage: undefined, status: "complete", cards: [...cards] }));
          attempt.current = null;
        }
      }, abort.signal, sent.images, sent.id);
    } catch (err) {
      if (!current()) return;
      update(sent.id, t => ({ ...t, status: "error", stage: undefined, canRefill: err instanceof WorkbenchCapacityReleased,
        notice: err instanceof Error ? err.message : "请求失败，请重试。", cards: [] }));
      if (sent.request && canRetryRequest(err)) setRetryId(sent.id);
      else attempt.current = null;
    } finally {
      if (controller.current === abort) {
        abort.abort();
        controller.current = null;
        setBusy(false);
      }
    }
  }

  function send(text: string, selection: Selection) {
    const question = text.trim();
    if (!question || controller.current || action.current || !live.current || startingEpoch.current !== getSessionEpoch() || !requestServiceAccess()) return false;
    const id = randomId();
    const messages = turns.filter(t => t.status === "complete" && t.answer.trim()).slice(-(MAX_TURNS - 1)).flatMap(t =>
      [{ role: "user" as const, content: t.question }, { role: "assistant" as const, content: t.answer.slice(0, 8000) }]);
    messages.push({ role: "user", content: question });
    setTurns(items => [...items, { id, question, answer: "", status: "working" as const, attachment: selection.file?.name, cards: [] }].slice(-MAX_TURNS));
    void run({ id, messages, selection });
    return true;
  }

  function retry() {
    if (attempt.current && retryId === attempt.current.id) void run(attempt.current);
  }
  async function decide(id: string, index: number, choice: "apply" | "undo" | "ignore") {
    if (!live.current || action.current || controller.current || startingEpoch.current !== getSessionEpoch() || !requestServiceAccess()) return;
    const card = turns.find(t => t.id === id)?.cards[index];
    if (!card || (choice === "undo" ? card.state !== "applied" || !card.undoRevision : card.state !== "pending")) return;
    const patch = (values: Partial<Card>) => update(id, t => ({ ...t, cards: t.cards.map((c, i) => i === index ? { ...c, ...values } : c) }));
    if (choice === "ignore") { patch({ state: "ignored" }); return; }
    const abort = new AbortController();
    action.current = abort;
    setBusy(true);
    patch({ state: "applying" });
    try {
      const p = card.proposal;
      const result = choice === "undo"
        ? await adapter.undo(card.undoRevision!, abort.signal)
        : p.type === "navigate"
          ? await adapter.navigate(p.target, p.basis, abort.signal)
          : await adapter.applyStructure(p.smiles, p.basis, abort.signal);
      if (!abort.signal.aborted && live.current) patch({
        state: choice === "undo" && result.status === "applied" ? "undone" : result.status,
        detail: result.detail, undoRevision: choice === "apply" ? result.undoRevision : undefined
      });
    } catch (err) {
      if (!abort.signal.aborted) patch({ state: "failed", detail: err instanceof Error ? err.message : "操作失败。" });
    } finally {
      if (action.current === abort) { action.current = null; setBusy(false); }
    }
  }
  return { turns, busy, retryId, send, stop, reset, retry, decide };
}
