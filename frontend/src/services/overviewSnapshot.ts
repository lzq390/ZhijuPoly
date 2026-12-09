import { privateFetch } from "../auth/session";
import type { StructureRecordSummary } from "../structure-library/types";
import type { KnowledgeSourcesResponse } from "../types";
import type { OverviewTask } from "../types/overview";
import type { UsageActivityRecord, UsageSummary } from "../types/usage";
import { API_BASE_URL } from "./api";

export type OverviewTaskPages = Record<OverviewTask["source"], unknown>;
export type OverviewSnapshot = {
  structures: { items: Pick<StructureRecordSummary, "id" | "name" | "created_at" | "updated_at">[]; next_cursor: string | null } | null;
  tasks: OverviewTaskPages;
  knowledge: KnowledgeSourcesResponse | null;
  summary: { daily: Pick<UsageSummary["daily"][number], "date" | "tasks">[]; coverage: { warnings: string[] } } | null;
  recent: { items: Pick<UsageActivityRecord, "module" | "task_id" | "status" | "submitted_at" | "updated_at">[]; warnings: string[] } | null;
};

export async function fetchOverviewSnapshot(start: string, end: string, signal?: AbortSignal): Promise<OverviewSnapshot> {
  const query = new URLSearchParams({ start, end });
  const response = await privateFetch(`${API_BASE_URL}/overview?${query}`, { signal });
  if (!response.ok) {
    // Consuming the private response releases its session-scoped abort controller.
    await response.text();
    throw new Error("总览暂时无法刷新，请重试。");
  }
  return response.json();
}
