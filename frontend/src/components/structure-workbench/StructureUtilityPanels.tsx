import { Grid2X2, LoaderCircle, X } from "lucide-react";
import type { RefObject } from "react";
import { useMotionPresence } from "../../hooks/useMotionPresence";
import type { WorkbenchAssistantAdapter } from "../../services/workbenchAssistant";
import type { StructureUtilityPanel } from "./StructureCanvasSurface";
import { WORKBENCH_MODULES, type ModuleRelationship, type StructureWorkbenchModuleId } from "./workbenchModules";
import type { WorkbenchSuggestionState } from "./workbenchSuggestions";
import { WorkbenchAssistantPanel } from "./WorkbenchAssistantPanel";
export type { StructureWorkbenchModuleId } from "./workbenchModules";

const RELATIONSHIP_LABEL: Record<ModuleRelationship, string> = {
  direct: "直接使用画板",
  shared: "消费共享结构",
  optional: "结构输入可选"
};

type StructureUtilityPanelsProps = {
  openPanel: StructureUtilityPanel;
  modulePanelRef: RefObject<HTMLElement | null>;
  assistantPanelRef: RefObject<HTMLElement | null>;
  openingModuleId: StructureWorkbenchModuleId | null;
  active: boolean;
  assistantAdapter: WorkbenchAssistantAdapter;
  canvasState: WorkbenchSuggestionState;
  onClose: (restoreFocus?: boolean) => void;
  onOpenExternal: (id: StructureWorkbenchModuleId, shortName: string) => void;
};

export function StructureUtilityPanels({
  openPanel,
  modulePanelRef,
  assistantPanelRef,
  openingModuleId,
  active,
  assistantAdapter,
  canvasState,
  onClose,
  onOpenExternal
}: StructureUtilityPanelsProps) {
  const modules = useMotionPresence(openPanel === "modules", { elementRef: modulePanelRef });
  const assistant = useMotionPresence(openPanel === "assistant", { elementRef: assistantPanelRef });

  return (
    <div className={`np-sw-utility-layer${modules.present || assistant.present ? " is-open" : ""}`} aria-hidden={!openPanel}>
      <button
        type="button"
        className="np-sw-utility-backdrop"
        aria-label="关闭工作台浮层"
        tabIndex={openPanel ? 0 : -1}
        onClick={() => onClose(false)}
      />

      <section
        ref={modulePanelRef}
        {...modules.motionProps}
        id="structure-module-panel"
        className={`np-sw-popover np-sw-popover--modules${openPanel === "modules" ? " is-open" : ""}`}
        role="dialog"
        aria-modal="false"
        aria-labelledby="structure-module-panel-title"
        aria-hidden={openPanel !== "modules"}
        inert={openPanel !== "modules"}
      >
        <header className="np-sw-popover__header">
          <div>
            <span className="np-sw-popover__mark"><Grid2X2 aria-hidden="true" /></span>
            <span>
              <h2 id="structure-module-panel-title">选择功能</h2>
              <small>同步当前结构后进入下一项科研任务</small>
            </span>
          </div>
          <button type="button" className="np-sw-icon-button" aria-label="收起功能参数" onClick={() => onClose()}>
            <X aria-hidden="true" />
          </button>
        </header>

        <div className="np-sw-module-view">
          <div className="np-sw-module-count"><span>{WORKBENCH_MODULES.length} 项功能</span></div>
          <div className="np-sw-module-grid" aria-label="使用共享结构的功能模块">
            {WORKBENCH_MODULES.map((module) => {
              const Icon = module.icon;
              const isOpening = openingModuleId === module.id;
              return (
                <button
                  key={module.id}
                  type="button"
                  className={`np-sw-module-tile is-${module.relationship}`}
                  aria-label={`打开${module.name}`}
                  title={module.id === "monomerRetrosynthesis" ? "使用当前结构反推" : module.name}
                  disabled={Boolean(openingModuleId)}
                  onClick={() => onOpenExternal(module.id, module.shortName)}
                >
                  <span className="np-sw-module-tile__icon">
                    {isOpening ? <LoaderCircle className="np-sw-spin" /> : <Icon />}
                  </span>
                  <strong>{module.shortName}</strong>
                </button>
              );
            })}
          </div>
          <div className="np-sw-module-legend" aria-label="模块与画板关系图例">
            {(Object.entries(RELATIONSHIP_LABEL) as [ModuleRelationship, string][]).map(
              ([relationship, label]) => (
                <span key={relationship} className={`is-${relationship}`}>{label}</span>
              )
            )}
          </div>
        </div>

      </section>

      <section
        ref={assistantPanelRef}
        {...assistant.motionProps}
        id="structure-assistant-panel"
        className={`np-sw-popover np-sw-popover--assistant np-tg-assistant-panel${openPanel === "assistant" ? " is-open" : ""}`}
        role="dialog"
        aria-modal="false"
        aria-labelledby="structure-assistant-title"
        aria-hidden={openPanel !== "assistant"}
        inert={openPanel !== "assistant"}
      >
        <WorkbenchAssistantPanel canvasState={canvasState} active={active} open={openPanel === "assistant"} adapter={assistantAdapter} onClose={onClose} />
      </section>
    </div>
  );
}
