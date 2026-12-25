/* @vitest-environment jsdom */
// @vitest-environment-options {"url":"http://192.0.2.9:9001/research-tools"}
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { agentWorkspaceUrl } from "../components/AgentWorkspaceHomePage";
import { privateWorkspaceEnabled, workspaceAllowed } from "./workspaceAccess";
import { GUEST_SESSION } from "./session";

const origin = window.location.origin;

describe("9001 HTTP 专用入口", () => {
  beforeEach(() => {
    vi.stubEnv("VITE_DEV9001_HTTP", "1");
    vi.stubEnv("VITE_DEV9001_WORKSPACE", "isolated");
    vi.stubEnv("VITE_DEV9001_PARENT_ORIGIN", origin);
    vi.stubEnv("VITE_OPENSCIENCE_ROUTER_URL", origin + "/");
    vi.stubEnv("VITE_OPENSCIENCE_PER_USER", "true");
    vi.stubEnv("VITE_AGENT_WORKSPACE_URL", "http://shared.example.test:9011/");
  });
  afterEach(() => vi.unstubAllEnvs());

  it("仅拼接固定子路径并保持登录及权限限制", () => {
    expect(privateWorkspaceEnabled()).toBe(true);
    expect(agentWorkspaceUrl()).toBe(origin + "/assistant/");
    expect(workspaceAllowed(GUEST_SESSION)).toBe(false);
  });

  const invalid: [string, string | undefined][] = [
    ["VITE_DEV9001_WORKSPACE", "closed"], ["VITE_DEV9001_WORKSPACE", undefined],
    ["VITE_DEV9001_HTTP", undefined], ["VITE_DEV9001_HTTP", "0"], ["VITE_DEV9001_HTTP", "true"],
    ["VITE_OPENSCIENCE_PER_USER", "false"], ["VITE_DEV9001_PARENT_ORIGIN", origin + "/"],
    ...[origin + "/other", origin + "/?x=1", origin + "/#here", "http://192.0.2.9:9011/",
      "http://192.0.2.10:9001/", "https://agent.dev.test:9001/"].map<[string, string]>(value => ["VITE_OPENSCIENCE_ROUTER_URL", value]),
  ];
  it.each(invalid)("配置不一致时关闭助手 %s=%s", (key, value) => {
    vi.stubEnv(key, value);
    expect(privateWorkspaceEnabled()).toBe(false);
    expect(agentWorkspaceUrl()).toBe("");
  });
});
