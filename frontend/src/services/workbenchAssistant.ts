import { privateFetch } from "../auth/session";
import type { StructureWorkbenchModuleId } from "../components/structure-workbench/workbenchModules";
import { WORKBENCH_MODULES } from "../components/structure-workbench/workbenchModules";
import type { TgAssistantStatusResponse } from "../types";
import { API_BASE_URL } from "./api";
import type { SseEvent } from "./sse";

export type WorkbenchPageContext = {
  type: "structure_workbench";
  version: 1;
  captured_at: string;
  action_context_revision: string;
  structure: {
    smiles: string | null;
    canvas_dirty: boolean;
    editor_ready: boolean;
    view_mode: "2d" | "3d";
    busy: boolean;
    draft_state: "synced" | "pending" | "syncing" | "error";
  };
};

export type WorkbenchActionResult = {
  status: "applied" | "expired" | "failed";
  detail?: string;
  undoRevision?: string;
};

export interface WorkbenchAssistantAdapter {
  captureContext(signal: AbortSignal): Promise<{
    context: WorkbenchPageContext;
    canvasImage?: Blob;
    warning?: string;
  }>;
  applyStructure(smiles: string, basisRevision: string, signal: AbortSignal): Promise<WorkbenchActionResult>;
  undo(undoRevision: string, signal: AbortSignal): Promise<WorkbenchActionResult>;
  navigate(moduleId: StructureWorkbenchModuleId, basisRevision: string | null, signal: AbortSignal): Promise<WorkbenchActionResult>;
}

export type WorkbenchProposal = {
  type: "set_structure";
  smiles: string;
  previous: string | null;
  basis: string;
  reason: string;
} | {
  type: "navigate";
  target: StructureWorkbenchModuleId;
  basis: string | null;
  reason: string;
};

export function readWorkbenchProposal({ event, data }: SseEvent, context?: WorkbenchPageContext): WorkbenchProposal | null {
  if (!context || context.action_context_revision !== data.basis_revision) return null;
  const reason = typeof data.message === "string" ? data.message : "";
  if (event === "navigation") {
    const module = WORKBENCH_MODULES.find(item => item.id === data.target);
    return module ? { type: "navigate", target: module.id, reason, basis: context?.action_context_revision ?? null } : null;
  }
  if (event !== "action_proposal" || data.requires_confirmation !== true ||
      context.structure.busy || context.structure.canvas_dirty || !context.structure.editor_ready ||
      context.structure.view_mode !== "2d" || context.structure.draft_state !== "synced" ||
      !Array.isArray(data.operations) || data.operations.length !== 1) return null;
  const op = data.operations[0];
  if (!op || op.type !== "set_structure" || Object.keys(op).sort().join() !== "smiles,type" ||
      typeof op.smiles !== "string" || !op.smiles.trim() || op.smiles.length > 8000) return null;
  return { type: "set_structure", smiles: op.smiles, previous: context.structure.smiles, basis: context.action_context_revision, reason };
}

export async function getWorkbenchAssistantStatus(signal: AbortSignal): Promise<TgAssistantStatusResponse> {
  const response = await privateFetch(`${API_BASE_URL}/assistant/workbench/status`, { signal });
  if (!response.ok) throw new Error("无法读取结构助手服务状态。");
  return await response.json();
}
