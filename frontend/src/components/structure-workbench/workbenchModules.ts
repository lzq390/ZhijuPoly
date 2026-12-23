import { Atom, BarChart3, Database, FlaskConical, Microscope, Orbit, Route, Sparkles, type LucideIcon } from "lucide-react";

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

export type ModuleRelationship = "direct" | "shared" | "optional";

type WorkbenchModule = {
  id: StructureWorkbenchModuleId;
  name: string;
  shortName: string;
  icon: LucideIcon;
  relationship: ModuleRelationship;
};

export const WORKBENCH_MODULES: WorkbenchModule[] = [
  {
    id: "databaseQuery",
    name: "数据库查询",
    shortName: "数据库查询",
    icon: Database,
    relationship: "direct"
  },
  {
    id: "homopolymerPrediction",
    name: "均聚物性质预测",
    shortName: "性质预测",
    icon: BarChart3,
    relationship: "direct"
  },
  {
    id: "explorer",
    name: "聚合物相似性探索",
    shortName: "相似探索",
    icon: Atom,
    relationship: "direct"
  },
  {
    id: "monomerDft",
    name: "单体 DFT",
    shortName: "单体 DFT",
    icon: Orbit,
    relationship: "shared"
  },
  {
    id: "monomerPolymerization",
    name: "单体正向聚合",
    shortName: "正向聚合",
    icon: FlaskConical,
    relationship: "shared"
  },
  {
    id: "reverseDesign",
    name: "Tg 逆向设计",
    shortName: "Tg 逆向",
    icon: Sparkles,
    relationship: "direct"
  },
  {
    id: "conditionalGeneration",
    name: "条件聚合物生成",
    shortName: "条件生成",
    icon: Microscope,
    relationship: "shared"
  },
  {
    id: "polytaoGeneration",
    name: "聚合物生成",
    shortName: "聚合物生成",
    icon: Sparkles,
    relationship: "optional"
  },
  {
    id: "monomerRetrosynthesis",
    name: "单体逆合成反推",
    shortName: "单体反推",
    icon: Route,
    relationship: "shared"
  }
];
