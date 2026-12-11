import { Gauge, GitCompareArrows, Hexagon } from "lucide-react";
import {
  ModuleAssistant,
  type ModuleAssistantChip,
  type ModuleAssistantMessage
} from "../module-frame/ModuleAssistant";

export type PredictionAssistantMessage = ModuleAssistantMessage;

export type PredictionAssistantContext = {
  /** Display SMILES of the structure on the canvas, or null when empty. */
  structure: string | null;
  /** Number of runs in this session. */
  runCount: number;
  /** Property count of the displayed result, or null before a result. */
  resultCount: number | null;
  /** Short label of the run used for comparison, if any. */
  comparisonLabel: string | null;
};

type HomopolymerPredictionAssistantProps = {
  context: PredictionAssistantContext;
  messages: readonly PredictionAssistantMessage[];
  attachContext: boolean;
  onAttachContextChange: (attach: boolean) => void;
  onSend: (text: string) => void;
  onClear: () => void;
};

function suggestionsFor(context: PredictionAssistantContext) {
  if (!context.structure) {
    return ["怎样画重复单元的连接点？", "这个页面能预测哪些性质？", "SMILES 里的 * 是什么意思？"];
  }
  if (context.resultCount === null) {
    return ["这个结构适合预测哪些性质？", "预测前需要检查结构的哪些地方？", "运行一次大概需要多久？"];
  }
  return context.runCount > 1
    ? ["和上次相比变化最大的是哪几项？", "解释这次的预测结果", "Tg 偏低时结构上可以怎么调整？"]
    : ["解释这次的预测结果", "这些数值在已知聚合物里算高还是低？", "Tg 偏低时结构上可以怎么调整？"];
}

/** AI assistant for homopolymer prediction: the shared module assistant with this page's context. */
export function HomopolymerPredictionAssistant({ context, ...rest }: HomopolymerPredictionAssistantProps) {
  const chips = [
    context.structure
      ? { label: "结构", value: context.structure, Icon: Hexagon }
      : { label: "尚未添加结构", value: null, Icon: Hexagon },
    context.resultCount !== null ? { label: `${context.resultCount} 项预测结果`, value: null, Icon: Gauge } : null,
    context.comparisonLabel ? { label: "对比", value: context.comparisonLabel, Icon: GitCompareArrows } : null
  ].filter(Boolean) as ModuleAssistantChip[];

  return (
    <ModuleAssistant
      chips={chips}
      welcomeTitle="我可以帮你解读预测结果"
      welcomeText="结合当前结构和预测值，解释数值、比较两次运行，或给出结构调整的方向。"
      suggestions={suggestionsFor(context)}
      placeholder="问一问这次的预测结果…"
      {...rest}
    />
  );
}
