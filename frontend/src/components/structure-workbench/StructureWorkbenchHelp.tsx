import { Box, Hexagon, Info, Keyboard, LayoutGrid, Library, ScanText } from "lucide-react";
import { HelpSection, STRUCTURE_INPUT_WAYS } from "../homopolymer-prediction/HomopolymerPredictionHelp";
import { STRUCTURE_FACTS } from "../homopolymer-prediction/structureFacts";
import { WORKBENCH_MODULE_GROUPS, WORKBENCH_MODULES } from "./workbenchModules";

export const WORKBENCH_STRUCTURE_FACTS_HELP_ID = "np-sw-help-structure-facts";

const SECTION_IDS = {
  input: "np-sw-help-input",
  view: "np-sw-help-view",
  library: "np-sw-help-library",
  modules: "np-sw-help-modules",
  keys: "np-sw-help-keys"
} as const;

/** In-page help for the structure workbench, in the module dock (same layout as the precision pages). */
export function StructureWorkbenchHelp() {
  const index = [
    { id: SECTION_IDS.input, label: "输入结构" },
    { id: WORKBENCH_STRUCTURE_FACTS_HELP_ID, label: "结构信息" },
    { id: SECTION_IDS.view, label: "2D 与 3D" },
    { id: SECTION_IDS.library, label: "保存与载入" },
    { id: SECTION_IDS.modules, label: "选择功能" },
    { id: SECTION_IDS.keys, label: "快捷键" }
  ];

  return (
    <div className="np-hp-help">
      <p className="np-hp-help__lead">在这里画出或导入一个结构，检查 SMILES 和结构信息，再带着这个结构打开下一项功能。画板上的结构在各功能之间共享。</p>

      <ol className="np-hp-help__steps" aria-label="快速上手">
        <li>
          <span className="np-hp-help__step" aria-hidden="true">1</span>
          <b>画出结构</b>
          <small>画板、SMILES 或图片</small>
        </li>
        <li>
          <span className="np-hp-help__step" aria-hidden="true">2</span>
          <b>检查结构</b>
          <small>SMILES 与结构信息</small>
        </li>
        <li>
          <span className="np-hp-help__step" aria-hidden="true">3</span>
          <b>选择功能</b>
          <small>带着结构继续</small>
        </li>
      </ol>

      <nav className="np-hp-help__index" aria-label="说明目录">
        {index.map((item) => (
          <button
            key={item.id}
            type="button"
            onClick={() => document.getElementById(item.id)?.scrollIntoView({ block: "start", behavior: "smooth" })}
          >
            {item.label}
          </button>
        ))}
      </nav>

      <HelpSection id={SECTION_IDS.input} icon={Hexagon} title="输入结构">
        <ul className="np-hp-help__ways">
          {STRUCTURE_INPUT_WAYS.map(({ Icon, title, text }) => (
            <li key={title}>
              <Icon aria-hidden="true" />
              <b>{title}</b>
              <span>{text}</span>
            </li>
          ))}
        </ul>
        <p className="np-hp-help__tip">
          普通 SMILES 和带 <code>*</code> 连接点的重复单元都可以。画板和 SMILES 框会自动同步，SMILES 无法解析时，框下会用红字说明原因。
        </p>
      </HelpSection>

      <HelpSection id={WORKBENCH_STRUCTURE_FACTS_HELP_ID} icon={ScanText} title="结构信息" className="np-hp-help__facts">
        <p>“结构信息”在画板下方。这些数值由 RDKit 根据当前结构直接计算，用来检查结构。连接点 <code>*</code> 不计入原子数和分子式。</p>
        <dl className="np-hp-help__terms">
          {STRUCTURE_FACTS.map((fact) => (
            <div key={fact.key}>
              <dt>{fact.label}{fact.unit ? <span>{fact.unit}</span> : null}</dt>
              <dd>{fact.explanation}</dd>
            </div>
          ))}
        </dl>
        <p className="np-hp-help__aside">这些只是常见趋势，同一结构的实际性能还取决于聚合度、结晶度、加工条件等。</p>
      </HelpSection>

      <HelpSection id={SECTION_IDS.view} icon={Box} title="2D 与 3D">
        <ul className="np-hp-help__list">
          <li>工具条上的 2D | 3D 切换画板视图。3D 构象由当前结构生成，只用于查看。</li>
          <li>切回 2D 后继续编辑，画板和 SMILES 不会丢失。画板为空或 SMILES 还在同步时不能切换到 3D。</li>
        </ul>
      </HelpSection>

      <HelpSection id={SECTION_IDS.library} icon={Library} title="保存与载入">
        <ul className="np-hp-help__list">
          <li>“保存结构”把画板上的结构存到“我的结构”；“我的结构”载入以前保存的结构。</li>
          <li>“示例”提供 PE、PS、PMMA 和 PMDA-ODA 聚酰亚胺四个起点。</li>
        </ul>
      </HelpSection>

      <HelpSection id={SECTION_IDS.modules} icon={LayoutGrid} title="选择功能">
        <p>按页面右上角的“选择功能”，画板右侧的栏里会列出可以使用这个结构的功能。打开前会先同步画板，所选功能里看到的就是这里的结构。这一栏平时显示 AI 助手；关闭选择功能或使用说明，或再按一次它们的按钮，就回到 AI 助手。</p>
        <dl className="np-hp-help__terms">
          {WORKBENCH_MODULE_GROUPS.map((group) => (
            <div key={group.relationship}>
              <dt>{group.label}</dt>
              <dd>
                {WORKBENCH_MODULES.filter((module) => module.relationship === group.relationship)
                  .map((module) => module.name)
                  .join("、")}
              </dd>
            </div>
          ))}
        </dl>
      </HelpSection>

      <HelpSection id={SECTION_IDS.keys} icon={Keyboard} title="快捷键">
        <dl className="np-hp-help__keys">
          <div>
            <dt>在菜单里移动、选择</dt>
            <dd><kbd>↑</kbd> <kbd>↓</kbd> <kbd>Enter</kbd></dd>
          </div>
          <div>
            <dt>关闭菜单，或从选择功能、使用说明回到 AI 助手</dt>
            <dd><kbd>Esc</kbd></dd>
          </div>
          <div>
            <dt>跳过画板工具</dt>
            <dd>页面开头按 <kbd>Tab</kbd></dd>
          </div>
        </dl>
      </HelpSection>

      <p className="np-hp-help__note">
        <Info aria-hidden="true" />
        <span>结构信息由 RDKit 计算，只用于检查结构；各功能的结果以对应页面为准。</span>
      </p>
    </div>
  );
}
