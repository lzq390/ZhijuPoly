import { requestServiceAccess } from "../auth/guestAccess";
import { BrowsingRecordingControls } from "./browsing-recording/BrowsingRecording";
import { ModulePageHeader } from "./ModulePageHeader";
import { BookOpen, Hexagon, Sparkles } from "lucide-react";
import {
  forwardRef,
  useCallback,
  useEffect,
  useId,
  useImperativeHandle,
  useRef,
  useState,
  type FormEvent,
  type MouseEvent
} from "react";
import { ModuleDock } from "./module-frame/ModuleDock";
import { ModuleTools } from "./module-frame/ModuleTools";
import { TgAssistantPanel, type TgAssistantContextChip } from "./TgAssistantPanel";
import { REVERSE_DESIGN_DEMO_SMILES } from "../constants/reverseDesignDefaults";
import type { TgAssistantSession } from "../hooks/useTgAssistant";
import { useReverseDesign } from "../hooks/useReverseDesign";
import {
  useTgStructureCanvas,
  type TgSmilesDraftState
} from "../hooks/useTgStructureCanvas";
import type {
  KnowledgeNavigationRequest,
  ReverseDesignTgRequest,
  StructureWorkspaceContext,
  TgAssistantOperation,
  TgAssistantPageContext
} from "../types";
import "../styles/structure-workbench.css";
import "../styles/precision-foundation.css";
import "../styles/precision-workbench.css";
import "../styles/reverse-design.css";
import "../styles/tg-reverse-design-workbench.css";
import type { StructureCanvasOwnerHandle } from "./StructureWorkbenchPage";
import { TG_STRUCTURE_EXAMPLES } from "./reverse-design/examples";
import { ReverseDesignPanel } from "./reverse-design/ReverseDesignPanel";
import { TG_STRUCTURE_FACTS_HELP_ID, TgReverseDesignHelp } from "./reverse-design/TgReverseDesignHelp";
import { StructureFactsStrip } from "./homopolymer-prediction/StructureFactsStrip";
import { displaySmiles, withDisplayMinus } from "./homopolymer-prediction/predictionFormat";
import { useStructureDescriptors } from "./homopolymer-prediction/useStructureDescriptors";
import { StructureCanvasSurface } from "./structure-workbench/StructureCanvasSurface";

type ReverseDesignPageProps = {
  structure: StructureWorkspaceContext;
  onOpenKnowledge: (request: KnowledgeNavigationRequest) => void;
  assistant: TgAssistantSession;
};

type TgAssistantSuggestionContext = {
  isLoading: boolean;
  searchFailed: boolean;
  hasResultData: boolean;
  resultCount: number;
  parametersDirty: boolean;
  editorReady: boolean;
  smilesState: TgSmilesDraftState;
  hasSmiles: boolean;
  validationMessage: string | null;
  targetTg: number | null;
};

export function getTgAssistantSuggestions({
  isLoading,
  searchFailed,
  hasResultData,
  resultCount,
  parametersDirty,
  editorReady,
  smilesState,
  hasSmiles,
  validationMessage,
  targetTg
}: TgAssistantSuggestionContext) {
  if (isLoading) {
    return [
      "根据当前扫描进度判断搜索是否正常",
      "当前命中率反映了哪些筛选限制？",
      "搜索完成后应优先比较哪些候选？"
    ];
  }
  if (searchFailed) {
    return [
      "根据当前错误定位搜索失败原因",
      "当前结构或参数中哪一项最可能导致失败？",
      "给出保留当前设置的安全重试方案"
    ];
  }
  if (!editorReady) {
    return [
      "围绕当前目标 Tg 规划结构设计方向",
      "为首轮搜索建议参数范围",
      "编辑器就绪后应优先检查哪些内容？"
    ];
  }
  if (smilesState === "error") {
    return [
      "检查当前 SMILES 为什么无效",
      "在保留设计意图的前提下修正这个 SMILES",
      "检查括号、化学键和环闭合是否完整"
    ];
  }
  if (smilesState === "pending" || smilesState === "syncing") {
    return [
      "同步完成后分析结构中影响 Tg 的关键片段",
      "同步完成后评估当前搜索参数是否合适",
      "同步完成后检查结构与参数是否可以搜索"
    ];
  }
  if (validationMessage) {
    return [
      `解释并修正当前参数错误：${validationMessage}`,
      "根据当前目标推荐一组有效搜索参数",
      "说明三个搜索参数的有效范围和取值权衡"
    ];
  }
  if (hasResultData && parametersDirty) {
    return [
      "比较当前参数与上次搜索参数的差异",
      "判断这些参数改动会怎样影响候选结果",
      "检查当前设置并生成重新搜索确认"
    ];
  }
  if (hasResultData && resultCount > 0) {
    return [
      "比较当前页候选并给出优先验证顺序",
      "解释 Tg 差与结构相似度之间的权衡",
      "分析排名靠前候选的关键结构差异"
    ];
  }
  if (hasResultData) {
    return [
      "分析本次没有候选的最可能原因",
      "建议下一轮相似度阈值和候选数量",
      "判断下一步应先调整参数还是修改结构"
    ];
  }
  if (!hasSmiles) {
    const target = typeof targetTg === "number" && Number.isFinite(targetTg)
      ? `${targetTg} °C`
      : "当前目标 Tg";
    return [
      `为 ${target} 推荐一个可编辑的起始 SMILES`,
      `哪些结构特征最可能帮助接近 ${target}？`,
      "为首轮搜索建议相似度阈值和候选数量"
    ];
  }
  return [
    "分析当前结构中影响 Tg 的关键片段",
    "根据当前结构评估搜索参数是否合适",
    "检查结构与参数后生成运行搜索确认"
  ];
}

function validateRequest(request: ReverseDesignTgRequest) {
  if (request.target_tg === null || !Number.isFinite(request.target_tg)) {
    return "目标 Tg 必须为有效数值。";
  }
  if (
    !Number.isFinite(request.similarity_threshold) ||
    request.similarity_threshold < 0 ||
    request.similarity_threshold > 1
  ) {
    return "相似度阈值必须在 0–1 之间。";
  }
  if (
    !Number.isInteger(request.candidate_size) ||
    request.candidate_size < 1 ||
    request.candidate_size > 200
  ) {
    return "候选数量必须为 1–200 的整数。";
  }
  return null;
}

function requestsDiffer(
  draft: ReverseDesignTgRequest,
  submitted: ReverseDesignTgRequest | null
) {
  if (!submitted) return false;
  return (
    draft.target_tg !== submitted.target_tg ||
    draft.similarity_threshold !== submitted.similarity_threshold ||
    draft.candidate_size !== submitted.candidate_size
  );
}

export const ReverseDesignPage = forwardRef<
  StructureCanvasOwnerHandle,
  ReverseDesignPageProps
>(function ReverseDesignPage({ structure, onOpenKnowledge, assistant }, forwardedRef) {
  const reverseDesign = useReverseDesign();
  // The assistant and the usage help share the module dock; conditions and results stay beside the canvas.
  const [dockOpen, setDockOpen] = useState(false);
  const [dockTab, setDockTab] = useState<"assistant" | "help">("assistant");
  const [helpTarget, setHelpTarget] = useState<string | null>(null);
  const [hasActivated3D, setHasActivated3D] = useState(false);
  const [resultPage, setResultPage] = useState(1);
  // Set when 运行搜索 found nothing to submit; the hint under the button says so until a structure arrives.
  const [structureMissing, setStructureMissing] = useState(false);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const formRef = useRef<HTMLFormElement | null>(null);
  const firstFieldRef = useRef<HTMLInputElement | null>(null);
  const resultsHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const assistantButtonRef = useRef<HTMLButtonElement | null>(null);
  const helpButtonRef = useRef<HTMLButtonElement | null>(null);
  const dockTriggerRef = useRef<HTMLElement | null>(null);
  const dockId = useId();
  const revisionRef = useRef(globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-tg`);
  const lastCanvasRevisionRef = useRef<string | null>(null);

  const handleStructureChanged = useCallback(() => {
    revisionRef.current = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-structure`;
    reverseDesign.reset();
    setResultPage(1);
    assistant.addDivider("结构已变化");
  }, [assistant, reverseDesign]);

  const canvas = useTgStructureCanvas({ structure, onStructureChanged: handleStructureChanged });

  useEffect(() => {
    if (structure.smiles.trim() || canvas.smilesDraft.trim()) setStructureMissing(false);
  }, [structure.smiles, canvas.smilesDraft]);

  // Facts follow the committed structure; a SMILES draft that failed to parse already explains itself.
  const descriptorState = useStructureDescriptors(canvas.smilesDraftState === "error" ? "" : structure.smiles);

  function markAssistantRevision(label: string) {
    revisionRef.current = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${label}`;
  }

  // Ctrl/⌘ + Enter runs the search from anywhere on the page, as on the other precision pages.
  useEffect(() => {
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key !== "Enter" || !(event.ctrlKey || event.metaKey) || event.defaultPrevented) return;
      const target = event.target;
      if (target instanceof Node && target !== document.body && !rootRef.current?.contains(target)) return;
      if (target instanceof Element && target.closest(".np-module-dock")) return;
      event.preventDefault();
      formRef.current?.requestSubmit();
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, []);

  useEffect(() => {
    if (!helpTarget || !dockOpen || dockTab !== "help") return;
    const frame = window.requestAnimationFrame(() => {
      document.getElementById(helpTarget)?.scrollIntoView({ block: "start" });
      setHelpTarget(null);
    });
    return () => window.cancelAnimationFrame(frame);
  }, [helpTarget, dockOpen, dockTab]);

  // One dock, one tab at a time: the same header button closes it, the other switches tabs.
  function toggleDock(tab: "assistant" | "help", trigger: HTMLElement | null) {
    dockTriggerRef.current = trigger;
    if (dockOpen && dockTab === tab) {
      setDockOpen(false);
      return;
    }
    setDockTab(tab);
    setDockOpen(true);
  }

  function openStructureFactsHelp(trigger: HTMLElement | null) {
    dockTriggerRef.current = trigger;
    setDockTab("help");
    setDockOpen(true);
    setHelpTarget(TG_STRUCTURE_FACTS_HELP_ID);
  }

  /** Brings the conditions into view; focus moves only when someone asked to go there, to the first invalid field. */
  function revealParameters(focus: boolean) {
    formRef.current?.scrollIntoView({ block: "nearest" });
    if (!focus) return;
    const invalid = formRef.current?.querySelector<HTMLInputElement>('input[aria-invalid="true"]');
    (invalid ?? firstFieldRef.current)?.focus();
  }

  function revealResults() {
    resultsHeadingRef.current?.scrollIntoView({ block: "nearest" });
    resultsHeadingRef.current?.focus();
  }

  useImperativeHandle(
    forwardedRef,
    () => ({
      syncBeforeLeave: canvas.syncBeforeLeave
    }),
    [canvas]
  );

  const validationMessage = validateRequest(reverseDesign.request);
  const parametersDirty = requestsDiffer(reverseDesign.request, reverseDesign.submittedRequest);
  const operationBusy = canvas.isBusy || reverseDesign.isLoading;
  const smilesSyncBlocked = canvas.smilesDraftState !== "synced";
  const searchFailed = Boolean(reverseDesign.error) ||
    reverseDesign.job?.status === "failed" ||
    reverseDesign.job?.status === "cancelled";
  const resultCount = reverseDesign.data?.total ?? reverseDesign.job?.matched_count ?? 0;
  const resultStatus = reverseDesign.isLoading
    ? "候选搜索中"
    : searchFailed
      ? "搜索需要检查"
      : reverseDesign.data
        ? `${resultCount} 个候选`
        : "尚未搜索";

  const revisionKey = JSON.stringify([
    structure.smiles,
    canvas.smilesDraft,
    canvas.smilesDraftState,
    canvas.smilesDraftError,
    reverseDesign.request.target_tg,
    reverseDesign.request.similarity_threshold,
    reverseDesign.request.candidate_size,
    reverseDesign.submittedRequest?.smiles,
    reverseDesign.submittedRequest?.target_tg,
    reverseDesign.job?.status,
    reverseDesign.data?.query_time_ms,
    reverseDesign.data?.total,
    resultPage,
    canvas.isEditorReady,
    canvas.isFlipped,
    canvas.isBusy
  ]);

  useEffect(() => {
    revisionRef.current = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-revision`;
  }, [revisionKey]);

  useEffect(() => {
    setResultPage(1);
  }, [reverseDesign.data]);

  function updateRequest(partial: Partial<ReverseDesignTgRequest>) {
    reverseDesign.setRequest({ ...reverseDesign.request, ...partial });
  }

  async function toggle3D() {
    const activating = !canvas.isFlipped;
    const changed = await canvas.toggle3D();
    if (changed && activating) setHasActivated3D(true);
  }

  async function performSearch(draft: ReverseDesignTgRequest) {
    if (!requestServiceAccess()) return false;
    if (smilesSyncBlocked) {
      canvas.setFeedback("请等待 SMILES 同步完成，或先修正当前输入。");
      return false;
    }
    if (validateRequest(draft) || canvas.isBusy || reverseDesign.isLoading) return false;
    const smiles = await canvas.resolveSmilesForSearch();
    if (!smiles) {
      // Said once, under the button that was pressed, rather than also in the SMILES box.
      setStructureMissing(true);
      canvas.setFeedback(null);
      return false;
    }
    setStructureMissing(false);
    canvas.setFeedback(null);

    const request: ReverseDesignTgRequest = { ...draft, smiles };
    setResultPage(1);
    assistant.addDivider("已开始新的 Tg 候选搜索");
    void reverseDesign.submit(request);
    return true;
  }

  async function handleSearch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!(await performSearch(reverseDesign.request)) && validateRequest(reverseDesign.request)) {
      revealParameters(true);
    }
  }

  function skipTo(event: MouseEvent<HTMLAnchorElement>, selector: string) {
    event.preventDefault();
    rootRef.current?.querySelector<HTMLElement>(selector)?.focus();
  }

  async function captureAssistantContext(): Promise<TgAssistantPageContext> {
    const peek = await canvas.peekCanvasState();
    if (lastCanvasRevisionRef.current !== null && peek.revisionKey !== lastCanvasRevisionRef.current) {
      revisionRef.current = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-canvas`;
    }
    lastCanvasRevisionRef.current = peek.revisionKey;
    const request = reverseDesign.request;
    const validationError = canvas.smilesDraftError
      ? { field: "structure" as const, message: canvas.smilesDraftError }
      : request.target_tg === null || !Number.isFinite(request.target_tg)
        ? { field: "target_tg" as const, message: "目标 Tg 必须为有效数值。" }
        : !Number.isFinite(request.similarity_threshold) || request.similarity_threshold < 0 || request.similarity_threshold > 1
          ? { field: "similarity_threshold" as const, message: "相似度阈值必须在 0–1 之间。" }
          : !Number.isInteger(request.candidate_size) || request.candidate_size < 1 || request.candidate_size > 200
            ? { field: "candidate_size" as const, message: "候选数量必须为 1–200 的整数。" }
            : null;
    const start = (resultPage - 1) * 5;
    const candidates = reverseDesign.data?.results.slice(start, start + 5) ?? [];
    const submitted = reverseDesign.submittedRequest;
    return {
      type: "tg_reverse_design",
      version: 1,
      captured_at: new Date().toISOString(),
      action_context_revision: revisionRef.current,
      structure: {
        smiles: (smilesSyncBlocked ? canvas.smilesDraft.trim() : peek.smiles) || null,
        canvas_dirty: peek.canvasDirty || smilesSyncBlocked,
        editor_ready: peek.editorReady,
        view_mode: peek.viewMode,
        busy: peek.busy || canvas.smilesDraftState === "syncing"
      },
      draft_parameters: {
        target_tg: Number.isFinite(request.target_tg) ? request.target_tg : null,
        similarity_threshold:
          Number.isFinite(request.similarity_threshold) &&
          request.similarity_threshold >= 0 &&
          request.similarity_threshold <= 1
            ? request.similarity_threshold
            : null,
        candidate_size:
          Number.isInteger(request.candidate_size) &&
          request.candidate_size >= 1 &&
          request.candidate_size <= 200
            ? request.candidate_size
            : null
      },
      submitted_request: submitted?.target_tg == null ? null : {
        smiles: submitted.smiles,
        target_tg: submitted.target_tg,
        similarity_threshold: submitted.similarity_threshold,
        candidate_size: submitted.candidate_size
      },
      parameters_dirty: parametersDirty,
      validation_error: validationError,
      job: reverseDesign.job ? {
        status: reverseDesign.job.status,
        scanned_rows: reverseDesign.job.scanned_rows,
        matched_count: reverseDesign.job.matched_count,
        current_tg_radius: reverseDesign.job.current_tg_radius,
        best_similarity_score: reverseDesign.job.best_similarity_score,
        message: reverseDesign.job.status === "pending"
          ? "Tg 搜索已排队。"
          : reverseDesign.job.status === "running"
            ? "正在按目标 Tg 绝对差向两侧扫描。"
            : reverseDesign.job.status === "found_enough"
              ? "已达到请求的候选数量。"
              : reverseDesign.job.status === "exhausted"
                ? "PI 数据库已扫描完成，但可能未达到请求数量。"
                : reverseDesign.job.status === "cancelled"
                  ? "Tg 搜索已取消。"
                  : null
      } : null,
      result_view: reverseDesign.data ? {
        total: reverseDesign.data.total,
        page: resultPage,
        page_size: 5,
        // Results are always in view beside the canvas; the field keeps the assistant contract.
        drawer_open: true,
        visible_candidates: candidates.map((candidate) => ({
          rank: candidate.rank,
          polymer_smiles: candidate.canonical_polym || candidate.polymer_smiles || null,
          monomer_a_smiles: candidate.monomer_a_smiles || null,
          monomer_b_smiles: candidate.monomer_b_smiles || null,
          monomer_a_iupac: candidate.monomer_a_iupac,
          monomer_b_iupac: candidate.monomer_b_iupac,
          tg_value: candidate.tg_value,
          tg_difference: candidate.tg_difference,
          similarity_score: candidate.similarity_score
        }))
      } : null,
      error: reverseDesign.error ? "Tg 搜索失败，请检查结构与服务状态后重试。" : null
    };
  }

  async function applyAssistantOperations(
    operations: TgAssistantOperation[],
    basisRevision: string
  ): Promise<{ status: "applied" | "expired" | "failed"; detail?: string }> {
    const latestPeek = await canvas.peekCanvasState();
    if (lastCanvasRevisionRef.current !== null && latestPeek.revisionKey !== lastCanvasRevisionRef.current) {
      revisionRef.current = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-canvas-confirm`;
    }
    lastCanvasRevisionRef.current = latestPeek.revisionKey;
    if (basisRevision !== revisionRef.current) {
      return { status: "expired", detail: "页面状态已变化，请重新生成操作。" };
    }
    if (reverseDesign.isLoading) {
      return { status: "expired", detail: "搜索状态已变化，当前操作不能执行。" };
    }

    let nextRequest = { ...reverseDesign.request };
    let runSearch = false;
    let hasParameterChange = false;
    const operationTypes = operations.map((operation) => operation.type).join(",");
    if (!["set_parameters", "run_search", "set_parameters,run_search", "set_structure"].includes(operationTypes)) {
      return { status: "failed", detail: "操作组合无效，未修改页面。" };
    }

    if (operationTypes === "set_structure") {
      if (smilesSyncBlocked) {
        return { status: "expired", detail: "SMILES 输入状态已变化，请等待同步后重新生成操作。" };
      }
      const operation = operations[0];
      if (operation.type !== "set_structure" || !operation.smiles.trim() || operation.smiles.length > 8000) {
        return { status: "failed", detail: "建议结构无效，未修改画板。" };
      }
      if (!canvas.isEditorReady || canvas.isBusy) {
        return { status: "expired", detail: "结构编辑器当前不可用或正在处理其他操作。" };
      }
      const loaded = await canvas.loadStructure(operation.smiles);
      return loaded
        ? { status: "applied" }
        : { status: "failed", detail: "结构加载失败，原画板已恢复。" };
    }

    for (const operation of operations) {
      if (operation.type === "set_parameters") {
        const patch = operation.parameters;
        if (patch.target_tg !== undefined && (patch.target_tg === null || !Number.isFinite(patch.target_tg))) {
          return { status: "failed", detail: "目标 Tg 参数无效。" };
        }
        if (
          patch.similarity_threshold !== undefined &&
          (!Number.isFinite(patch.similarity_threshold) || patch.similarity_threshold < 0 || patch.similarity_threshold > 1)
        ) {
          return { status: "failed", detail: "相似度阈值参数无效。" };
        }
        if (
          patch.candidate_size !== undefined &&
          (!Number.isInteger(patch.candidate_size) || patch.candidate_size < 1 || patch.candidate_size > 200)
        ) {
          return { status: "failed", detail: "候选数量参数无效。" };
        }
        hasParameterChange = Object.entries(patch).some(
          ([key, value]) => reverseDesign.request[key as keyof ReverseDesignTgRequest] !== value
        );
        nextRequest = { ...nextRequest, ...patch };
      } else {
        runSearch = true;
      }
    }

    if (operations.some((operation) => operation.type === "set_parameters") && !hasParameterChange) {
      return { status: "failed", detail: "当前参数已经是建议值，未执行重复修改。" };
    }
    const error = validateRequest(nextRequest);
    if (error) return { status: "failed", detail: error };
    reverseDesign.setRequest(nextRequest);
    if (runSearch) {
      const submitted = await performSearch(nextRequest);
      return submitted
        ? { status: "applied" }
        : { status: "failed", detail: "结构同步或标准化失败，参数已保留但搜索未提交。" };
    }
    revealParameters(false);
    return { status: "applied" };
  }

  useEffect(() => assistant.registerAdapter({
    captureContext: captureAssistantContext,
    captureCanvasImage: canvas.captureCanvasImage,
    getRevision: () => revisionRef.current,
    getDraftParameters: () => ({
      target_tg: Number.isFinite(reverseDesign.request.target_tg) ? reverseDesign.request.target_tg : null,
      similarity_threshold:
        Number.isFinite(reverseDesign.request.similarity_threshold) &&
        reverseDesign.request.similarity_threshold >= 0 &&
        reverseDesign.request.similarity_threshold <= 1
          ? reverseDesign.request.similarity_threshold
          : null,
      candidate_size:
        Number.isInteger(reverseDesign.request.candidate_size) &&
        reverseDesign.request.candidate_size >= 1 &&
        reverseDesign.request.candidate_size <= 200
          ? reverseDesign.request.candidate_size
          : null
    }),
    getStructureSmiles: () => canvas.smilesDraftState === "synced"
      ? (canvas.smilesDraft.trim() || null)
      : null,
    navigate: (target) => {
      if (target === "parameters") revealParameters(true);
      else revealResults();
    },
    applyOperations: applyAssistantOperations
  }));

  const assistantSuggestions = getTgAssistantSuggestions({
    isLoading: reverseDesign.isLoading,
    searchFailed,
    hasResultData: Boolean(reverseDesign.data),
    resultCount: reverseDesign.data?.total ?? 0,
    parametersDirty,
    editorReady: canvas.isEditorReady,
    smilesState: canvas.smilesDraftState,
    hasSmiles: Boolean(canvas.smilesDraft.trim()),
    validationMessage,
    targetTg: Number.isFinite(reverseDesign.request.target_tg)
      ? reverseDesign.request.target_tg
      : null
  });

  const localDiagnostic = reverseDesign.isLoading
    ? `搜索正在进行：已检查 ${reverseDesign.job?.scanned_rows ?? 0} 条数据，找到 ${reverseDesign.job?.matched_count ?? 0} 个候选。`
    : searchFailed
      ? "当前搜索需要检查，可查看错误后再重试。"
      : reverseDesign.data && parametersDirty
        ? "当前结果属于上次提交；草稿参数已经变化。"
        : reverseDesign.data
          ? `当前有 ${reverseDesign.data.total} 个候选，可分析当前页 5 条。`
          : !canvas.isEditorReady
            ? "结构编辑器尚未就绪，请稍后重试。"
            : !canvas.smilesDraft.trim()
              ? "先绘制或导入结构，再设置 Tg、相似度阈值和候选数量。"
              : validationMessage
                ? validationMessage
                : "当前结构和参数已准备完成，可以开始搜索或向 AI 提问。";

  function parameterStatusText() {
    if (canvas.smilesDraftError) return canvas.smilesDraftError;
    if (canvas.smilesDraftState === "pending") return "等待 SMILES 输入完成后自动同步…";
    if (canvas.smilesDraftState === "syncing") return "正在校验并同步结构，请稍候…";
    if (validationMessage) return validationMessage;
    // Once results exist, the 已修改 badge and the results notice say what changed; the line stays quiet.
    if (reverseDesign.data || reverseDesign.isLoading) return "";
    return "以画板结构为参考，在 PI 数据库中找 Tg 最接近目标、且相似度不低于阈值的结构。";
  }

  const parameterHasError = Boolean(canvas.smilesDraftError || validationMessage);
  // Same wording rule as homopolymer prediction; "画板" rather than "左侧", which is wrong once the layout stacks.
  const hasStructure = Boolean(structure.smiles.trim() || canvas.smilesDraft.trim());
  const runHint = structureMissing
    ? hasStructure
      ? "结构未能提交，请检查 SMILES 后重试。"
      : "请先在画板上画出参考结构，或在 SMILES 框中输入结构。"
    : null;
  const canvasSmiles = smilesSyncBlocked ? "" : canvas.smilesDraft.trim();
  const targetTg = reverseDesign.request.target_tg;
  const targetValid = targetTg !== null && Number.isFinite(targetTg);
  const assistantContextChips: TgAssistantContextChip[] = [
    {
      id: "structure",
      label: canvas.smilesDraftState === "syncing" || canvas.smilesDraftState === "pending"
        ? "结构同步中"
        : canvas.smilesDraftState === "error"
          ? "结构输入待修正"
          : canvasSmiles ? "结构" : "尚未添加结构",
      value: canvasSmiles ? displaySmiles(canvasSmiles) : null,
      present: Boolean(canvasSmiles)
    },
    {
      id: "target",
      label: "目标 Tg",
      value: targetValid ? `${withDisplayMinus(String(targetTg))} °C` : "—",
      present: targetValid
    },
    { id: "results", label: resultStatus, value: null, present: Boolean(reverseDesign.data || reverseDesign.job) }
  ];

  return (
    <div
      ref={rootRef}
      className="np-module-page np-structure-workbench np-precision np-precision--single-unit np-tg-reverse-design"
      data-module="tg-reverse-design"
    >
      <ModulePageHeader
        meta={<span>以参考结构和目标 Tg，从 PI 数据库检索候选聚合物</span>}
        actions={
          <ModuleTools
            tools={[{
              id: "assistant",
              label: "AI 助手",
              icon: <Sparkles aria-hidden="true" />,
              pressed: dockOpen && dockTab === "assistant",
              busy: assistant.isStreaming,
              controls: dockId,
              buttonRef: assistantButtonRef,
              onClick: () => toggleDock("assistant", assistantButtonRef.current)
            }]}
            recording={<BrowsingRecordingControls module="reverseDesign" />}
            help={{
              id: "help",
              label: "使用说明",
              icon: <BookOpen aria-hidden="true" />,
              pressed: dockOpen && dockTab === "help",
              controls: dockId,
              buttonRef: helpButtonRef,
              onClick: () => toggleDock("help", helpButtonRef.current)
            }}
          />
        }
      >
        Tg 逆向设计
      </ModulePageHeader>
      <div className="np-sw-page np-module-page-body np-hp-page">
        <div className="np-module-frame np-hp-frame np-tg-frame">
          <div className="np-hp-workbench np-module-frame__main">
            <main className="np-sw-workspace np-hp-structure">
              {/* Ketcher's toolbars hold ~45 Tab stops; keyboard users can jump past them. */}
              <nav className="np-hp-skip" aria-label="跳过画板工具">
                <a href="#np-sw-smiles-label" onClick={(event) => skipTo(event, ".np-sw-smiles textarea")}>跳到 SMILES 输入</a>
                <a href="#np-tg-task" onClick={(event) => skipTo(event, ".np-tg-field input")}>跳到搜索条件</a>
              </nav>
              <StructureCanvasSurface
                structure={structure}
                canvas={canvas}
                hasActivated3D={hasActivated3D}
                operationBusy={operationBusy}
                editorTitle="Tg 逆向设计结构编辑器"
                commandbarLabel={<><span className="np-hp-glyph" aria-hidden="true"><Hexagon /></span>参考结构</>}
                clearLast
                viewSwitch="segmented"
                examples={TG_STRUCTURE_EXAMPLES}
                onLoadExample={() => canvas.loadStructure(REVERSE_DESIGN_DEMO_SMILES)}
                onImportFile={(file) => canvas.importImageFile(file)}
                onClear={() => canvas.clearCanvas()}
                onSync={() => canvas.syncSmilesFromCanvas()}
                onToggle3D={toggle3D}
                onSmilesDraftChange={() => markAssistantRevision("smiles-draft")}
                footer={
                  <StructureFactsStrip
                    state={descriptorState}
                    onOpenHelp={() => openStructureFactsHelp(
                      document.activeElement instanceof HTMLElement ? document.activeElement : null
                    )}
                  />
                }
                emptyState={(load) => (
                  <div className="np-hp-start np-tg-start">
                    <strong>在这里画出参考结构</strong>
                    <p>搜索以这个结构为相似度参考；也可以从示例开始：</p>
                    <ul aria-label="示例结构">
                      {TG_STRUCTURE_EXAMPLES.map((example) => (
                        <li key={example.id}>
                          <button type="button" onClick={() => load(example.smiles, example.molfile)} title={`${example.label}：${example.smiles}`}>
                            {example.image ? <img src={example.image} alt="" loading="lazy" /> : null}
                            <span>
                              <b>{example.label}</b>
                              <small>{example.description}</small>
                            </span>
                          </button>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              />
            </main>

            <ReverseDesignPanel
              formRef={formRef}
              firstFieldRef={firstFieldRef}
              resultsHeadingRef={resultsHeadingRef}
              request={reverseDesign.request}
              onRequestChange={updateRequest}
              status={parameterStatusText()}
              statusIsError={parameterHasError}
              parametersDirty={parametersDirty}
              canSearch={!validationMessage && !operationBusy && !smilesSyncBlocked}
              runHint={runHint}
              onSubmit={(event) => void handleSearch(event)}
              loading={reverseDesign.isLoading}
              error={reverseDesign.error}
              data={reverseDesign.data}
              job={reverseDesign.job}
              submittedRequest={reverseDesign.submittedRequest}
              page={resultPage}
              onPageChange={setResultPage}
              onOpenKnowledge={onOpenKnowledge}
            />
          </div>
          <ModuleDock
            id={dockId}
            className="np-tg-dock"
            open={dockOpen}
            tabs={[
              {
                id: "assistant",
                label: "AI 助手",
                icon: <Sparkles aria-hidden="true" />,
                fill: true,
                content: (
                  <TgAssistantPanel
                    assistant={assistant}
                    contextChips={assistantContextChips}
                    localDiagnostic={localDiagnostic}
                    contextualSuggestions={assistantSuggestions}
                  />
                )
              },
              {
                id: "help",
                label: "使用说明",
                icon: <BookOpen aria-hidden="true" />,
                content: <TgReverseDesignHelp />
              }
            ]}
            activeTab={dockTab}
            onClose={() => setDockOpen(false)}
            returnFocusRef={dockTriggerRef}
            initialFocusSelector={dockTab === "assistant" ? 'textarea[aria-label="发送给 AI 助手的消息"]' : undefined}
          />
        </div>
      </div>
    </div>
  );
});
