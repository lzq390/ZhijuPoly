import type { DatasetKey } from "./components/database-analysis/types";
import type { LabDataView } from "./components/LabDataPage";
import { canvasRoutePaths } from "../shared/canvas-routes";
import { isSubscriptionEnabled } from "./accountFeatures";

export type ActiveModule =
  | "home"
  | "researchTools"
  | "usageGuide"
  | "overview"
  | "serverMonitoring"
  | "personalUsage"
  | "subscription"
  | "structureWorkbench"
  | "homopolymerPrediction"
  | "explorer"
  | "mdSimulationDemo"
  | "monomerMdSimulation"
  | "monomerDft"
  | "monomerPolymerization"
  | "monomerRetrosynthesis"
  | "reverseDesign"
  | "conditionalGeneration"
  | "polytaoGeneration"
  | "databaseQuery"
  | "databaseFilter"
  | "database"
  | "knowledge"
  | "labData"
  | "experimentWorkflowDemo"
  | "highThroughputWorkflowDemo";

export type AppRoute = {
  module: ActiveModule;
  datasetKey: DatasetKey | null;
  labDataView?: LabDataView;
};

export const canvasModules = new Set<ActiveModule>(Object.keys(canvasRoutePaths) as (keyof typeof canvasRoutePaths)[]);

export const POLYTAO_ROUTE = "/polytao-generation";
export const HOMOPOLYMER_PREDICTION_ROUTE = canvasRoutePaths.homopolymerPrediction;
export const LEGACY_POLYTAO_ROUTE = "/conditional-generation/polytao";
export const DATABASE_FILTER_ROUTE = "/database-filter";
export const LEGACY_DATABASE_FILTER_ROUTE = "/database/property-filter";

export const HIGH_THROUGHPUT_ROUTE = "/high-throughput-experiment-optimization";
const LEGACY_HIGH_THROUGHPUT_ROUTE = "/high-throughput-workflow-demo";

const datasetPathByKey: Record<DatasetKey, string> = {
  process: "/database/process",
  property: "/database/property",
  structureEffect: "/database/structure-effect",
  dft: "/database/dft",
  formulation: "/database/formulation"
};

const datasetKeyByPath = Object.fromEntries(
  Object.entries(datasetPathByKey).map(([key, path]) => [path, key as DatasetKey])
) as Record<string, DatasetKey>;

export function normalizePath(pathname: string) {
  const normalized = pathname.replace(/\/+$/, "");
  return normalized.length > 0 ? normalized : "/";
}

export function routeFromPath(pathname: string): AppRoute {
  const path = normalizePath(pathname);

  if (path === "/research-tools") return { module: "researchTools", datasetKey: null };

  if (path === "/help/usage") return { module: "usageGuide", datasetKey: null };

  if (path === "/overview") return { module: "overview", datasetKey: null };
  if (path === "/server-monitoring") return { module: "serverMonitoring", datasetKey: null };

  if (path === "/account/subscription") return { module: isSubscriptionEnabled() ? "subscription" : "home", datasetKey: null };

  if (path === "/account/usage") {
    return { module: "personalUsage", datasetKey: null };
  }

  if (path === canvasRoutePaths.structureWorkbench) {
    return { module: "structureWorkbench", datasetKey: null };
  }

  if (path === HOMOPOLYMER_PREDICTION_ROUTE) {
    return { module: "homopolymerPrediction", datasetKey: null };
  }

  if (path === canvasRoutePaths.explorer) {
    return { module: "explorer", datasetKey: null };
  }

  if (path === "/md-simulation") {
    return { module: "mdSimulationDemo", datasetKey: null };
  }

  if (path === "/monomer-md-simulation") {
    return { module: "monomerMdSimulation", datasetKey: null };
  }

  if (path === "/monomer-dft") {
    return { module: "monomerDft", datasetKey: null };
  }

  if (path === "/monomer-polymerization") {
    return { module: "monomerPolymerization", datasetKey: null };
  }

  if (path === "/monomer-retrosynthesis") {
    return { module: "monomerRetrosynthesis", datasetKey: null };
  }

  if (path === canvasRoutePaths.reverseDesign) {
    return { module: "reverseDesign", datasetKey: null };
  }

  if (path === canvasRoutePaths.conditionalGeneration) {
    return { module: "conditionalGeneration", datasetKey: null };
  }

  if (path === POLYTAO_ROUTE || path === LEGACY_POLYTAO_ROUTE) {
    return { module: "polytaoGeneration", datasetKey: null };
  }

  if (path === canvasRoutePaths.databaseQuery) {
    return { module: "databaseQuery", datasetKey: null };
  }

  if (path === DATABASE_FILTER_ROUTE || path === LEGACY_DATABASE_FILTER_ROUTE) {
    return { module: "databaseFilter", datasetKey: null };
  }

  if (path === "/knowledge") {
    return { module: "knowledge", datasetKey: null };
  }

  if (path === "/experiment-workflow-demo") {
    return { module: "experimentWorkflowDemo", datasetKey: null };
  }

  if (path === HIGH_THROUGHPUT_ROUTE || path === LEGACY_HIGH_THROUGHPUT_ROUTE) {
    return { module: "highThroughputWorkflowDemo", datasetKey: null };
  }

  if (path === "/lab-data" || path === "/lab-data/collect") {
    return { module: "labData", datasetKey: null, labDataView: "collect" };
  }

  if (path === "/lab-data/dashboard") {
    return { module: "labData", datasetKey: null, labDataView: "dashboard" };
  }

  if (path === "/database") {
    return { module: "database", datasetKey: null };
  }

  const datasetKey = datasetKeyByPath[path];
  if (datasetKey) {
    return { module: "database", datasetKey };
  }

  return { module: "home", datasetKey: null };
}

export function pathFromRoute(route: AppRoute) {
  if (route.module === "researchTools") return "/research-tools";
  if (route.module === "usageGuide") return "/help/usage";
  if (route.module === "overview") return "/overview";
  if (route.module === "serverMonitoring") return "/server-monitoring";
  if (route.module === "subscription") return isSubscriptionEnabled() ? "/account/subscription" : "/";
  if (route.module === "personalUsage") return "/account/usage";
  if (route.module === "structureWorkbench") {
    return canvasRoutePaths.structureWorkbench;
  }

  if (route.module === "homopolymerPrediction") {
    return HOMOPOLYMER_PREDICTION_ROUTE;
  }

  if (route.module === "explorer") {
    return canvasRoutePaths.explorer;
  }

  if (route.module === "mdSimulationDemo") {
    return "/md-simulation";
  }

  if (route.module === "monomerMdSimulation") {
    return "/monomer-md-simulation";
  }

  if (route.module === "monomerDft") {
    return "/monomer-dft";
  }

  if (route.module === "monomerPolymerization") {
    return "/monomer-polymerization";
  }

  if (route.module === "monomerRetrosynthesis") {
    return "/monomer-retrosynthesis";
  }

  if (route.module === "reverseDesign") {
    return canvasRoutePaths.reverseDesign;
  }

  if (route.module === "conditionalGeneration") {
    return canvasRoutePaths.conditionalGeneration;
  }

  if (route.module === "polytaoGeneration") {
    return POLYTAO_ROUTE;
  }

  if (route.module === "databaseQuery") {
    return canvasRoutePaths.databaseQuery;
  }

  if (route.module === "databaseFilter") {
    return DATABASE_FILTER_ROUTE;
  }

  if (route.module === "knowledge") {
    return "/knowledge";
  }

  if (route.module === "experimentWorkflowDemo") {
    return "/experiment-workflow-demo";
  }

  if (route.module === "highThroughputWorkflowDemo") {
    return HIGH_THROUGHPUT_ROUTE;
  }

  if (route.module === "labData") {
    return route.labDataView === "dashboard" ? "/lab-data/dashboard" : "/lab-data/collect";
  }

  if (route.module === "database") {
    return route.datasetKey ? datasetPathByKey[route.datasetKey] : "/database";
  }

  return "/";
}

export function replaceLegacyHighThroughputUrl() {
  const { pathname, search, hash } = window.location;
  if (normalizePath(pathname) === LEGACY_HIGH_THROUGHPUT_ROUTE) {
    window.history.replaceState(window.history.state, "", HIGH_THROUGHPUT_ROUTE + search + hash);
  }
}

export function routeFromLocation(): AppRoute {
  const route = routeFromPath(window.location.pathname);
  if (route.module === "monomerMdSimulation" && window.location.search) {
    const url = new URL(window.location.href);
    const jobs = url.searchParams.getAll("job");
    // A legacy tool button passed its React click event as the job ID.
    if (jobs.length === 1 && jobs[0] === "[object Object]") {
      url.searchParams.delete("job");
      window.history.replaceState(window.history.state, "", url);
    }
  }
  return route;
}

export function getInitialRoute() {
  if (typeof window === "undefined") {
    return { module: "home", datasetKey: null } satisfies AppRoute;
  }

  replaceLegacyHighThroughputUrl();
  const route = routeFromLocation();
  if (!isSubscriptionEnabled() && normalizePath(window.location.pathname) === "/account/subscription") {
    window.history.replaceState(route, "", "/");
  } else if (normalizePath(window.location.pathname) === LEGACY_POLYTAO_ROUTE) {
    window.history.replaceState(route, "", POLYTAO_ROUTE);
  } else if (normalizePath(window.location.pathname) === LEGACY_DATABASE_FILTER_ROUTE) {
    window.history.replaceState(route, "", DATABASE_FILTER_ROUTE);
  }
  return route;
}
