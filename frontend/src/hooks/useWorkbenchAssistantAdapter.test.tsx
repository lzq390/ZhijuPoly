// @vitest-environment jsdom
import { act, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup } from "@testing-library/react";
import { retireSession } from "../auth/session";
import { StructureWorkspace } from "../structure/workspace";
import { useWorkbenchAssistantAdapter } from "./useWorkbenchAssistantAdapter";

afterEach(cleanup);
function setup() {
  const workspace = new StructureWorkspace("CC");
  const peek = { smiles: "CC", canvasDirty: false, editorReady: true, viewMode: "2d" as const, busy: false, revisionKey: "editor-1" };
  const canvas = { peekCanvasState: vi.fn(async () => peek), smilesDraftState: "synced" as const,
    captureCanvasImage: vi.fn(async (): Promise<Blob | null> => new Blob(["png"])) };
  const navigate = vi.fn();
  const hook = renderHook(({ active }) => useWorkbenchAssistantAdapter(active, canvas, workspace, navigate), { initialProps: { active: true } });
  return { ...hook, workspace, canvas, navigate, signal: new AbortController().signal };
}

it("withholds unsynchronized structure text and images and invalidates a card even when the draft is changed back", async () => {
  const { result, workspace, canvas, navigate, signal } = setup();
  const original = await result.current.captureContext(signal);
  expect(original.context.structure.smiles).toBe("CC");
  expect(original.canvasImage).toBeInstanceOf(Blob);
  canvas.captureCanvasImage.mockClear();
  workspace.setDraft("CC(");
  const draft = await result.current.captureContext(signal);
  expect(draft.context.structure).toMatchObject({ smiles: null, draft_state: "pending" });
  expect(draft.canvasImage).toBeUndefined();
  expect(canvas.captureCanvasImage).not.toHaveBeenCalled();
  workspace.setDraft("CC");
  expect(await result.current.navigate("databaseQuery", original.context.action_context_revision, signal)).toMatchObject({ status: "expired" });
  expect(navigate).not.toHaveBeenCalled();
});

it("falls back to the consented text on image failure and discards an image if the canvas changes during capture", async () => {
  const { result, workspace, canvas, signal } = setup();
  canvas.captureCanvasImage.mockRejectedValueOnce(new Error("render failed"));
  const fallback = await result.current.captureContext(signal);
  expect(fallback.context.structure.smiles).toBe("CC");
  expect(fallback.canvasImage).toBeUndefined();
  expect(fallback.warning).toContain("未附");
  canvas.captureCanvasImage.mockImplementationOnce(async () => { workspace.commitSmiles("CO"); return new Blob(); });
  await expect(result.current.captureContext(signal)).rejects.toMatchObject({ name: "AbortError" });
});

it("expires locally held revisions on leaving the page and stops captures on session retirement", async () => {
  const { result, rerender, canvas, signal } = setup();
  const before = await result.current.captureContext(signal);
  rerender({ active: false });
  await expect(result.current.captureContext(signal)).rejects.toMatchObject({ name: "AbortError" });
  rerender({ active: true });
  expect(await result.current.navigate("databaseQuery", before.context.action_context_revision, signal)).toMatchObject({ status: "expired" });
  canvas.captureCanvasImage.mockImplementationOnce(async () => { act(() => retireSession()); return new Blob(); });
  await expect(result.current.captureContext(signal)).rejects.toMatchObject({ name: "AbortError" });
});
