import type { CSSProperties } from "react";
import { ArrowRight, Info, LoaderCircle } from "lucide-react";
import {
  WORKBENCH_MODULE_GROUPS,
  WORKBENCH_MODULES,
  type StructureWorkbenchModuleId
} from "./workbenchModules";

type StructureModulePickerProps = {
  openingModuleId: StructureWorkbenchModuleId | null;
  onOpen: (id: StructureWorkbenchModuleId) => void;
};

/** Row and group counts, for the CSS that shares a tall column's height among the rows. */
const PICKER_COUNTS = {
  "--np-sw-picker-rows": WORKBENCH_MODULES.length,
  "--np-sw-picker-groups": WORKBENCH_MODULE_GROUPS.length
} as CSSProperties;

/**
 * 选择功能 (the workbench's resident side panel): the modules that take the workbench structure, grouped by how they
 * use it. Opening one syncs the canvas first, then navigates; the closing note says so, as 使用说明 does.
 */
export function StructureModulePicker({ openingModuleId, onOpen }: StructureModulePickerProps) {
  return (
    <div className="np-sw-picker" style={PICKER_COUNTS}>
      {WORKBENCH_MODULE_GROUPS.map((group) => {
        const modules = WORKBENCH_MODULES.filter((module) => module.relationship === group.relationship);
        const headingId = `np-sw-picker-${group.relationship}`;
        return (
          <section key={group.relationship} className="np-sw-picker__group" aria-labelledby={headingId}>
            <h3 id={headingId}>
              {group.label}
              <span>{modules.length}</span>
            </h3>
            <ul>
              {modules.map((module) => {
                const Icon = module.icon;
                const opening = openingModuleId === module.id;
                return (
                  <li key={module.id}>
                    <button
                      type="button"
                      className="np-sw-picker__item"
                      aria-label={`打开${module.name}`}
                      aria-busy={opening || undefined}
                      disabled={Boolean(openingModuleId)}
                      onClick={() => onOpen(module.id)}
                    >
                      <span className="np-pop__icon" aria-hidden="true">
                        {opening ? <LoaderCircle className="np-sw-spin" /> : <Icon />}
                      </span>
                      <span className="np-sw-picker__text">
                        <b>{module.name}</b>
                        <small>{module.description}</small>
                      </span>
                      <ArrowRight className="np-sw-picker__arrow" aria-hidden="true" />
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        );
      })}
      <p className="np-sw-picker__note">
        <Info aria-hidden="true" />
        打开前先同步画板，功能里用的就是这个结构。
      </p>
    </div>
  );
}
