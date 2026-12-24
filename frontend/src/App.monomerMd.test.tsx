// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { preloadPage } from "./pages";

// These cases exercise routing after transport; cold loading is covered separately.
beforeAll(async () => {
  await Promise.all(["monomerMdSimulation"].map(module => preloadPage(module as Parameters<typeof preloadPage>[0])));
});

vi.mock("./components/MonomerMdSimulationPage", () => ({
  MonomerMdSimulationPage: ({
    initialJobId,
    onJobIdChange
  }: {
    initialJobId: string | null;
    onJobIdChange: (jobId: string | null) => void;
  }) => (
    <div data-testid="monomer-md-route">
      <span>{initialJobId ?? "no-job"}</span>
      <button type="button" onClick={() => onJobIdChange("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")}>选择任务 B</button>
      <button type="button" onClick={() => onJobIdChange(null)}>清除任务</button>
    </div>
  )
}));

vi.mock("./components/AgentWorkspaceHomePage", () => ({
  AgentWorkspaceHomePage: () => null,
  agentWorkspaceUrl: () => null
}));

beforeEach(() => {
  window.history.replaceState({}, "", "/");
  window.localStorage.clear();
  vi.spyOn(window, "scrollTo").mockImplementation(() => {});
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("单体 MD 深链路由", () => {
  it("首次打开及历史导航清除旧按钮传入的事件对象，保留其他参数、锚点及历史状态", () => {
    const path = "/monomer-md-simulation";
    const state = { from: "tools" };
    window.history.replaceState(state, "", path + "?job=%5Bobject+Object%5D&view=demo#config");
    const length = window.history.length;
    render(<App />);
    expect(window.location.search + window.location.hash).toBe("?view=demo#config");
    expect(window.history.state).toEqual(state);
    expect(window.history.length).toBe(length);
    expect(screen.getByTestId("monomer-md-route").textContent).toContain("no-job");

    window.history.pushState(state, "", path + "?job=%5Bobject%20Object%5D");
    fireEvent(window, new PopStateEvent("popstate"));
    expect(window.location.pathname + window.location.search).toBe(path);
    expect(window.history.state).toEqual(state);
    expect(window.history.length).toBe(length + 1);
  });

  it("不改写重复的任务参数", () => {
    const search = "?job=%5Bobject+Object%5D&job=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    window.history.replaceState({}, "", "/monomer-md-simulation" + search);
    render(<App />);
    expect(window.location.search).toBe(search);
    expect(screen.getByTestId("monomer-md-route").textContent).toContain("no-job");
  });

  it("从任务结果后退到无任务入口时重建配置页，页内清除任务时保留当前页面", () => {
    const path = "/monomer-md-simulation";
    window.history.replaceState({}, "", path + "?job=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
    render(<App />);
    const result = screen.getByTestId("monomer-md-route");
    window.history.replaceState({}, "", path);
    fireEvent(window, new PopStateEvent("popstate"));
    const config = screen.getByTestId("monomer-md-route");
    expect(config).not.toBe(result);
    expect(config.textContent).toContain("no-job");

    fireEvent.click(screen.getByRole("button", { name: "选择任务 B" }));
    expect(screen.getByTestId("monomer-md-route")).toBe(config);
    fireEvent.click(screen.getByRole("button", { name: "清除任务" }));
    expect(screen.getByTestId("monomer-md-route")).toBe(config);
    expect(config.textContent).toContain("no-job");
  });

  it("冷启动、任务回调、popstate 与清除查询参数保持同步", () => {
    const first = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const third = "cccccccccccccccccccccccccccccccc";
    window.history.replaceState({}, "", `/monomer-md-simulation?job=${first}`);
    render(<App />);

    expect(screen.getByTestId("monomer-md-route").textContent).toContain(first);
    fireEvent.click(screen.getByRole("button", { name: "选择任务 B" }));
    expect(window.location.pathname).toBe("/monomer-md-simulation");
    expect(window.location.search).toBe("?job=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");
    expect(screen.getByTestId("monomer-md-route").textContent).toContain("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");

    window.history.pushState({}, "", `/monomer-md-simulation?job=${third}`);
    fireEvent(window, new PopStateEvent("popstate"));
    expect(screen.getByTestId("monomer-md-route").textContent).toContain(third);

    fireEvent.click(screen.getByRole("button", { name: "清除任务" }));
    expect(window.location.search).toBe("");
    expect(screen.getByTestId("monomer-md-route").textContent).toContain("no-job");
  });

  it("非法查询不会成为可恢复任务 ID", () => {
    window.history.replaceState({}, "", "/monomer-md-simulation?job=../../secret");
    render(<App />);
    expect(window.location.search).toBe("?job=../../secret");
    expect(screen.getByTestId("monomer-md-route").textContent).toContain("no-job");
  });
});
