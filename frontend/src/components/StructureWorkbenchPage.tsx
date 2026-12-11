import { BrowsingRecordingControls } from "./browsing-recording/BrowsingRecording";
import type { StructureSyncResult } from "../structure/workspace";
import { ModulePageHeader } from "./ModulePageHeader";
import {
  forwardRef,
  useCallback,
  useEffect,
  useId,
  useImperativeHandle,
  useRef,
  useState,
  type MouseEvent
} from "react";
import { BookOpen, Compass, Hexagon, ImageUp, LayoutGrid, PenLine, Route, ScanSearch, ShieldCheck, Sparkles } from "lucide-react";
import { useTgStructureCanvas } from "../hooks/useTgStructureCanvas";
import type { StructureWorkspaceContext } from "../types";
import "../styles/structure-workbench.css";
import "../styles/precision-foundation.css";
import "../styles/precision-workbench.css";
import { StructureCanvasSurface } from "./structure-workbench/StructureCanvasSurface";
import { StructureModulePicker } from "./structure-workbench/StructureModulePicker";
import { StructureFactsStrip } from "./homopolymer-prediction/StructureFactsStrip";
import {
  StructureWorkbenchHelp,
  WORKBENCH_STRUCTURE_FACTS_HELP_ID
} from "./structure-workbench/StructureWorkbenchHelp";
import type { StructureWorkbenchModuleId } from "./structure-workbench/workbenchModules";
import { HOMOPOLYMER_EXAMPLES } from "./homopolymer-prediction/examples";
import { displaySmiles } from "./homopolymer-prediction/predictionFormat";
import { useStructureDescriptors } from "./homopolymer-prediction/useStructureDescriptors";
import {
  ModuleAssistant,
  type ModuleAssistantMessage,
  type ModuleAssistantSuggestionGroup
} from "./module-frame/ModuleAssistant";
import { ModuleDock } from "./module-frame/ModuleDock";
import { ModuleTools } from "./module-frame/ModuleTools";

export type { StructureWorkbenchModuleId } from "./structure-workbench/workbenchModules";
export { CurrentStructurePanel, MissingStructurePanel, WorkbenchPanel } from "./CurrentStructurePanel";

export type StructureCanvasOwnerHandle = {
  syncBeforeLeave(signal?: AbortSignal): Promise<StructureSyncResult>;
};

export type StructureWorkbenchHandle = StructureCanvasOwnerHandle;

type StructureWorkbenchPageProps = {
  structure: StructureWorkspaceContext;
  onOpenModule: (moduleId: StructureWorkbenchModuleId) => void;
};

type DockTab = "modules" | "assistant" | "help";

const STRUCTURE_EXAMPLES = HOMOPOLYMER_EXAMPLES.map((example) => ({
  id: example.abbr,
  label: example.abbr,
  description: example.name,
  smiles: example.smiles,
  image: example.image
}));

// Grouped by what the user is doing: with a structure, understanding, checking and taking it further;
// on an empty canvas, drawing, bringing one in and finding out where it can go. The assistant opens on
// the first of each group; the second ones come up as follow-ups once the user has asked something.
function assistantSuggestions(hasStructure: boolean): readonly ModuleAssistantSuggestionGroup[] {
  return hasStructure
    ? [
        { title: "理解结构", Icon: ScanSearch, items: ["解释当前结构中的主要官能团", "这个重复单元属于哪一类聚合物？"] },
        { title: "检查结构", Icon: ShieldCheck, items: ["这个结构的 SMILES 写法有没有问题？", "两个连接点 * 的位置合理吗？"] },
        { title: "下一步", Icon: Route, items: ["推荐适合当前结构的下一步功能", "想知道它的 Tg，应该打开哪个功能？"] }
      ]
    : [
        { title: "画出结构", Icon: PenLine, items: ["怎样在画板上标出重复单元的连接点？", "SMILES 里的 * 是什么意思？"] },
        { title: "导入结构", Icon: ImageUp, items: ["怎样从文献图片里识别结构？", "怎样载入以前保存的结构？"] },
        { title: "了解功能", Icon: Compass, items: ["结构工作台能把结构送到哪些功能？", "均聚物性质预测和 Tg 逆向设计有什么不同？"] }
      ];
}

export const StructureWorkbenchPage = forwardRef<
  StructureWorkbenchHandle,
  StructureWorkbenchPageProps
>(function StructureWorkbenchPage({ structure, onOpenModule }, forwardedRef) {
  const [openingModuleId, setOpeningModuleId] = useState<StructureWorkbenchModuleId | null>(null);
  const [hasActivated3D, setHasActivated3D] = useState(false);
  // The side panel is always there; it rests on AI 助手 and the header tools switch what it shows.
  const [dockTab, setDockTab] = useState<DockTab>("assistant");
  const [helpTarget, setHelpTarget] = useState<string | null>(null);
  const [assistantMessages, setAssistantMessages] = useState<ModuleAssistantMessage[]>([]);
  const [assistantAttachContext, setAssistantAttachContext] = useState(false);
  const assistantMessageIdRef = useRef(0);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const dockTriggerRef = useRef<HTMLElement | null>(null);
  const modulesButtonRef = useRef<HTMLButtonElement | null>(null);
  const assistantButtonRef = useRef<HTMLButtonElement | null>(null);
  const helpButtonRef = useRef<HTMLButtonElement | null>(null);
  const dockId = useId();

  const canvas = useTgStructureCanvas({
    structure,
    onStructureChanged: useCallback(() => undefined, [])
  });
  // Facts follow the committed structure; a SMILES draft that failed to parse already explains itself.
  const descriptorState = useStructureDescriptors(canvas.smilesDraftState === "error" ? "" : structure.smiles);
  const operationBusy = canvas.isBusy || Boolean(openingModuleId);
  const canvasSmiles = structure.smiles.trim() || canvas.smilesDraft.trim();

  useImperativeHandle(
    forwardedRef,
    () => ({
      syncBeforeLeave: canvas.syncBeforeLeave
    }),
    [canvas]
  );

  useEffect(() => {
    if (!helpTarget || dockTab !== "help") return;
    const frame = window.requestAnimationFrame(() => {
      document.getElementById(helpTarget)?.scrollIntoView({ block: "start" });
      setHelpTarget(null);
    });
    return () => window.cancelAnimationFrame(frame);
  }, [helpTarget, dockTab]);

  // One panel, one view at a time: another header tool switches it, and pressing 选择功能 or 使用说明
  // again goes back to AI 助手.
  function toggleDock(tab: DockTab, trigger: HTMLElement | null) {
    dockTriggerRef.current = trigger;
    setDockTab((current) => (current === tab ? "assistant" : tab));
  }

  function openStructureFactsHelp(trigger: HTMLElement | null) {
    dockTriggerRef.current = trigger;
    setDockTab("help");
    setHelpTarget(WORKBENCH_STRUCTURE_FACTS_HELP_ID);
  }

  function skipTo(event: MouseEvent<HTMLAnchorElement>, selector: string) {
    event.preventDefault();
    rootRef.current?.querySelector<HTMLElement>(selector)?.focus();
  }

  async function toggle3D() {
    const activating = !canvas.isFlipped;
    const changed = await canvas.toggle3D();
    if (changed && activating) setHasActivated3D(true);
  }

  async function openExternalModule(id: StructureWorkbenchModuleId) {
    if (openingModuleId) return;
    // This destination imports only after App commits its guarded navigation.
    if (id === "monomerRetrosynthesis") {
      onOpenModule(id);
      return;
    }
    setOpeningModuleId(id);
    try {
      if (!(await canvas.flushSmilesDraft())) return;
      await canvas.syncSmilesFromCanvas({ preserveExisting: true, quiet: true });
    } finally {
      setOpeningModuleId(null);
    }
    onOpenModule(id);
  }

  // Not connected to a model yet: the question stays on the page and gets a fixed, explicit reply.
  function sendAssistantMessage(text: string) {
    setAssistantMessages((current) => [
      ...current,
      { id: ++assistantMessageIdRef.current, role: "user", content: text },
      { id: ++assistantMessageIdRef.current, role: "assistant", content: "AI 助手暂未开放，还不能回答问题。" }
    ]);
  }

  return (
    <div
      ref={rootRef}
      className="np-module-page np-structure-workbench np-precision"
      data-module="structure-workbench"
    >
      <ModulePageHeader
        meta={<span>绘制、检查并共享结构，再带着它打开下一项功能</span>}
        actions={
          <ModuleTools
            tools={[
              {
                id: "modules",
                label: "选择功能",
                icon: <LayoutGrid aria-hidden="true" />,
                pressed: dockTab === "modules",
                controls: dockId,
                buttonRef: modulesButtonRef,
                onClick: () => toggleDock("modules", modulesButtonRef.current)
              },
              {
                id: "assistant",
                label: "AI 助手",
                icon: <Sparkles aria-hidden="true" />,
                pressed: dockTab === "assistant",
                controls: dockId,
                buttonRef: assistantButtonRef,
                onClick: () => toggleDock("assistant", assistantButtonRef.current)
              }
            ]}
            recording={<BrowsingRecordingControls module="structureWorkbench" />}
            help={{
              id: "help",
              label: "使用说明",
              icon: <BookOpen aria-hidden="true" />,
              pressed: dockTab === "help",
              controls: dockId,
              buttonRef: helpButtonRef,
              onClick: () => toggleDock("help", helpButtonRef.current)
            }}
          />
        }
      >
        结构工作台
      </ModulePageHeader>
      <div className="np-sw-page np-module-page-body np-hp-page">
        <div className="np-module-frame np-hp-frame">
          <div className="np-hp-workbench np-hp-workbench--editor np-module-frame__main">
            <main className="np-sw-workspace np-hp-structure">
              {/* Ketcher's toolbars hold ~45 Tab stops; keyboard users can jump past them. */}
              <nav className="np-hp-skip" aria-label="跳过画板工具">
                <a href="#np-sw-smiles-label" onClick={(event) => skipTo(event, ".np-sw-smiles textarea")}>跳到 SMILES 输入</a>
              </nav>
              <StructureCanvasSurface
                structure={structure}
                canvas={canvas}
                hasActivated3D={hasActivated3D}
                operationBusy={operationBusy}
                commandbarLabel={<><span className="np-hp-glyph" aria-hidden="true"><Hexagon /></span>结构</>}
                clearLast
                viewSwitch="segmented"
                examples={STRUCTURE_EXAMPLES}
                onLoadExample={() => canvas.loadStructure(STRUCTURE_EXAMPLES[0].smiles)}
                onImportFile={(file) => canvas.importImageFile(file)}
                onClear={() => canvas.clearCanvas()}
                onSync={() => canvas.syncSmilesFromCanvas()}
                onToggle3D={toggle3D}
                footer={
                  <StructureFactsStrip
                    state={descriptorState}
                    onOpenHelp={() => openStructureFactsHelp(
                      document.activeElement instanceof HTMLElement ? document.activeElement : null
                    )}
                  />
                }
                emptyState={(load) => (
                  <div className="np-hp-start">
                    <strong>在这里画出结构</strong>
                    <p>也可以在下方粘贴 SMILES、导入图片，或从示例开始：</p>
                    <ul aria-label="示例结构">
                      {HOMOPOLYMER_EXAMPLES.map((example) => (
                        <li key={example.abbr}>
                          <button type="button" onClick={() => load(example.smiles)} title={`${example.name}：${example.smiles}`}>
                            <img src={example.image} alt="" loading="lazy" />
                            <span>
                              <b>{example.abbr}</b>
                              <small>{example.name}</small>
                            </span>
                          </button>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              />
            </main>
            {/* The side column: the resident dock (AI 助手, or 选择功能 / 使用说明 from the header tools). 结构信息
                stays in the row under the canvas, as on the task pages, so the canvas keeps one height. */}
            <div className="np-hp-panel np-sw-side">
              <ModuleDock
                id={dockId}
                open
                resident="assistant"
                tabs={[
                  {
                    id: "modules",
                    label: "选择功能",
                    icon: <span className="np-hp-glyph" aria-hidden="true"><LayoutGrid /></span>,
                    content: <StructureModulePicker openingModuleId={openingModuleId} onOpen={(id) => void openExternalModule(id)} />
                  },
                  {
                    id: "assistant",
                    label: "AI 助手",
                    icon: <span className="np-hp-glyph" aria-hidden="true"><Sparkles /></span>,
                    fill: true,
                    content: (
                      <ModuleAssistant
                        chips={[
                          canvasSmiles
                            ? { label: "结构", value: displaySmiles(canvasSmiles), Icon: Hexagon }
                            : { label: "尚未添加结构", value: null, Icon: Hexagon }
                        ]}
                        welcomeTitle={canvasSmiles ? "这个结构，想先看哪一点？" : "想从哪个结构开始？"}
                        welcomeText={canvasSmiles
                          ? "我会结合画板上的结构，解释官能团、检查写法，或建议下一步用哪个功能。"
                          : "在画板上画出、导入或载入一个示例结构，我就能结合它回答。也可以先问怎么开始。"}
                        suggestions={assistantSuggestions(Boolean(canvasSmiles))}
                        placeholder="问一问当前结构…"
                        messages={assistantMessages}
                        attachContext={assistantAttachContext}
                        onAttachContextChange={setAssistantAttachContext}
                        onSend={sendAssistantMessage}
                        onClear={() => setAssistantMessages([])}
                      />
                    )
                  },
                  {
                    id: "help",
                    label: "使用说明",
                    icon: <span className="np-hp-glyph" aria-hidden="true"><BookOpen /></span>,
                    content: <StructureWorkbenchHelp />
                  }
                ]}
                activeTab={dockTab}
                onClose={() => setDockTab("assistant")}
                returnFocusRef={dockTriggerRef}
                initialFocusSelector={
                  dockTab === "assistant"
                    ? 'textarea[aria-label="发送给 AI 助手的消息"]'
                    : dockTab === "modules"
                      ? ".np-sw-picker__item"
                      : undefined
                }
              />
            </div>
          </div>
        </div>
      </div>
    </div>
  );
});
