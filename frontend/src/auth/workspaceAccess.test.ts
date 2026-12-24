/* @vitest-environment jsdom */
// @vitest-environment-options {"url":"https://app.dev.test:9001/"}
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { agentWorkspaceUrl } from "../components/AgentWorkspaceHomePage";
import { waitForWorkspaceAtLogin } from "../components/PrivateAgentFrame";
import { privateWorkspaceEnabled, workspaceAllowed } from "./workspaceAccess";
import { GUEST_SESSION } from "./session";

const member = { ...GUEST_SESSION, authenticated: true, session_id: "login",
  user: { id: "owner", username: "member", must_change_password: false },
  capabilities: { "openscience.use": true, "openscience.private": true } };

describe("9001 专用发布", () => {
  beforeEach(() => {
    vi.stubEnv("VITE_DEV9001_WORKSPACE", "isolated");
    vi.stubEnv("VITE_DEV9001_PARENT_ORIGIN", "https://app.dev.test:9001");
    vi.stubEnv("VITE_OPENSCIENCE_ROUTER_URL", "https://agent.dev.test:9001/");
    vi.stubEnv("VITE_AGENT_WORKSPACE_URL", "https://shared.example.test:9011/");
    for (const name of ["PER_USER", "REUSE_FRAME", "LOGIN_PRELOAD_TRIAL", "WAIT_AT_LOGIN"]) {
      vi.stubEnv("VITE_OPENSCIENCE_" + name, "true");
    }
  });
  afterEach(() => vi.unstubAllEnvs());

  it("仅对已授权的本户启用预热", () => {
    expect(waitForWorkspaceAtLogin()).toBe(true);
    expect(agentWorkspaceUrl()).toBe("https://agent.dev.test:9001/");
    expect(workspaceAllowed(member)).toBe(true);
    expect(workspaceAllowed(GUEST_SESSION)).toBe(false);
    expect(workspaceAllowed({ ...member, capabilities: { "openscience.use": true } })).toBe(false);
    expect(workspaceAllowed({ ...member, capabilities: { "openscience.private": true } })).toBe(false);
    expect(workspaceAllowed({ ...member, user: { ...member.user, must_change_password: true } })).toBe(false);
  });

  it.each([
    ["VITE_DEV9001_WORKSPACE", "closed"], ["VITE_DEV9001_WORKSPACE", "typo"],
    ["VITE_DEV9001_PARENT_ORIGIN", "https://wrong.dev.test:9001"],
    ["VITE_OPENSCIENCE_PER_USER", "false"], ["VITE_OPENSCIENCE_ROUTER_URL", ""],
    ...["https://app.dev.test:9001/", "https://agent.dev.test:9011/", "http://agent.dev.test:9001/",
      "https://agent.other.test:9001/", "https://agent.dev.test:9001/path",
      "https://x@agent.dev.test:9001/"].map(value => ["VITE_OPENSCIENCE_ROUTER_URL", value])
  ])("关闭或配置异常绝不回落到共享助手 %s=%s", (key, value) => {
    vi.stubEnv(key, value);
    expect(privateWorkspaceEnabled()).toBe(false);
    expect(workspaceAllowed(member)).toBe(false);
    expect(agentWorkspaceUrl()).toBe("");
    expect(waitForWorkspaceAtLogin()).toBe(false);
  });

  it("非专用构建保留原有共享入口", () => {
    vi.stubEnv("VITE_DEV9001_WORKSPACE", undefined);
    vi.stubEnv("VITE_OPENSCIENCE_PER_USER", "false");
    expect(agentWorkspaceUrl()).toBe("https://shared.example.test:9011/");
  });
});
