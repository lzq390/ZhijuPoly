// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type {
  ReverseDesignTgCandidate,
  ReverseDesignTgRequest,
  ReverseDesignTgResponse
} from "../types";
import { ReverseDesignResults } from "./ReverseDesignResults";

function candidate(index: number): ReverseDesignTgCandidate {
  return {
    rank: index,
    pi_id: index,
    polymer_smiles: `*CC${index}*`,
    canonical_polym: null,
    monomer_a_smiles: `A${index}`,
    monomer_b_smiles: `B${index}`,
    monomer_a_iupac: `IUPAC A ${index}`,
    monomer_b_iupac: `IUPAC B ${index}`,
    monomer_a_structure_svg: null,
    monomer_b_structure_svg: null,
    tg_value: 440 + index,
    tg_unit: "°C",
    tg_difference: index - 5,
    similarity_score: 0.7 + index / 100,
    structure_svg: null,
    knowledge_available: true
  };
}

const request: ReverseDesignTgRequest = {
  target_tg: 450,
  smiles: "*CC*",
  similarity_threshold: 0.7,
  candidate_size: 200
};

const data: ReverseDesignTgResponse = {
  target_tg: 450,
  query_time_ms: 12,
  candidate_pool_size: 2000,
  sampled_candidate_count: 10,
  total: 6,
  data_source: "pi_reverse_design",
  results: Array.from({ length: 6 }, (_, index) => candidate(index + 1))
};

afterEach(() => {
  cleanup();
});

describe("ReverseDesignResults panel content", () => {
  it("shows exactly five candidates per page and supports paging", () => {
    render(
      <ReverseDesignResults
        data={data}
        error={null}
        submittedRequest={request}
        onOpenKnowledge={vi.fn()}
      />
    );

    expect(screen.getAllByText(/^PI \d+$/)).toHaveLength(5);
    expect(screen.getByText("PI 1")).toBeTruthy();
    expect(screen.queryByText("PI 6")).toBeNull();

    fireEvent.click(screen.getAllByRole("button", { name: "下一页" })[0]);
    expect(screen.getAllByText(/^PI \d+$/)).toHaveLength(1);
    expect(screen.getByText("PI 6")).toBeTruthy();
  });

  it("shows the polymer SMILES outright, folds only the monomers, and sends the selected knowledge terms", () => {
    const onOpenKnowledge = vi.fn();
    render(
      <ReverseDesignResults
        data={{ ...data, total: 1, results: [candidate(1)] }}
        error={null}
        submittedRequest={request}
        onOpenKnowledge={onOpenKnowledge}
      />
    );

    // The polymer SMILES is part of the entry, outside the fold.
    const details = document.querySelector(".np-tg-candidate__details") as HTMLDetailsElement;
    const polymerSmiles = document.querySelector(".np-tg-candidate__smiles") as HTMLElement;
    expect(details.contains(polymerSmiles)).toBe(false);
    expect(within(polymerSmiles).getByText(candidate(1).canonical_polym || candidate(1).polymer_smiles)).toBeTruthy();
    expect(within(polymerSmiles).getByRole("button", { name: "复制聚合物 SMILES" })).toBeTruthy();

    // One way in to the monomers: the fold. There is no separate IUPAC toggle doing the same thing.
    expect(screen.queryByRole("button", { name: "IUPAC" })).toBeNull();
    fireEvent.click(within(details).getByText("单体信息"));
    const monomerA = within(details).getByRole("region", { name: "单体 A" });
    expect(within(monomerA).getByText("IUPAC A 1")).toBeTruthy();
    expect(within(monomerA).getByRole("button", { name: "复制单体 A SMILES" })).toBeTruthy();
    expect(within(monomerA).getByRole("button", { name: "复制单体 A IUPAC 名称" })).toBeTruthy();
    expect(within(details).queryByRole("button", { name: "复制聚合物 SMILES" })).toBeNull();

    // Knowledge search sits in the candidate's header row.
    const head = document.querySelector(".np-tg-candidate__head") as HTMLElement;
    fireEvent.click(within(head).getByRole("button", { name: /知识检索/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "A + B" }));
    expect(onOpenKnowledge).toHaveBeenCalledWith({
      query: "IUPAC A 1；IUPAC B 1",
      groups: [{ terms: ["IUPAC A 1"] }, { terms: ["IUPAC B 1"] }]
    });
  });

  it("copies a monomer SMILES and confirms it", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    render(
      <ReverseDesignResults
        data={{ ...data, total: 1, results: [candidate(1)] }}
        error={null}
        submittedRequest={request}
        onOpenKnowledge={vi.fn()}
      />
    );

    const monomerB = screen.getByRole("region", { name: "单体 B" });
    fireEvent.click(within(monomerB).getByRole("button", { name: "复制单体 B SMILES" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(candidate(1).monomer_b_smiles.trim()));
    expect(await within(monomerB).findByText("已复制单体 B SMILES")).toBeTruthy();
  });

  it("signs the difference against the submitted target, with a typographic minus", () => {
    // The service reports |Tg − target|; direction comes from the submitted target.
    render(
      <ReverseDesignResults
        data={{ ...data, total: 2, results: [candidate(1), { ...candidate(2), tg_value: 462.25, tg_difference: 12.25 }] }}
        error={null}
        submittedRequest={request}
        onOpenKnowledge={vi.fn()}
      />
    );

    const differences = [...document.querySelectorAll(".np-tg-candidate__metrics > div:nth-child(2) dd")]
      .map((node) => node.textContent);
    expect(differences).toEqual(["−9.0°C", "+12.3°C"]);
    expect(document.body.textContent).not.toMatch(/-\d/);

    // Below the target reads red with ▼, above it green with ▲ (classes drive colour and arrow).
    const deltas = [...document.querySelectorAll(".np-tg-delta")].map((node) => node.className);
    expect(deltas).toEqual(["np-tg-delta is-down", "np-tg-delta is-up"]);
  });

  it("gives an exact hit no direction", () => {
    render(
      <ReverseDesignResults
        data={{ ...data, total: 1, results: [{ ...candidate(1), tg_value: 450.02 }] }}
        error={null}
        submittedRequest={request}
        onOpenKnowledge={vi.fn()}
      />
    );
    expect(document.querySelector(".np-tg-delta")?.textContent).toBe("0.0");
    expect(document.querySelector(".np-tg-delta")?.className).toBe("np-tg-delta");
  });

  it("previews both monomer names on the collapsed fold", () => {
    render(
      <ReverseDesignResults
        data={{ ...data, total: 1, results: [{ ...candidate(1), monomer_b_iupac: null }] }}
        error={null}
        submittedRequest={request}
        onOpenKnowledge={vi.fn()}
      />
    );
    const summary = document.querySelector(".np-tg-candidate__details summary") as HTMLElement;
    // Without an IUPAC name the monomer's SMILES stands in, as in the knowledge search terms.
    expect(within(summary).getByText("IUPAC A 1 + B1")).toBeTruthy();
  });

  it("leaves the card empty before any search except for guidance on what to do first", () => {
    render(<ReverseDesignResults data={null} error={null} submittedRequest={null} onOpenKnowledge={vi.fn()} />);
    const idle = document.querySelector(".np-tg-idle") as HTMLElement;
    expect(within(idle).getByText("候选会显示在这里")).toBeTruthy();
    // One sentence per layout; the CSS shows the one whose directions match (canvas left, or above).
    expect(idle.querySelector(".np-tg-idle__wide")?.textContent).toBe("请在左侧画板画好参考结构，确认上方的搜索条件后，点击“运行搜索”。");
    expect(idle.querySelector(".np-tg-idle__stacked")?.textContent).toBe("请在上方画板画好参考结构，确认搜索条件后，点击下方的“运行搜索”。");
    expect(document.querySelector(".np-tg-candidate, .np-tg-stats")).toBeNull();
  });

  it("shows only a progress bar and the live counts while searching", () => {
    render(
      <ReverseDesignResults
        data={null}
        error={null}
        isLoading
        job={{
          job_id: "job-1",
          status: "running",
          target_tg: 450,
          similarity_threshold: 0.7,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:01Z",
          started_at: "2026-01-01T00:00:00Z",
          finished_at: null,
          scanned_rows: 1234,
          matched_count: 12,
          current_tg_radius: 30,
          best_similarity_score: 0.9,
          message: null,
          error: null,
          result: null
        }}
        submittedRequest={request}
        onOpenKnowledge={vi.fn()}
      />
    );
    expect(screen.getByRole("progressbar", { name: "搜索进度" })).toBeTruthy();
    expect(screen.getByRole("status").textContent).toBe("正在按 Tg 距离和结构相似度扫描 PI 数据库…");
    // The counts sit outside the status region, so each poll is not read out.
    expect(document.querySelector(".np-tg-progress__counts")?.textContent).toBe(`已扫描${(1234).toLocaleString()}条 · 已命中12个`);
    expect(document.querySelector(".np-tg-skeleton, .np-tg-stats")).toBeNull();
  });
});
