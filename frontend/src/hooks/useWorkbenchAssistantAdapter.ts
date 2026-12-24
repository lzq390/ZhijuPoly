import { useLayoutEffect, useMemo, useRef } from "react";
import { randomId } from "../auth/randomId";
import { getSessionEpoch, onSessionRetired } from "../auth/session";
import { WORKBENCH_MODULES, type StructureWorkbenchModuleId } from "../components/structure-workbench/workbenchModules";
import type { WorkbenchAssistantAdapter, WorkbenchPageContext } from "../services/workbenchAssistant";
import type { StructureSnapshot, StructureWorkspace } from "../structure/workspace";
import type { useTgStructureCanvas } from "./useTgStructureCanvas";

type Canvas = Pick<ReturnType<typeof useTgStructureCanvas>, "peekCanvasState" | "captureCanvasImage" | "smilesDraftState">;
type Undo = { id: string; revision: number; generation: number; previous: Pick<StructureSnapshot, "smiles" | "ket"> };
const expired = { status: "expired", detail: "画板或会话已变化，请重新提问。" } as const;
const stale = () => new DOMException(expired.detail, "AbortError");

export function useWorkbenchAssistantAdapter(
  active: boolean, canvas: Canvas, workspace: StructureWorkspace, onNavigate: (id: StructureWorkbenchModuleId) => void,
): WorkbenchAssistantAdapter {
  const latest = useRef({ canvas, onNavigate });
  const scope = useRef<AbortController | null>(null);
  const generation = useRef(0);
  const basis = useRef({ key: "", id: "" });
  const undo = useRef<Undo | null>(null);
  useLayoutEffect(() => { latest.current = { canvas, onNavigate }; });
  useLayoutEffect(() => {
    if (!active) return;
    const lifetime = new AbortController();
    scope.current = lifetime;
    let previous = workspace.getSnapshot();
    const unsubscribe = workspace.subscribe(() => {
      const next = workspace.getSnapshot();
      if (next.revision !== previous.revision || next.mountKey !== previous.mountKey ||
          next.draft !== previous.draft || next.draftError !== previous.draftError || next.status !== previous.status) {
        ++generation.current;
        undo.current = null;
      }
      previous = next;
    });
    const retire = () => { lifetime.abort(); undo.current = null; basis.current = { key: "", id: "" }; };
    const unsubscribeSession = onSessionRetired(retire);
    return () => { retire(); unsubscribe(); unsubscribeSession(); scope.current = null; };
  }, [active, workspace]);

  return useMemo(() => {
    function scoped(request: AbortSignal) {
      const lifetime = scope.current;
      if (!lifetime || lifetime.signal.aborted || request.aborted) throw stale();
      return AbortSignal.any([lifetime.signal, request]);
    }
    async function read(signal: AbortSignal) {
      const start = generation.current;
      const revision = workspace.getSnapshot().revision;
      const peek = await latest.current.canvas.peekCanvasState();
      if (signal.aborted || generation.current !== start) throw stale();
      const doc = workspace.getSnapshot();
      const draft = doc.draftError ? "error" : doc.draft !== doc.smiles
        ? latest.current.canvas.smilesDraftState === "syncing" ? "syncing" : "pending"
        : latest.current.canvas.smilesDraftState;
      const structure: WorkbenchPageContext["structure"] = {
        smiles: draft === "synced" && !doc.dirty && !peek.canvasDirty ? peek.smiles || null : null,
        canvas_dirty: doc.dirty || peek.canvasDirty, editor_ready: peek.editorReady,
        view_mode: peek.viewMode, busy: peek.busy || Boolean(doc.documentBusy), draft_state: draft,
      };
      const key = JSON.stringify([getSessionEpoch(), start, peek.revisionKey, structure]);
      if (basis.current.key !== key) basis.current = { key, id: randomId() };
      return { structure, revision, id: basis.current.id };
    }
    function editable(s: WorkbenchPageContext["structure"]) {
      return s.editor_ready && s.view_mode === "2d" && !s.busy && !s.canvas_dirty && s.draft_state === "synced";
    }
    const adapter: WorkbenchAssistantAdapter = {
      async captureContext(request) {
        const signal = scoped(request);
        const snapshot = await read(signal);
        let canvasImage: Blob | undefined;
        let warning: string | undefined;
        if (editable(snapshot.structure)) {
          try { canvasImage = await latest.current.canvas.captureCanvasImage(signal) ?? undefined; }
          catch { if (signal.aborted) throw stale(); }
        }
        if ((await read(signal)).id !== snapshot.id) throw stale();
        if (!canvasImage) warning = "本轮未附画板图片。";
        if (snapshot.structure.draft_state !== "synced" || snapshot.structure.canvas_dirty) {
          warning = "当前画板或文本草稿尚未同步，本轮只附带画板状态，未发送结构或画板图片。";
        }
        return {
          context: { type: "structure_workbench", version: 1, captured_at: new Date().toISOString(),
            action_context_revision: snapshot.id, structure: snapshot.structure },
          canvasImage, warning,
        };
      },
      async applyStructure(smiles, basisRevision, request) {
        const signal = scoped(request);
        const snapshot = await read(signal);
        if (signal.aborted || snapshot.id !== basisRevision || !editable(snapshot.structure)) return expired;
        const result = await workspace.replaceForAssistant({ smiles, ket: null }, snapshot.revision, signal);
        if (signal.aborted || workspace.getSnapshot().revision !== result.snapshot.revision) return expired;
        const id = randomId();
        undo.current = { id, generation: generation.current, revision: result.snapshot.revision, previous: result.previous };
        return { status: "applied", undoRevision: id };
      },
      async undo(undoRevision, request) {
        const signal = scoped(request);
        const snapshot = await read(signal);
        const saved = undo.current;
        if (signal.aborted || !saved || saved.id !== undoRevision || saved.generation !== generation.current ||
            saved.revision !== snapshot.revision || !editable(snapshot.structure)) return expired;
        await workspace.replaceForAssistant(saved.previous, saved.revision, signal);
        undo.current = null;
        return { status: "applied" };
      },
      async navigate(moduleId, basisRevision, request) {
        const signal = scoped(request);
        if (!WORKBENCH_MODULES.some(module => module.id === moduleId)) return expired;
        if (basisRevision && (await read(signal)).id !== basisRevision) return expired;
        if (signal.aborted) return expired;
        latest.current.onNavigate(moduleId);
        return { status: "applied" };
      },
    };
    return adapter;
  }, [workspace]);
}
