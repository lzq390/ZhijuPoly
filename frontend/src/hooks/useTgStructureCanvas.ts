import { isLocalOnly } from "../auth/access";
import type { StructureDocument } from "../structure-library/types";
import { useAuth } from "../auth/AuthProvider";
import { createPrivateObjectURL, revokePrivateObjectURL } from "../auth/objectUrls";
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { assertSessionEpoch, getSessionEpoch } from "../auth/session";
import { shouldAdoptEditorSmiles, wildcardCount, type StructureEditorHandle } from "../structure/editor";
export { shouldAdoptEditorSmiles, wildcardCount } from "../structure/editor";
import { useFlipMotion } from "./useFlipMotion";
import { recognizeStructureImage, standardizeSmiles } from "../services/api";
import type { StructureWorkspaceContext } from "../types";

type KetcherApi = StructureEditorHandle;

type KetcherSnapshot = {
  ket: string;
  smiles: string;
  molfile: string;
};

type CanvasImageCache = {
  sourceKey: string;
  blob: Blob;
};

const TG_CANVAS_IMAGE_MAX_DIMENSION = 1600;
const TG_CANVAS_IMAGE_MAX_BYTES = 5 * 1024 * 1024;
const TG_CANVAS_RENDER_TIMEOUT_MS = 8000;
const TG_CANVAS_KET_STABILITY_TIMEOUT_MS = 640;
const TG_CANVAS_KET_RETRY_INTERVAL_MS = 80;
const TG_SMILES_DRAFT_DEBOUNCE_MS = 500;
const TG_SMILES_DRAFT_MAX_LENGTH = 8000;

type SyncOptions = {
  preserveExisting?: boolean;
  quiet?: boolean;
};

type CanvasMutationOptions = {
  isCurrent?: () => boolean;
};

type LoadStructureOptions = CanvasMutationOptions & {
  /**
   * The same structure as a molfile with 2D coordinates, for a better layout than Ketcher would compute
   * from the SMILES (e.g. a long chain folded into a U). Tried first; the SMILES stays the shared SMILES
   * and is the fallback if the editor rejects the molfile.
   */
  molfile?: string;
};

export type TgSmilesDraftState = "synced" | "pending" | "syncing" | "error";

/** "error": an action on the canvas failed or could not run; pages show it in full, not only as a lamp. */
export type TgCanvasFeedbackTone = "info" | "error";

type SmilesDraftSyncTask = {
  revision: number;
  value: string;
};

type UseTgStructureCanvasOptions = {
  structure: StructureWorkspaceContext;
  onStructureChanged: () => void;
};

export type TgCanvasPeekState = {
  smiles: string;
  canvasDirty: boolean;
  editorReady: boolean;
  viewMode: "2d" | "3d";
  busy: boolean;
  revisionKey: string;
};

export function isProtectedCanvasConsistent(sourceSmiles: string, editorSmiles: string) {
  const source = sourceSmiles.trim();
  const editor = editorSmiles.trim();
  if (source === editor) return true;
  if (!source || !editor || wildcardCount(source) === 0) return false;
  return source.replace(/\*/g, "").trim() === editor;
}

export function stripKetcherSelectedFields(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(stripKetcherSelectedFields);
  if (!value || typeof value !== "object") return value;
  return Object.fromEntries(
    Object.entries(value as Record<string, unknown>)
      .filter(([key]) => key !== "selected")
      .map(([key, nested]) => [key, stripKetcherSelectedFields(nested)])
  );
}

export function isEmptyKetcherDocument(value: unknown) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const root = (value as Record<string, unknown>).root;
  if (!root || typeof root !== "object" || Array.isArray(root)) return false;
  const record = root as Record<string, unknown>;
  const collections = [record.nodes, record.connections];
  return collections.every((collection) => !Array.isArray(collection) || collection.length === 0);
}

function parseKetcherDocument(value: string): unknown | null {
  try {
    return JSON.parse(value);
  } catch {
    return null;
  }
}

function molfileHasAtoms(value: string) {
  if (!value) return false;
  const v3000Count = value.match(/M\s+V30\s+COUNTS\s+(\d+)/i);
  if (v3000Count) return Number.parseInt(v3000Count[1], 10) > 0;
  const v2000CountsLine = value
    .replace(/\r/g, "")
    .split("\n")
    .find((line) => /\bV2000\b/i.test(line));
  if (!v2000CountsLine) return false;
  const atomCount = Number.parseInt(v2000CountsLine.slice(0, 3).trim(), 10);
  return Number.isFinite(atomCount) && atomCount > 0;
}

const PNG_SIGNATURE = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a] as const;

export async function adoptKetcherPng(value: unknown): Promise<Blob> {
  if (!value || typeof value !== "object") {
    throw new Error("Ketcher 未生成有效的画板图片。");
  }
  const candidate = value as {
    size?: unknown;
    type?: unknown;
    arrayBuffer?: unknown;
  };
  if (
    typeof candidate.size !== "number" ||
    !Number.isFinite(candidate.size) ||
    candidate.size <= 0 ||
    typeof candidate.arrayBuffer !== "function"
  ) {
    throw new Error("Ketcher 未生成有效的画板图片。");
  }
  if (candidate.type !== undefined && candidate.type !== "" && candidate.type !== "image/png") {
    throw new Error("Ketcher 返回了非 PNG 画板图片。");
  }
  const buffer = await (candidate.arrayBuffer as () => Promise<ArrayBuffer>).call(value);
  const bytes = new Uint8Array(buffer);
  if (
    bytes.byteLength !== candidate.size ||
    PNG_SIGNATURE.some((expected, index) => bytes[index] !== expected)
  ) {
    throw new Error("Ketcher 返回的画板 PNG 已损坏。");
  }
  // The fallback editor returns a Blob from its own realm. Normalize either
  // adapter's output for downstream host APIs after validating the PNG bytes.
  return new Blob([bytes], { type: "image/png" });
}

function abortError() {
  return new DOMException("画板图片捕获已取消。", "AbortError");
}

async function withTimeout<T>(
  promise: Promise<T>,
  timeoutMs: number,
  signal?: AbortSignal
): Promise<T> {
  if (signal?.aborted) throw abortError();
  return new Promise<T>((resolve, reject) => {
    let settled = false;
    const cleanup = () => {
      window.clearTimeout(timeout);
      signal?.removeEventListener("abort", handleAbort);
    };
    const resolveOnce = (value: T) => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve(value);
    };
    const rejectOnce = (error: unknown) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(error);
    };
    const timeout = window.setTimeout(
      () => rejectOnce(new Error("画板图片生成超时。")),
      timeoutMs
    );
    const handleAbort = () => rejectOnce(abortError());
    signal?.addEventListener("abort", handleAbort, { once: true });
    promise.then(resolveOnce, rejectOnce);
  });
}

async function decodeCanvasImage(blob: Blob) {
  const epoch = getSessionEpoch();
  if (typeof createImageBitmap === "function") {
    try {
      const bitmap = await createImageBitmap(blob);
      return {
        source: bitmap as CanvasImageSource,
        width: bitmap.width,
        height: bitmap.height,
        dispose: () => bitmap.close()
      };
    } catch {
      // Older WebViews may expose createImageBitmap but reject Blob decoding.
      // The object-URL path below provides the same bounded rasterization.
    }
  }
  const url = createPrivateObjectURL(blob, epoch);
  const image = new Image();
  try {
    await new Promise<void>((resolve, reject) => {
      image.onload = () => resolve();
      image.onerror = () => reject(new Error("画板图片解码失败。"));
      image.src = url;
    });
    return {
      source: image as CanvasImageSource,
      width: image.naturalWidth,
      height: image.naturalHeight,
      dispose: () => revokePrivateObjectURL(url)
    };
  } catch (error) {
    revokePrivateObjectURL(url);
    throw error;
  }
}

function canvasToPngBlob(canvas: HTMLCanvasElement) {
  return new Promise<Blob>((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (blob) resolve(blob);
      else reject(new Error("浏览器无法编码画板图片。"));
    }, "image/png");
  });
}

export async function normalizeTgCanvasImage(
  sourceBlob: Blob,
  maxDimension = TG_CANVAS_IMAGE_MAX_DIMENSION,
  maxBytes = TG_CANVAS_IMAGE_MAX_BYTES
) {
  const decoded = await decodeCanvasImage(sourceBlob);
  try {
    if (!decoded.width || !decoded.height) throw new Error("画板图片尺寸无效。");
    let scale = Math.min(1, (maxDimension - 128) / Math.max(decoded.width, decoded.height));
    let latest: Blob | null = null;
    for (let attempt = 0; attempt < 8; attempt += 1) {
      const contentWidth = Math.max(1, Math.round(decoded.width * scale));
      const contentHeight = Math.max(1, Math.round(decoded.height * scale));
      const padding = Math.min(64, Math.max(24, Math.round(Math.max(contentWidth, contentHeight) * 0.05)));
      const canvas = document.createElement("canvas");
      canvas.width = Math.min(maxDimension, contentWidth + padding * 2);
      canvas.height = Math.min(maxDimension, contentHeight + padding * 2);
      const context = canvas.getContext("2d");
      if (!context) throw new Error("浏览器无法规范化画板图片。");
      context.fillStyle = "#ffffff";
      context.fillRect(0, 0, canvas.width, canvas.height);
      const drawWidth = Math.min(contentWidth, canvas.width - padding * 2);
      const drawHeight = Math.min(contentHeight, canvas.height - padding * 2);
      context.drawImage(
        decoded.source,
        Math.round((canvas.width - drawWidth) / 2),
        Math.round((canvas.height - drawHeight) / 2),
        drawWidth,
        drawHeight
      );
      latest = await canvasToPngBlob(canvas);
      if (latest.size <= maxBytes) return latest;
      scale *= 0.8;
    }
    throw new Error(`画板图片超过 ${Math.round(maxBytes / 1024 / 1024)} MiB。`);
  } finally {
    decoded.dispose();
  }
}

function getEditorLoadCandidates(sourceSmiles: string) {
  const normalized = sourceSmiles.trim();
  const stripped = normalized.replace(/\*/g, "").trim();
  return Array.from(new Set([normalized, stripped])).filter(Boolean);
}

function delay(ms: number) {
  return new Promise<void>((resolve) => window.setTimeout(resolve, ms));
}

export function useTgStructureCanvas({
  structure,
  onStructureChanged
}: UseTgStructureCanvasOptions) {
  const guest = isLocalOnly(useAuth());
  const workspace = structure.workspace;
  const identityEpoch = useRef(getSessionEpoch()).current;
  const document = useSyncExternalStore(workspace.subscribe, workspace.getSnapshot);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const smilesRef = useRef(document.smiles);
  const importAbortRef = useRef<AbortController | null>(null);
  const canvasImageCacheRef = useRef<CanvasImageCache | null>(null);
  const canonicalSmilesCacheRef = useRef(new Map<string, Promise<string | null>>());
  const flipMotion = useFlipMotion();
  const preparing3DRef = useRef(false);
  const mountedRef = useRef(true);
  const copyTimerRef = useRef<number | null>(null);
  const smilesDraftRef = useRef(document.draft);
  const smilesDraftRevisionRef = useRef(0);
  const smilesDraftTimerRef = useRef<number | null>(null);
  const smilesDraftQueueRef = useRef<Promise<void>>(Promise.resolve());
  const latestSmilesDraftSyncRef = useRef<{
    revision: number;
    promise: Promise<boolean>;
  } | null>(null);
  const activeSmilesDraftRevisionRef = useRef<number | null>(null);
  const isEditorReady = document.status === "ready";
  const [isFlipped, setIsFlipped] = useState(false);
  const [isPreparing3D, setIsPreparing3D] = useState(false);
  const isFlipping = isPreparing3D || flipMotion.busy;
  const [isImportingImage, setIsImportingImage] = useState(false);
  const [isLoadingStructure, setIsLoadingStructure] = useState(false);
  const [isClearing, setIsClearing] = useState(false);
  const [isSyncing, setIsSyncing] = useState(false);
  const [feedbackState, setFeedbackState] = useState<{ text: string; tone: TgCanvasFeedbackTone; smiles: string } | null>(null);
  // Remembers the structure the message was about, so an error can retire once the structure changes.
  const setFeedback = useCallback((text: string | null, tone: TgCanvasFeedbackTone = "info") => {
    setFeedbackState(text ? { text, tone, smiles: workspace.getSnapshot().smiles } : null);
  }, [workspace]);
  const feedback = feedbackState?.text ?? null;
  const feedbackTone = feedbackState?.tone ?? null;
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");
  const [smilesDraft, setSmilesDraft] = useState(document.draft);
  const [smilesDraftState, setSmilesDraftState] = useState<TgSmilesDraftState>(document.draftError ? "error" : document.draft === document.smiles ? "synced" : "pending");
  const [smilesDraftError, setSmilesDraftError] = useState<string | null>(document.draftError);

  useEffect(() => {
    // A text-only page or timed-out navigation may leave a pending draft. Once
    // its destination editor is ready, resume the same validated input path.
    const saved = workspace.getSnapshot();
    if (isEditorReady && saved.draft !== saved.smiles && !saved.draftError) {
      updateSmilesDraft(saved.draft);
    }
  }, [isEditorReady]);

  useEffect(() => {
    const previousSmiles = smilesRef.current;
    smilesRef.current = document.smiles;
    if (previousSmiles !== document.smiles) {
      canvasImageCacheRef.current = null;
      onStructureChanged();
    }
    if (activeSmilesDraftRevisionRef.current !== null && previousSmiles === document.smiles) return;
    if (document.draft === smilesDraftRef.current) {
      if (document.draftError) {
        setSmilesDraftState("error");
        setSmilesDraftError(document.draftError);
      } else if (activeSmilesDraftRevisionRef.current === null) {
        setSmilesDraftState(document.draft === document.smiles ? "synced" : "pending");
        setSmilesDraftError(null);
      }
      return;
    }
    if (smilesDraftTimerRef.current !== null) window.clearTimeout(smilesDraftTimerRef.current);
    smilesDraftRevisionRef.current += 1;
    smilesDraftRef.current = document.draft;
    setSmilesDraft(document.draft);
    setSmilesDraftState(document.draftError ? "error" : document.draft === document.smiles ? "synced" : "pending");
    setSmilesDraftError(document.draftError);
  }, [document.smiles, document.draft, document.draftError]);

  useEffect(() => () => {
    canvasImageCacheRef.current = null;
    canonicalSmilesCacheRef.current.clear();
    if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    if (smilesDraftTimerRef.current !== null) window.clearTimeout(smilesDraftTimerRef.current);
    smilesDraftRevisionRef.current += 1;
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; preparing3DRef.current = false; };
  }, []);

  function getKetcher() {
    return workspace.getEditor();
  }

  async function waitForKetcher(timeoutMs = 4000): Promise<KetcherApi | null> {
    const current = workspace.guard();
    const startedAt = Date.now();
    while (mountedRef.current && current() && Date.now() - startedAt < timeoutMs) {
      const editor = getKetcher();
      if (editor) return editor;
      if (workspace.getSnapshot().status === "unmounted" || workspace.getSnapshot().status === "error") return null;
      await delay(120);
    }
    return null;
  }

  async function readEditorSmiles(ketcher: KetcherApi) {
    const editorSmiles = (await ketcher.getSmiles()).trim();
    return editorSmiles && editorSmiles !== "{}" ? editorSmiles : "";
  }

  async function readEditorMolfile(ketcher: KetcherApi) {
    if (typeof ketcher.getMolfile !== "function") {
      return "";
    }
    return (await ketcher.getMolfile()).trim();
  }

  async function waitForEditorSmilesState(
    ketcher: KetcherApi,
    matches: (value: string) => boolean,
    timeoutMs = 1200
  ) {
    const startedAt = Date.now();
    let latest = await readEditorSmiles(ketcher);
    while (Date.now() - startedAt < timeoutMs) {
      if (matches(latest)) {
        return latest;
      }
      await delay(80);
      latest = await readEditorSmiles(ketcher);
    }
    return latest;
  }

  function applySmiles(nextValue: string, notify = true, editor?: KetcherApi) {
    if (!mountedRef.current || (editor?.isCurrent && !editor.isCurrent())) return workspace.getSnapshot().smiles;
    const normalized = nextValue.trim();
    const changed = normalized !== smilesRef.current.trim();
    smilesRef.current = normalized;
    workspace.commitSmiles(normalized);
    if (changed && notify) {
      canvasImageCacheRef.current = null;
      onStructureChanged();
    }
    return normalized;
  }

  function canonicalizeSmiles(value: string): Promise<string | null> {
    if (!mountedRef.current || identityEpoch !== getSessionEpoch()) return Promise.resolve(null);
    const normalized = value.trim();
    if (!normalized) return Promise.resolve("");
    if (guest) return Promise.resolve(normalized);
    const cached = canonicalSmilesCacheRef.current.get(normalized);
    if (cached) return cached;
    const pending = standardizeSmiles({ smiles: normalized })
      .then((result) => result.standardized_smiles.trim())
      .catch(() => null);
    canonicalSmilesCacheRef.current.set(normalized, pending);
    if (canonicalSmilesCacheRef.current.size > 24) {
      const oldest = canonicalSmilesCacheRef.current.keys().next().value;
      if (typeof oldest === "string") canonicalSmilesCacheRef.current.delete(oldest);
    }
    return pending;
  }

  async function captureEditorSnapshot(ketcher: KetcherApi): Promise<KetcherSnapshot> {
    const fallbackSmiles = smilesRef.current.trim();
    let editorSmiles = fallbackSmiles;
    let molfile = "";
    let ket = "";
    try {
      ket = await withTimeout(ketcher.getKet(), 1500);
    } catch { /* Molfile remains a fallback for failed KET export. */ }
    try {
      editorSmiles = (await readEditorSmiles(ketcher)) || fallbackSmiles;
    } catch {
      editorSmiles = fallbackSmiles;
    }
    if (!ket) {
      try {
        molfile = await readEditorMolfile(ketcher);
      } catch {
        molfile = "";
      }
    }
    return { smiles: editorSmiles, molfile, ket };
  }

  async function clearEditor(ketcher: KetcherApi) {
    if (typeof ketcher.clear === "function") {
      await ketcher.clear();
    } else if (typeof ketcher.setMolecule === "function") {
      await ketcher.setMolecule("");
    } else {
      throw new Error("结构编辑器无法清空画布。");
    }
    await ketcher.settle();
  }

  async function writeImageStructure(ketcher: KetcherApi, source: string) {
    if (typeof ketcher.setMolecule !== "function") {
      throw new Error("结构编辑器无法加载识别结果。");
    }
    await clearEditor(ketcher);
    await ketcher.setMolecule(source);
    await ketcher.settle();
    const editorSmiles = await waitForEditorSmilesState(ketcher, Boolean, 1800);
    if (!editorSmiles) {
      throw new Error("Ketcher 未接受识别出的结构。");
    }
    return editorSmiles;
  }

  async function loadRecognizedStructure(
    ketcher: KetcherApi,
    molfile: string,
    recognizedSmiles: string
  ) {
    if (molfile) {
      try {
        const editorSmiles = await writeImageStructure(ketcher, molfile);
        return shouldAdoptEditorSmiles(recognizedSmiles, editorSmiles)
          ? editorSmiles
          : recognizedSmiles || editorSmiles;
      } catch (error) {
        if (!recognizedSmiles) {
          throw error;
        }
      }
    }

    let lastError: unknown = null;
    for (const candidate of getEditorLoadCandidates(recognizedSmiles)) {
      try {
        const editorSmiles = await writeImageStructure(ketcher, candidate);
        return shouldAdoptEditorSmiles(recognizedSmiles, editorSmiles)
          ? editorSmiles
          : recognizedSmiles || editorSmiles;
      } catch (error) {
        lastError = error;
      }
    }
    throw lastError instanceof Error ? lastError : new Error("Ketcher 未接受识别出的结构。");
  }

  async function restoreEditorSnapshot(ketcher: KetcherApi, snapshot: KetcherSnapshot) {
    const source = snapshot.ket || snapshot.molfile || snapshot.smiles;
    if (!source) {
      await clearEditor(ketcher);
      applySmiles("", false, ketcher);
      return;
    }
    if (typeof ketcher.setMolecule !== "function") {
      throw new Error("结构编辑器无法恢复原画布。");
    }
    await ketcher.setMolecule(source);
    await ketcher.settle();
    let restoredSmiles = snapshot.smiles;
    try {
      const editorSmiles = await waitForEditorSmilesState(ketcher, Boolean);
      if (!snapshot.smiles || shouldAdoptEditorSmiles(snapshot.smiles, editorSmiles)) {
        restoredSmiles = editorSmiles || snapshot.smiles;
      }
    } catch {
      restoredSmiles = snapshot.smiles;
    }
    applySmiles(restoredSmiles, false, ketcher);
  }

  useEffect(() => {
    return () => {
      importAbortRef.current?.abort();
    };
  }, []);

  // "请先绘制…" and similar stop being true once the structure changes, so the error goes with it.
  useEffect(() => {
    if (feedbackState?.tone === "error" && document.smiles !== feedbackState.smiles) setFeedbackState(null);
  }, [document.smiles, feedbackState]);

  async function syncSmilesFromCanvas(options: SyncOptions = {}) {
    setIsSyncing(true);
    try {
      const result = await workspace.saveSnapshot();
      if (!mountedRef.current || identityEpoch !== getSessionEpoch()) return "";
      if (result.status !== "saved") throw new Error(result.message);
      const value = workspace.getSnapshot().smiles;
      const changed = value !== smilesRef.current;
      smilesRef.current = value;
      if (changed) onStructureChanged();
      if (!options.quiet) setFeedback(value ? "SMILES 与画板布局已同步。" : "画板暂无可同步结构。", value ? "info" : "error");
      return value;
    } catch (error) {
      if (!mountedRef.current || identityEpoch !== getSessionEpoch()) return "";
      if (!options.quiet) setFeedback("画板同步失败，将保留上次成功的内容。", "error");
      return options.preserveExisting ? workspace.getSnapshot().smiles : "";
    } finally {
      setIsSyncing(false);
    }
  }

  async function clearCanvas(options: CanvasMutationOptions = {}) {
    if (workspace.getSnapshot().documentBusy) return false;
    const ketcher = getKetcher();
    if (!ketcher) {
      if (workspace.getSnapshot().status === "unmounted") {
        applySmiles("");
        setIsFlipped(false);
        setFeedback("共享 SMILES 已清空。");
        return true;
      }
      setFeedback("结构编辑器尚未就绪。", "error");
      return false;
    }
    if (options.isCurrent && !options.isCurrent()) return false;
    const previousFlipped = isFlipped;
    const finishMutation = workspace.beginMutation();
    setIsClearing(true);
    try {
      const previousSnapshot = await captureEditorSnapshot(ketcher);
      if (ketcher.isCurrent && !ketcher.isCurrent()) return false;
      await clearEditor(ketcher);
      if (options.isCurrent && !options.isCurrent()) {
        await restoreEditorSnapshot(ketcher, previousSnapshot);
        setIsFlipped(previousFlipped);
        return false;
      }
      applySmiles("", true, ketcher);
      setIsFlipped(false);
      setFeedback("画布与共享 SMILES 已清空。");
      return true;
    } catch (error) {
      console.error("Failed to clear Tg Ketcher canvas", error);
      setFeedback(error instanceof Error ? error.message : "画布清空失败。", "error");
      return false;
    } finally {
      finishMutation();
      setIsClearing(false);
    }
  }

  async function loadStructure(sourceSmiles: string, options: LoadStructureOptions = {}) {
    if (workspace.getSnapshot().documentBusy) return false;
    const normalizedSource = sourceSmiles.trim();
    if (!normalizedSource) {
      setFeedback("没有可加载的结构。", "error");
      return false;
    }
    if (options.isCurrent && !options.isCurrent()) return false;

    const ketcher = await waitForKetcher();
    if (!ketcher) {
      setFeedback("结构编辑器尚未就绪，请稍后重试。", "error");
      return false;
    }

    const previousFlipped = isFlipped;
    const finishMutation = workspace.beginMutation();
    let previousSnapshot: KetcherSnapshot | null = null;
    setIsLoadingStructure(true);
    setFeedback("正在加载结构...");

    try {
      previousSnapshot = await captureEditorSnapshot(ketcher);
      if (ketcher.isCurrent && !ketcher.isCurrent()) return false;
      let editorSmiles = "";
      let lastError: unknown = null;
      const candidates = [options.molfile?.trim() ? options.molfile : "", ...getEditorLoadCandidates(normalizedSource)].filter(Boolean);
      for (const candidate of candidates) {
        if (options.isCurrent && !options.isCurrent()) break;
        try {
          editorSmiles = await writeImageStructure(ketcher, candidate);
          break;
        } catch (error) {
          lastError = error;
        }
      }
      if (!editorSmiles) {
        throw lastError instanceof Error
          ? lastError
          : new Error("Ketcher 未接受待加载结构。");
      }
      if (options.isCurrent && !options.isCurrent()) {
        await restoreEditorSnapshot(ketcher, previousSnapshot);
        setIsFlipped(previousFlipped);
        return false;
      }

      const nextSmiles = shouldAdoptEditorSmiles(normalizedSource, editorSmiles)
        ? editorSmiles
        : normalizedSource;
      setIsFlipped(false);
      applySmiles(nextSmiles, true, ketcher);
      setFeedback(
        nextSmiles === editorSmiles
          ? "结构已加载到 2D 画布。"
          : "结构已加载，并保留共享 SMILES 中的聚合物端基。"
      );
      return true;
    } catch (error) {
      console.error("Failed to load structure into Tg Ketcher canvas", error);
      const message = error instanceof Error ? error.message : "结构加载失败。";
      try {
        if (previousSnapshot) await restoreEditorSnapshot(ketcher, previousSnapshot);
        setIsFlipped(previousFlipped);
        setFeedback(`${message} 已恢复原画布。`, "error");
      } catch (restoreError) {
        console.error("Failed to restore Tg Ketcher canvas", restoreError);
        setFeedback(`${message} 原画布恢复失败，请手动检查。`, "error");
      }
      return false;
    } finally {
      finishMutation();
      setIsLoadingStructure(false);
    }
  }

  async function applyTextStructure(
    sourceSmiles: string,
    options: CanvasMutationOptions = {}
  ) {
    const active = workspace.guard();
    const sourceRevision = workspace.getSnapshot().revision;
    const requestedCurrent = options.isCurrent;
    options = { isCurrent: () => mountedRef.current && identityEpoch === getSessionEpoch() && active() && (!requestedCurrent || requestedCurrent()) };
    if (workspace.getSnapshot().documentBusy) throw new Error("画板正在恢复结构。");
    const normalizedSource = sourceSmiles.trim();
    if (!normalizedSource) {
      throw new Error("请输入要应用的 SMILES。");
    }
    if (options.isCurrent && !options.isCurrent()) {
      return { applied: false, smiles: smilesRef.current.trim() };
    }

    const result = guest ? { standardized_smiles: normalizedSource } : await standardizeSmiles({ smiles: normalizedSource });
    if ((options.isCurrent && !options.isCurrent()) || workspace.getSnapshot().revision !== sourceRevision) {
      return { applied: false, smiles: smilesRef.current.trim() };
    }
    const standardized = result.standardized_smiles.trim();
    const reliableSmiles = shouldAdoptEditorSmiles(normalizedSource, standardized)
      ? standardized
      : normalizedSource;

    if (workspace.getSnapshot().status === "unmounted") {
      if (options.isCurrent && !options.isCurrent()) {
        return { applied: false, smiles: smilesRef.current.trim() };
      }
      setIsFlipped(false);
      applySmiles(reliableSmiles);
      setFeedback(
        reliableSmiles === standardized
          ? guest ? "结构已应用到本地画板。" : "结构已标准化并应用。"
          : "结构已应用，并保留聚合物端基。"
      );
      return { applied: true, smiles: reliableSmiles };
    }

    const applied = await loadStructure(reliableSmiles, options);
    return {
      applied,
      smiles: smilesRef.current.trim()
    };
  }

  async function runSmilesDraftSync(task: SmilesDraftSyncTask) {
    const active = workspace.guard();
    const isCurrent = () => mountedRef.current && active() && task.revision === smilesDraftRevisionRef.current;
    if (!isCurrent()) return false;

    activeSmilesDraftRevisionRef.current = task.revision;
    setSmilesDraftState("syncing");
    setSmilesDraftError(null);
    try {
      let applied = false;
      if (!task.value.trim()) {
        applied = await clearCanvas({ isCurrent });
      } else {
        try {
          const result = await applyTextStructure(task.value, { isCurrent });
          applied = result.applied;
        } catch (error) {
          if (!isCurrent()) return false;
          console.error("Failed to standardize editable structure SMILES", error);
          setSmilesDraftState("error");
          setSmilesDraftError("SMILES 无效或尚未完整，原画板未修改。");
          workspace.setDraft(task.value, "SMILES 无效或尚未完整，原画板未修改。");
          return false;
        }
      }

      if (!isCurrent()) return false;
      if (!applied) {
        setSmilesDraftState("error");
        setSmilesDraftError("结构未能同步到画板，请检查 SMILES 或编辑器状态。");
        workspace.setDraft(task.value, "结构未能同步到画板，请检查 SMILES 或编辑器状态。");
        return false;
      }

      const nextValue = smilesRef.current.trim();
      smilesDraftRef.current = nextValue;
      setSmilesDraft(nextValue);
      workspace.setDraft(nextValue);
      setSmilesDraftState("synced");
      setSmilesDraftError(null);
      return true;
    } finally {
      if (activeSmilesDraftRevisionRef.current === task.revision) {
        activeSmilesDraftRevisionRef.current = null;
      }
    }
  }

  function enqueueSmilesDraftSync(task: SmilesDraftSyncTask) {
    const latest = latestSmilesDraftSyncRef.current;
    if (latest?.revision === task.revision) return latest.promise;

    const promise = smilesDraftQueueRef.current.then(
      () => runSmilesDraftSync(task),
      () => runSmilesDraftSync(task)
    );
    smilesDraftQueueRef.current = promise.then(
      () => undefined,
      () => undefined
    );
    latestSmilesDraftSyncRef.current = { revision: task.revision, promise };
    void promise.then(
      () => {
        if (latestSmilesDraftSyncRef.current?.promise === promise) {
          latestSmilesDraftSyncRef.current = null;
        }
      },
      () => {
        if (latestSmilesDraftSyncRef.current?.promise === promise) {
          latestSmilesDraftSyncRef.current = null;
        }
      }
    );
    return promise;
  }

  function updateSmilesDraft(nextValue: string) {
    if (workspace.getSnapshot().documentBusy) throw new Error("正在保存或恢复结构，请稍后重试。");
    if (nextValue.length > TG_SMILES_DRAFT_MAX_LENGTH) return;
    if (smilesDraftTimerRef.current !== null) {
      window.clearTimeout(smilesDraftTimerRef.current);
      smilesDraftTimerRef.current = null;
    }

    const revision = smilesDraftRevisionRef.current + 1;
    smilesDraftRevisionRef.current = revision;
    smilesDraftRef.current = nextValue;
    setSmilesDraft(nextValue);
    workspace.setDraft(nextValue);
    // Typing is the next action: an earlier canvas error no longer applies.
    setFeedbackState((current) => current?.tone === "error" ? null : current);
    setSmilesDraftError(null);
    if (nextValue.trim() === smilesRef.current.trim()) {
      setSmilesDraftState("synced");
      return;
    }

    setSmilesDraftState("pending");
    smilesDraftTimerRef.current = window.setTimeout(() => {
      smilesDraftTimerRef.current = null;
      void enqueueSmilesDraftSync({ revision, value: nextValue });
    }, TG_SMILES_DRAFT_DEBOUNCE_MS);
  }

  async function flushSmilesDraft() {
    if (smilesDraftTimerRef.current !== null) {
      window.clearTimeout(smilesDraftTimerRef.current);
      smilesDraftTimerRef.current = null;
    }
    const revision = smilesDraftRevisionRef.current;
    const latest = latestSmilesDraftSyncRef.current;
    if (latest?.revision === revision) return latest.promise;
    const saved = workspace.getSnapshot();
    if (saved.draft === smilesDraftRef.current && saved.draftError) return false;
    if (smilesDraftRef.current.trim() === smilesRef.current.trim()) {
      await smilesDraftQueueRef.current;
      if (revision !== smilesDraftRevisionRef.current) return false;
      setSmilesDraftState("synced");
      setSmilesDraftError(null);
      return true;
    }
    return enqueueSmilesDraftSync({ revision, value: smilesDraftRef.current });
  }

  async function cancelSmilesDraftSync() {
    const current = workspace.guard();
    if (smilesDraftTimerRef.current !== null) {
      window.clearTimeout(smilesDraftTimerRef.current);
      smilesDraftTimerRef.current = null;
    }
    smilesDraftRevisionRef.current += 1;
    await smilesDraftQueueRef.current;
    if (!mountedRef.current || !current()) return;
    const nextValue = smilesRef.current.trim();
    smilesDraftRef.current = nextValue;
    setSmilesDraft(nextValue);
    workspace.setDraft(nextValue);
    setSmilesDraftState("synced");
    setSmilesDraftError(null);
  }

  function adoptCanvasSmiles() {
    const nextValue = smilesRef.current.trim();
    smilesDraftRef.current = nextValue;
    setSmilesDraft(nextValue);
    workspace.setDraft(nextValue);
    setSmilesDraftState("synced");
    setSmilesDraftError(null);
  }

  async function importImageFile(file: File) {
    if (workspace.getSnapshot().documentBusy) return false;
    if (!file.type.startsWith("image/")) {
      setFeedback("请选择图片文件。", "error");
      return false;
    }

    const ketcher = await waitForKetcher();
    if (!ketcher) {
      setFeedback("结构编辑器尚未就绪，请稍后重试。", "error");
      return false;
    }

    const previousFlipped = isFlipped;
    const finishMutation = workspace.beginMutation();
    let previousSnapshot: KetcherSnapshot | null = null;
    const controller = new AbortController();
    importAbortRef.current?.abort();
    importAbortRef.current = controller;
    setIsImportingImage(true);
    setFeedback("正在识别结构图片...");

    try {
      previousSnapshot = await captureEditorSnapshot(ketcher);
      if (!mountedRef.current || identityEpoch !== getSessionEpoch() || controller.signal.aborted || (ketcher.isCurrent && !ketcher.isCurrent())) return false;
      const result = await recognizeStructureImage(file, controller.signal);
      if (controller.signal.aborted || (ketcher.isCurrent && !ketcher.isCurrent())) return false;
      const molfile = result.molfile?.trim() ?? "";
      const recognizedSmiles = result.smiles.trim();
      if (!molfile && !recognizedSmiles) {
        throw new Error("识别结果未返回结构。");
      }
      setIsFlipped(false);
      setFeedback("正在写入 2D 画布...");
      const nextSmiles = await loadRecognizedStructure(ketcher, molfile, recognizedSmiles);
      applySmiles(nextSmiles, true, ketcher);
      setFeedback(
        result.warnings.length > 0
          ? `图片结构已导入：${result.warnings[0]}`
          : "图片结构已导入。"
      );
      return true;
    } catch (error) {
      if (controller.signal.aborted) {
        return false;
      }
      console.error("Failed to import structure image for Tg reverse design", error);
      const message = error instanceof Error ? error.message : "图片导入失败。";
      try {
        if (previousSnapshot) await restoreEditorSnapshot(ketcher, previousSnapshot);
        setIsFlipped(previousFlipped);
        setFeedback(`${message} 已恢复原画布。`, "error");
      } catch (restoreError) {
        console.error("Failed to restore Tg Ketcher canvas", restoreError);
        setFeedback(`${message} 原画布恢复失败，请手动检查。`, "error");
      }
      return false;
    } finally {
      finishMutation();
      if (importAbortRef.current === controller) {
        importAbortRef.current = null;
        setIsImportingImage(false);
        if (fileInputRef.current) {
          fileInputRef.current.value = "";
        }
      }
    }
  }

  async function toggle3D() {
    if (preparing3DRef.current || flipMotion.locked.current || isImportingImage || isClearing || isSyncing) {
      return false;
    }
    preparing3DRef.current = true;
    setIsPreparing3D(true);
    try {
      const valid = await flushSmilesDraft();
      if (!mountedRef.current) return false;
      if (!valid) {
        setFeedback("请先修正当前 SMILES，再切换 3D 构象。", "error");
        return false;
      }
      if (!isFlipped) {
        const nextSmiles = getKetcher()
          ? await syncSmilesFromCanvas({ preserveExisting: true })
          : smilesRef.current.trim();
        if (!mountedRef.current) return false;
        if (!nextSmiles) {
          setFeedback("请先绘制或导入聚合物结构。", "error");
          return false;
        }
      }
      flipMotion.start();
      setIsFlipped((current) => !current);
      return true;
    } finally {
      preparing3DRef.current = false;
      if (mountedRef.current) setIsPreparing3D(false);
    }
  }

  async function resolveSmilesForSearch() {
    const current = workspace.guard();
    if (!mountedRef.current || identityEpoch !== getSessionEpoch()) return "";
    if (!(await flushSmilesDraft())) {
      setFeedback("请先修正当前 SMILES，再提交任务。");
      return "";
    }
    const synchronized = await syncSmilesFromCanvas({
      preserveExisting: true,
      quiet: true
    });
    if (!synchronized) {
      setFeedback("请先绘制或导入聚合物结构。");
      return "";
    }
    try {
      const revision = workspace.getSnapshot().revision;
      assertSessionEpoch(identityEpoch);
      const result = guest ? { standardized_smiles: synchronized } : await standardizeSmiles({ smiles: synchronized });
      if (!mountedRef.current || identityEpoch !== getSessionEpoch() || !current() || revision !== workspace.getSnapshot().revision) return "";
      const standardized = result.standardized_smiles.trim();
      const reliableSmiles = shouldAdoptEditorSmiles(synchronized, standardized)
        ? standardized
        : synchronized;
      workspace.commitSmiles(reliableSmiles, true);
      smilesRef.current = reliableSmiles;
      return reliableSmiles;
    } catch (error) {
      if (!mountedRef.current || identityEpoch !== getSessionEpoch()) return "";
      console.error("Failed to standardize Tg search SMILES", error);
      setFeedback("SMILES 标准化失败，任务未提交。请检查结构有效性后重试。");
      return "";
    }
  }

  async function captureCanvasImage(signal?: AbortSignal): Promise<Blob | null> {
    assertSessionEpoch(identityEpoch);
    const ketcher = getKetcher();
    if (!ketcher || typeof ketcher.getKet !== "function" || typeof ketcher.generateImage !== "function") {
      throw new Error("画板图片接口尚未就绪，AI 将使用 SMILES 作为兜底。请稍后可重试。");
    }
    try {
      let sourceKet = await withTimeout(ketcher.getKet(), TG_CANVAS_RENDER_TIMEOUT_MS, signal);
      if (signal?.aborted) throw abortError();
      let parsed = parseKetcherDocument(sourceKet);
      let renderSource = sourceKet;
      let sourceKey = `ket:${sourceKet}`;
      if (parsed && isEmptyKetcherDocument(parsed)) {
        let editorSmiles = "";
        try {
          editorSmiles = await withTimeout(
            readEditorSmiles(ketcher),
            TG_CANVAS_RENDER_TIMEOUT_MS,
            signal
          );
        } catch (error) {
          if (error instanceof DOMException && error.name === "AbortError") throw error;
        }
        const sharedSmiles = smilesRef.current.trim();
        if (!editorSmiles && !sharedSmiles) {
          canvasImageCacheRef.current = null;
          return null;
        }

        // Ketcher may expose the new SMILES a few frames before getKet() has
        // committed its nodes. Retry briefly so an immediate AI request does
        // not mistake a populated editor for an empty canvas.
        const retryDeadline = Date.now() + TG_CANVAS_KET_STABILITY_TIMEOUT_MS;
        while (Date.now() < retryDeadline && parsed && isEmptyKetcherDocument(parsed)) {
          const remaining = retryDeadline - Date.now();
          await withTimeout(
            delay(Math.min(TG_CANVAS_KET_RETRY_INTERVAL_MS, remaining)),
            Math.min(TG_CANVAS_KET_RETRY_INTERVAL_MS, remaining) + 100,
            signal
          );
          try {
            sourceKet = await withTimeout(
              ketcher.getKet(),
              Math.max(1, retryDeadline - Date.now()),
              signal
            );
            parsed = parseKetcherDocument(sourceKet);
          } catch (error) {
            if (error instanceof DOMException && error.name === "AbortError") throw error;
            break;
          }
        }

        if (parsed && isEmptyKetcherDocument(parsed)) {
          let molfile = "";
          try {
            molfile = await withTimeout(
              readEditorMolfile(ketcher),
              TG_CANVAS_RENDER_TIMEOUT_MS,
              signal
            );
          } catch (error) {
            if (error instanceof DOMException && error.name === "AbortError") throw error;
          }
          if (!molfileHasAtoms(molfile)) {
            throw new Error("画板结构尚未完成图像提交，请稍后重试。");
          }
          // Molfile remains local and is only handed back to Ketcher's image
          // renderer. The multipart request still receives PNG bytes only.
          renderSource = molfile;
          sourceKey = `molfile:${molfile}`;
          parsed = null;
        }
      }
      const cleanedKet = parsed
        ? JSON.stringify(stripKetcherSelectedFields(parsed))
        : renderSource;
      if (parsed) sourceKey = `ket:${cleanedKet}`;
      const cached = canvasImageCacheRef.current;
      if (cached?.sourceKey === sourceKey) return cached.blob;
      const rendered = await withTimeout(
        ketcher.generateImage(cleanedKet, {
          outputFormat: "png",
          backgroundColor: "255, 255, 255",
          "image-resolution": 144
        }),
        TG_CANVAS_RENDER_TIMEOUT_MS,
        signal
      );
      const parentRealmPng = await withTimeout(
        adoptKetcherPng(rendered),
        TG_CANVAS_RENDER_TIMEOUT_MS,
        signal
      );
      assertSessionEpoch(identityEpoch);
      const normalized = await withTimeout(
        normalizeTgCanvasImage(parentRealmPng),
        TG_CANVAS_RENDER_TIMEOUT_MS,
        signal
      );
      assertSessionEpoch(identityEpoch);
      canvasImageCacheRef.current = { sourceKey, blob: normalized };
      return normalized;
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") throw error;
      console.error("Failed to capture Tg canvas image", error);
      setFeedback("画板快照生成失败，本轮 AI 将使用 SMILES 兜底；可稍后重试。");
      throw error instanceof Error ? error : new Error("画板快照生成失败。");
    }
  }

  async function peekCanvasState(): Promise<TgCanvasPeekState> {
    const sharedSmiles = smilesRef.current.trim();
    const ketcher = getKetcher();
    if (!ketcher) {
      return {
        smiles: sharedSmiles,
        canvasDirty: false,
        editorReady: false,
        viewMode: isFlipped ? "3d" : "2d",
        busy: isBusy,
        revisionKey: JSON.stringify([document.revision, document.dirty, sharedSmiles, null, false, isFlipped, isBusy])
      };
    }
    try {
      const editorSmiles = await readEditorSmiles(ketcher);
      let canvasConsistent = isProtectedCanvasConsistent(sharedSmiles, editorSmiles);
      let sharedIdentity = sharedSmiles;
      let editorIdentity = editorSmiles;
      if (!canvasConsistent && sharedSmiles && editorSmiles) {
        const [canonicalShared, canonicalEditor] = await Promise.all([
          canonicalizeSmiles(sharedSmiles),
          canonicalizeSmiles(editorSmiles)
        ]);
        if (canonicalShared !== null) sharedIdentity = canonicalShared;
        if (canonicalEditor !== null) editorIdentity = canonicalEditor;
        canvasConsistent = canonicalShared !== null && canonicalShared === canonicalEditor;
      }
      const reliableSmiles = editorSmiles
        ? shouldAdoptEditorSmiles(sharedSmiles, editorSmiles)
          ? editorSmiles
          : sharedSmiles || editorSmiles
        : sharedSmiles;
      return {
        smiles: reliableSmiles,
        canvasDirty: !canvasConsistent,
        editorReady: isEditorReady,
        viewMode: isFlipped ? "3d" : "2d",
        busy: isBusy,
        revisionKey: JSON.stringify([document.revision, document.dirty, sharedIdentity, editorIdentity, isEditorReady, isFlipped, isBusy])
      };
    } catch {
      return {
        smiles: sharedSmiles,
        // Fail closed: when Ketcher cannot be read we cannot prove that its
        // canvas still matches the shared SMILES used to ground an AI action.
        canvasDirty: true,
        editorReady: isEditorReady,
        viewMode: isFlipped ? "3d" : "2d",
        busy: isBusy,
        revisionKey: JSON.stringify([document.revision, document.dirty, sharedSmiles, "read-error", isEditorReady, isFlipped, isBusy])
      };
    }
  }

  async function syncBeforeLeave(signal?: AbortSignal) {
    const current = workspace.guard();
    const active = () => mountedRef.current && current() && !signal?.aborted;
    if (!active()) return { status: "failed" as const, message: "画板操作已失效。" };
    // Restoration belongs to the shared document, not to a text import. In a
    // locked incoming page, waiting for ready here can prevent restoration
    // itself. Keep its draft for the next owner and save only actual edits.
    if (workspace.getSnapshot().status === "loading") return workspace.saveForNavigation();
    let revision: number;
    do {
      revision = smilesDraftRevisionRef.current;
      await flushSmilesDraft();
      if (!active()) return { status: "failed" as const, message: "画板操作已失效。" };
    } while (revision !== smilesDraftRevisionRef.current);
    return workspace.saveForNavigation();
  }

  async function copySmiles(sourceValue?: string) {
    const value = (sourceValue ?? smilesRef.current).trim();
    if (!value) {
      return;
    }
    try {
      await navigator.clipboard.writeText(value);
      setCopyState("copied");
      setFeedback("SMILES 已复制。");
    } catch {
      setCopyState("failed");
      setFeedback("复制失败，请手动选择 SMILES。", "error");
    } finally {
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(() => {
        copyTimerRef.current = null;
        setCopyState("idle");
      }, 1200);
    }
  }

  async function captureDocument(signal?: AbortSignal) {
    const active = workspace.guard();
    const draftRevision = smilesDraftRevisionRef.current;
    if (!mountedRef.current || signal?.aborted || identityEpoch !== getSessionEpoch()) throw new Error("画板操作已失效。");
    if (!(await flushSmilesDraft())) throw new Error("请先修正当前 SMILES，再保存结构。");
    if (!active() || !mountedRef.current || identityEpoch !== getSessionEpoch() || draftRevision !== smilesDraftRevisionRef.current) throw new Error("输入已变化，请重新保存。");
    const result = await workspace.captureDocument(signal);
    if (!active() || !mountedRef.current || identityEpoch !== getSessionEpoch() || signal?.aborted) throw new Error("画板操作已失效。");
    return result;
  }
  const captureRef = useRef(captureDocument);
  captureRef.current = captureDocument;
  useEffect(() => workspace.registerDocumentCapture(signal => captureRef.current(signal)), [workspace]);

  async function restoreDocument(saved: StructureDocument, signal?: AbortSignal, smilesOnly = false) {
    const active = workspace.guard();
    const backup = workspace.getSnapshot();
    if (workspace.getSnapshot().documentBusy || isBusy) throw new Error("画板正在更新，请稍后重试。");
    if (smilesDraftTimerRef.current !== null) window.clearTimeout(smilesDraftTimerRef.current);
    smilesDraftTimerRef.current = null;
    const draftRevision = ++smilesDraftRevisionRef.current;
    await smilesDraftQueueRef.current;
    if (!active() || identityEpoch !== getSessionEpoch() || signal?.aborted) throw new Error("画板操作已失效。");
    if (draftRevision !== smilesDraftRevisionRef.current || backup.draft !== workspace.getSnapshot().draft || backup.draftError !== workspace.getSnapshot().draftError) throw new Error("输入已变化，请重新载入结构。");
    workspace.setDraft(backup.draft, backup.draftError);
    await workspace.restoreDocument(saved, signal, smilesOnly);
    if (identityEpoch !== getSessionEpoch() || !mountedRef.current) return;
    setIsFlipped(false);
    canvasImageCacheRef.current = null;
    adoptCanvasSmiles();
    onStructureChanged();
    setFeedback(smilesOnly ? "结构已载入，已按 SMILES 重新布局。" : "已载入保存的结构与布局。");
  }

  const isBusy =
    Boolean(document.documentBusy) ||
    isImportingImage ||
    isLoadingStructure ||
    isClearing ||
    isSyncing ||
    isFlipping ||
    smilesDraftState === "syncing";

  return {
    fileInputRef,
    isEditorReady,
    isFlipped,
    isFlipping,
    flipMotion,
    isImportingImage,
    isLoadingStructure,
    isClearing,
    isSyncing,
    isBusy,
    feedback,
    feedbackTone,
    setFeedback,
    copyState,
    smilesDraft,
    smilesDraftState,
    smilesDraftError,
    updateSmilesDraft,
    flushSmilesDraft,
    syncBeforeLeave,
    cancelSmilesDraftSync,
    adoptCanvasSmiles,
    loadStructure,
    applyTextStructure,
    clearCanvas,
    importImageFile,
    syncSmilesFromCanvas,
    toggle3D,
    peekCanvasState,
    captureCanvasImage,
    captureDocument,
    restoreDocument,
    resolveSmilesForSearch,
    copySmiles
  };
}
