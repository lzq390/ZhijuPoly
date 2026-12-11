// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { Hexagon, PenLine, Route, ScanSearch } from "lucide-react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ModuleAssistant, type ModuleAssistantMessage, type ModuleAssistantSuggestionGroup } from "./ModuleAssistant";

afterEach(() => cleanup());

const GROUPS: readonly ModuleAssistantSuggestionGroup[] = [
  { title: "理解结构", Icon: ScanSearch, items: ["问题 A1", "问题 A2"] },
  { title: "画出结构", Icon: PenLine, items: ["问题 B1", "问题 B2"] },
  { title: "下一步", Icon: Route, items: ["问题 C1", "问题 C2"] }
];

function renderAssistant({
  suggestions = GROUPS,
  messages = [],
  attachContext = false,
  onSend = vi.fn(),
  onClear = vi.fn(),
  onAttachContextChange = vi.fn()
}: {
  suggestions?: readonly string[] | readonly ModuleAssistantSuggestionGroup[];
  messages?: readonly ModuleAssistantMessage[];
  attachContext?: boolean;
  onSend?: (text: string) => void;
  onClear?: () => void;
  onAttachContextChange?: (attach: boolean) => void;
} = {}) {
  render(
    <ModuleAssistant
      chips={[{ label: "结构", value: "*CC*", Icon: Hexagon }]}
      welcomeTitle="我可以帮你分析当前结构"
      welcomeText="说明文字"
      suggestions={suggestions}
      placeholder="问一问当前结构…"
      messages={messages}
      attachContext={attachContext}
      onAttachContextChange={onAttachContextChange}
      onSend={onSend}
      onClear={onClear}
    />
  );
  return { onSend, onClear, onAttachContextChange };
}

function conversation(...asked: string[]): ModuleAssistantMessage[] {
  return asked.flatMap((text, index) => [
    { id: index * 2 + 1, role: "user" as const, content: text },
    { id: index * 2 + 2, role: "assistant" as const, content: "AI 助手暂未开放，还不能回答问题。" }
  ]);
}

describe("ModuleAssistant", () => {
  it("还没提问时显示欢迎语，分组的建议每组先给第一条，点一条直接发送", () => {
    const { onSend } = renderAssistant();
    expect(screen.getByText("我可以帮你分析当前结构")).toBeTruthy();
    const list = screen.getByRole("list", { name: "可以这样问" });
    expect(within(list).getAllByRole("button").map((button) => button.textContent)).toEqual([
      "问题 A1",
      "问题 B1",
      "问题 C1"
    ]);
    fireEvent.click(within(list).getByRole("button", { name: "问题 B1" }));
    expect(onSend).toHaveBeenCalledWith("问题 B1");
  });

  it("不分组时建议全部列出", () => {
    renderAssistant({ suggestions: ["问题 1", "问题 2"] });
    const list = screen.getByRole("list", { name: "可以这样问" });
    expect(within(list).getAllByRole("button").map((button) => button.textContent)).toEqual(["问题 1", "问题 2"]);
  });

  it("问过之后在对话下方给出“接着问”：每组轮流取、跳过问过的，最多三条", () => {
    renderAssistant({ messages: conversation("问题 A1") });
    expect(screen.queryByRole("list", { name: "可以这样问" })).toBeNull();
    expect(screen.queryByText("我可以帮你分析当前结构")).toBeNull();
    const followUps = screen.getByRole("list", { name: "接着问" });
    expect(within(followUps).getAllByRole("button").map((button) => button.textContent)).toEqual([
      "问题 B1",
      "问题 C1",
      "问题 A2"
    ]);
    // Outside what the log announces.
    expect(followUps.getAttribute("aria-live")).toBe("off");
  });

  it("建议都问过后不再显示“接着问”", () => {
    renderAssistant({ suggestions: ["问题 1"], messages: conversation("问题 1") });
    expect(screen.queryByRole("list", { name: "接着问" })).toBeNull();
    expect(screen.getByRole("button", { name: "清空对话" })).toBeTruthy();
  });

  it("附带当前页面是输入框里的开关，结构标签随之变蓝", () => {
    const { onAttachContextChange } = renderAssistant();
    const context = screen.getByLabelText("AI 可读取的页面内容");
    expect(context.textContent).toContain("可附带");
    expect(context.querySelector(".is-attached")).toBeNull();
    fireEvent.click(screen.getByRole("checkbox", { name: "附带当前页面" }));
    expect(onAttachContextChange).toHaveBeenCalledWith(true);
    cleanup();
    renderAssistant({ attachContext: true });
    const attached = screen.getByLabelText("AI 可读取的页面内容");
    expect(attached.textContent).toContain("将附带");
    expect(attached.querySelector(".is-attached")?.textContent).toContain("*CC*");
  });

  it("Enter 发送、Shift + Enter 换行，空白内容不发送", () => {
    const { onSend } = renderAssistant();
    const input = screen.getByRole("textbox", { name: "发送给 AI 助手的消息" });
    const send = screen.getByRole("button", { name: "发送消息" });
    expect((send as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(input, { target: { value: "  " } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: "第一行" } });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(onSend).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSend).toHaveBeenCalledWith("第一行");
    expect((input as HTMLTextAreaElement).value).toBe("");
  });
});
