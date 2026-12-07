import { BookText, Hexagon, Info, Keyboard, ListOrdered, ScanText, SlidersHorizontal, Sparkles } from "lucide-react";
import { HelpSection, STRUCTURE_INPUT_WAYS } from "../homopolymer-prediction/HomopolymerPredictionHelp";
import { STRUCTURE_FACTS } from "../homopolymer-prediction/structureFacts";

export const TG_STRUCTURE_FACTS_HELP_ID = "np-tg-help-structure-facts";

const SECTION_IDS = {
  input: "np-tg-help-input",
  conditions: "np-tg-help-conditions",
  reading: "np-tg-help-reading",
  details: "np-tg-help-details",
  assistant: "np-tg-help-assistant",
  keys: "np-tg-help-keys"
} as const;

const CONDITIONS = [
  {
    label: "目标 Tg",
    unit: "°C",
    text: "希望候选接近的玻璃化转变温度。"
  },
  {
    label: "相似度阈值",
    unit: "0–1",
    text: "只保留与参考结构相似度不低于这个值的候选。调高后候选更像参考结构，数量也可能更少。"
  },
  {
    label: "候选数量",
    unit: "1–200",
    text: "最多返回多少个候选；实际数量取决于数据库里满足条件的结构。"
  }
] as const;

/** In-page help for Tg reverse design, in the same layout as the homopolymer page's help. */
export function TgReverseDesignHelp() {
  const index = [
    { id: SECTION_IDS.input, label: "参考结构" },
    { id: TG_STRUCTURE_FACTS_HELP_ID, label: "结构信息" },
    { id: SECTION_IDS.conditions, label: "搜索条件" },
    { id: SECTION_IDS.reading, label: "读懂候选" },
    { id: SECTION_IDS.details, label: "详情与知识检索" },
    { id: SECTION_IDS.assistant, label: "AI 助手" },
    { id: SECTION_IDS.keys, label: "快捷键" }
  ];

  return (
    <div className="np-hp-help">
      <p className="np-hp-help__lead">以画板上的结构为参考，在 PI 数据库中找 Tg 接近目标、结构又足够相似的已有聚合物。</p>

      <ol className="np-hp-help__steps" aria-label="快速上手">
        <li>
          <span className="np-hp-help__step" aria-hidden="true">1</span>
          <b>画出参考结构</b>
          <small>画板、SMILES 或图片</small>
        </li>
        <li>
          <span className="np-hp-help__step" aria-hidden="true">2</span>
          <b>设定搜索条件</b>
          <small>目标 Tg、阈值、数量</small>
        </li>
        <li>
          <span className="np-hp-help__step" aria-hidden="true">3</span>
          <b>运行搜索</b>
          <small>Ctrl / ⌘ + Enter</small>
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

      <HelpSection id={SECTION_IDS.input} icon={Hexagon} title="参考结构">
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
          参考结构只用来计算候选与它的相似度。画板上的结构一变，已有的候选结果就会清除，需要重新搜索。
        </p>
      </HelpSection>

      <HelpSection id={TG_STRUCTURE_FACTS_HELP_ID} icon={ScanText} title="结构信息" className="np-hp-help__facts">
        <p>画板下方的一行数值由 RDKit 根据当前结构直接计算，用来检查参考结构，不参与搜索和排序。连接点 <code>*</code> 不计入原子数和分子式。</p>
        <dl className="np-hp-help__terms">
          {STRUCTURE_FACTS.map((fact) => (
            <div key={fact.key}>
              <dt>{fact.label}{fact.unit ? <span>{fact.unit}</span> : null}</dt>
              <dd>{fact.explanation}</dd>
            </div>
          ))}
        </dl>
      </HelpSection>

      <HelpSection id={SECTION_IDS.conditions} icon={SlidersHorizontal} title="搜索条件">
        <dl className="np-hp-help__terms">
          {CONDITIONS.map((condition) => (
            <div key={condition.label}>
              <dt>{condition.label}<span>{condition.unit}</span></dt>
              <dd>{condition.text}</dd>
            </div>
          ))}
        </dl>
        <p className="np-hp-help__tip">修改条件不会清除已有结果：标题旁出现“已修改”，结果仍对应上次提交的条件，重新搜索即可更新。</p>
      </HelpSection>

      <HelpSection id={SECTION_IDS.reading} icon={ListOrdered} title="读懂候选">
        <ul className="np-hp-help__legend">
          <li>
            <span className="np-hp-help__sample" aria-hidden="true">
              <span className="np-tg-sample-tg">444.8</span>
            </span>
            <span>
              <b>Tg</b>
              数据库中记录的玻璃化转变温度，不是模型预测值。用橙色显示，与均聚物页面热学性质的颜色一致。
            </span>
          </li>
          <li>
            <span className="np-hp-help__sample" aria-hidden="true">
              <span className="np-tg-delta is-up">+12.3</span>
              <span className="np-tg-delta is-down">−9.0</span>
            </span>
            <span>
              <b>与目标差</b>
              候选 Tg 减去目标 Tg。高于目标为绿色 ▲，低于目标为红色 ▼。颜色只表示高低，不代表好坏，越接近 0 越贴近目标。
            </span>
          </li>
          <li>
            <span className="np-hp-help__sample" aria-hidden="true">
              <span className="np-tg-meter is-sample"><i style={{ width: "72%" }} /></span>
            </span>
            <span>
              <b>相似度</b>
              与参考结构的相似程度，0 到 1，越大越相似。细条按 0–1 画出。
            </span>
          </li>
          <li>
            <span className="np-hp-help__sample is-text" aria-hidden="true">1 · 2 · 3</span>
            <span>
              <b>排序</b>
              按与目标 Tg 的差距从小到大排列，差距相同时相似度高的在前。每页 5 条。
            </span>
          </li>
        </ul>
      </HelpSection>

      <HelpSection id={SECTION_IDS.details} icon={BookText} title="详情与知识检索">
        <ul className="np-hp-help__list">
          <li>每条候选的聚合物 SMILES 直接显示在结构图下方。“单体信息”收起时显示两种单体的名称，展开后查看各自的结构、SMILES 和 IUPAC 名称。每个值右侧的按钮可以直接复制。</li>
          <li>候选标题行右端的“知识检索”可以按单体 A、单体 B 或 A + B 检索，菜单里每项下方是将要使用的检索词。</li>
        </ul>
      </HelpSection>

      <HelpSection id={SECTION_IDS.assistant} icon={Sparkles} title="AI 助手">
        <ul className="np-hp-help__list">
          <li>勾选“附带当前页面”后，助手可以读取当前结构、搜索条件、搜索进度和当前页候选；第一次附带前会先征求同意。</li>
          <li>助手提出的修改，如设置条件、运行搜索或替换结构，需要你确认后才执行；页面变化后，旧的建议会失效。</li>
          <li>可以附一张图片一起提问，PNG、JPEG 或 WebP 均可。</li>
        </ul>
      </HelpSection>

      <HelpSection id={SECTION_IDS.keys} icon={Keyboard} title="快捷键">
        <dl className="np-hp-help__keys">
          <div>
            <dt>运行搜索</dt>
            <dd><kbd>Ctrl</kbd> + <kbd>Enter</kbd><small>Mac 上为 <kbd>⌘</kbd> + <kbd>Enter</kbd></small></dd>
          </div>
          <div>
            <dt>在菜单里移动、选择</dt>
            <dd><kbd>↑</kbd> <kbd>↓</kbd> <kbd>Enter</kbd></dd>
          </div>
          <div>
            <dt>关闭菜单或辅助栏</dt>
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
        <span>候选是 PI 数据库中的已有记录。结构与性质之间的解释只是假设，需要结合实验验证。</span>
      </p>
    </div>
  );
}
