import {
  Atom,
  BarChart3,
  FlaskConical,
  Microscope,
  Orbit,
  Route,
  Search,
  Sparkles,
  Thermometer,
  type LucideIcon
} from "lucide-react";

export type StructureWorkbenchModuleId =
  | "databaseQuery"
  | "homopolymerPrediction"
  | "explorer"
  | "monomerDft"
  | "monomerPolymerization"
  | "monomerRetrosynthesis"
  | "reverseDesign"
  | "conditionalGeneration"
  | "polytaoGeneration";

/** How the destination uses the workbench structure. */
export type WorkbenchModuleRelationship = "direct" | "shared" | "optional";

export type WorkbenchModule = {
  id: StructureWorkbenchModuleId;
  name: string;
  /** What the module does with this structure, in one line. */
  description: string;
  icon: LucideIcon;
  relationship: WorkbenchModuleRelationship;
};

export const WORKBENCH_MODULE_GROUPS: readonly { relationship: WorkbenchModuleRelationship; label: string }[] = [
  { relationship: "direct", label: "直接使用画板" },
  { relationship: "shared", label: "以当前结构为输入" },
  { relationship: "optional", label: "结构输入可选" }
];

export const WORKBENCH_MODULES: readonly WorkbenchModule[] = [
  { id: "databaseQuery", name: "数据库查询", description: "用这个结构检索数据库记录", icon: Search, relationship: "direct" },
  { id: "homopolymerPrediction", name: "均聚物性质预测", description: "预测九项热学、力学与气体渗透性质", icon: BarChart3, relationship: "direct" },
  { id: "explorer", name: "聚合物相似性探索", description: "检索结构相似或性能相似的聚合物", icon: Atom, relationship: "direct" },
  { id: "reverseDesign", name: "Tg 逆向设计", description: "以它为参考结构，按目标 Tg 检索候选", icon: Thermometer, relationship: "direct" },
  { id: "monomerDft", name: "单体 DFT", description: "计算单点性质、振动频率并优化构型", icon: Orbit, relationship: "shared" },
  { id: "monomerPolymerization", name: "单体正向聚合", description: "由单体生成聚合物候选", icon: FlaskConical, relationship: "shared" },
  { id: "conditionalGeneration", name: "条件聚合物生成", description: "基于目标条件生成候选聚合物", icon: Microscope, relationship: "shared" },
  { id: "monomerRetrosynthesis", name: "单体逆合成反推", description: "从目标单体生成单步前体候选", icon: Route, relationship: "shared" },
  { id: "polytaoGeneration", name: "聚合物生成", description: "按 RDKit 描述符生成候选重复单元", icon: Sparkles, relationship: "optional" }
];
