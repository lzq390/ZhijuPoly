import { ArrowUp, Check, Info, MessageCircleQuestionMark, Paperclip, Sparkles, type LucideIcon } from "lucide-react";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";

export type ModuleAssistantMessage = {
  id: number;
  role: "user" | "assistant";
  content: string;
};

/** A themed set of suggested questions; a page with several kinds of question groups them. */
export type ModuleAssistantSuggestionGroup = {
  title: string;
  Icon: LucideIcon;
  items: readonly string[];
};

/** One item of the page the assistant could read; `value` is what gets attached, if anything. */
export type ModuleAssistantChip = {
  label: string;
  value: string | null;
  Icon: LucideIcon;
};

type ModuleAssistantProps = {
  chips: readonly ModuleAssistantChip[];
  welcomeTitle: string;
  welcomeText: string;
  /** Suggested questions: a plain list, or groups with a title and icon each. */
  suggestions: readonly string[] | readonly ModuleAssistantSuggestionGroup[];
  placeholder: string;
  messages: readonly ModuleAssistantMessage[];
  attachContext: boolean;
  onAttachContextChange: (attach: boolean) => void;
  onSend: (text: string) => void;
  onClear: () => void;
};

type Suggestion = { text: string; Icon: LucideIcon };

const FOLLOW_UP_COUNT = 3;

function isGrouped(
  suggestions: readonly string[] | readonly ModuleAssistantSuggestionGroup[]
): suggestions is readonly ModuleAssistantSuggestionGroup[] {
  return typeof suggestions[0] === "object";
}

/** Every suggestion with its icon, one from each group in turn: the first of each group, then the second, … */
function interleaved(suggestions: readonly string[] | readonly ModuleAssistantSuggestionGroup[]): Suggestion[] {
  const lists: Suggestion[][] = isGrouped(suggestions)
    ? suggestions.map(({ Icon, items }) => items.map((text) => ({ text, Icon })))
    : [suggestions.map((text) => ({ text, Icon: MessageCircleQuestionMark }))];
  const longest = Math.max(0, ...lists.map((items) => items.length));
  const order: Suggestion[] = [];
  for (let index = 0; index < longest; index += 1) {
    for (const items of lists) if (index < items.length) order.push(items[index]);
  }
  return order;
}

/**
 * Before the first question: one suggestion per group (a plain list shows whole). After it ("接着问"):
 * up to three not asked yet, in the same turn order, so the groups' second questions come up then.
 */
function shownSuggestions(
  suggestions: readonly string[] | readonly ModuleAssistantSuggestionGroup[],
  messages: readonly ModuleAssistantMessage[]
) {
  const order = interleaved(suggestions);
  if (messages.length === 0) return isGrouped(suggestions) ? order.slice(0, suggestions.length) : order;
  const asked = new Set(messages.filter((message) => message.role === "user").map((message) => message.content));
  return order.filter(({ text }) => !asked.has(text)).slice(0, FOLLOW_UP_COUNT);
}

/**
 * The AI assistant panel of the module dock (MASTER 3.5). Before the first question the panel greets:
 * a large centred question with a line under it, and a short stack of suggestion pills above the
 * composer. After it the messages run from the top, and "接着问" pills (suggestions not asked yet) follow
 * the last reply. The composer is one lifted card: on top what the page offers the assistant (its
 * chips, blue once they will be attached), then the text, then the 附带当前页面 toggle and the send
 * button. Under it a quiet line says the assistant is not connected, beside 清空对话.
 * Styled by the precision kit (`.np-hp-assistant`, plus `.np-module-assistant` for this layout; the
 * Tg page's own assistant keeps the older one), so the page root carries `.np-precision`. Interface
 * only: questions stay on the page until a model service is connected; the page decides the reply.
 */
export function ModuleAssistant({
  chips,
  welcomeTitle,
  welcomeText,
  suggestions,
  placeholder,
  messages,
  attachContext,
  onAttachContextChange,
  onSend,
  onClear
}: ModuleAssistantProps) {
  const [draft, setDraft] = useState("");
  const composingRef = useRef(false);
  const logRef = useRef<HTMLDivElement | null>(null);
  const attachId = useId();
  const hintId = useId();
  const pills = shownSuggestions(suggestions, messages);

  // Keep the newest message in view; with none (first open, or after 清空对话) start from the top, so a
  // greeting taller than the panel shows its heading first.
  useEffect(() => {
    const log = logRef.current;
    if (log) log.scrollTop = messages.length > 0 ? log.scrollHeight : 0;
  }, [messages.length]);

  function send(text: string) {
    const value = text.trim();
    if (!value) return;
    onSend(value);
    setDraft("");
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    send(draft);
  }

  return (
    <div className="np-hp-assistant np-module-assistant">
      <div ref={logRef} className="np-hp-assistant__log" role="log" aria-live="polite" aria-label="对话">
        {messages.length === 0 ? (
          <>
            <div className="np-module-assistant__hello">
              <Sparkles aria-hidden="true" />
              <strong>{welcomeTitle}</strong>
              <p>{welcomeText}</p>
            </div>
            <SuggestionPills label="可以这样问" items={pills} onSend={send} />
          </>
        ) : (
          <>
            <ol className="np-hp-assistant__messages">
              {messages.map((message) => (
                <li key={message.id} className={`is-${message.role}`}>
                  {message.role === "assistant" ? <span className="np-hp-assistant__avatar" aria-hidden="true"><Sparkles /></span> : null}
                  <div>
                    <span className="np-hp-assistant__sr">{message.role === "user" ? "你：" : "AI 助手："}</span>
                    {message.content}
                  </div>
                </li>
              ))}
            </ol>
            {/* Not part of what the log announces: only the messages are. */}
            {pills.length > 0 ? <SuggestionPills label="接着问" items={pills} onSend={send} quiet /> : null}
          </>
        )}
      </div>

      <form className="np-hp-assistant__composer" onSubmit={submit}>
        <div className="np-hp-assistant__input">
          <div className="np-module-assistant__context" aria-label="AI 可读取的页面内容">
            <small>{attachContext ? "将附带" : "可附带"}</small>
            {chips.map(({ label, value, Icon }) => (
              <span
                key={label}
                className={`np-module-assistant__chip${attachContext && value !== null ? " is-attached" : ""}${value === null ? " is-empty" : ""}`}
                title={value ?? undefined}
              >
                <Icon aria-hidden="true" />
                {label}
                {value ? <code>{value}</code> : null}
              </span>
            ))}
          </div>
          <textarea
            rows={1}
            value={draft}
            maxLength={4000}
            placeholder={placeholder}
            aria-label="发送给 AI 助手的消息"
            aria-describedby={hintId}
            onChange={(event) => setDraft(event.currentTarget.value)}
            onCompositionStart={() => { composingRef.current = true; }}
            onCompositionEnd={() => { composingRef.current = false; }}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey && !composingRef.current && !event.nativeEvent.isComposing) {
                event.preventDefault();
                send(draft);
              }
            }}
          />
          <div className="np-module-assistant__bar">
            <label className="np-module-assistant__attach" htmlFor={attachId}>
              <input
                id={attachId}
                type="checkbox"
                checked={attachContext}
                onChange={(event) => onAttachContextChange(event.currentTarget.checked)}
              />
              {attachContext ? <Check aria-hidden="true" /> : <Paperclip aria-hidden="true" />}
              附带当前页面
            </label>
            <span id={hintId} className="np-hp-assistant__sr">Enter 发送，Shift + Enter 换行</span>
            <button type="submit" className="np-hp-assistant__send" aria-label="发送消息" disabled={!draft.trim()}>
              <ArrowUp aria-hidden="true" />
            </button>
          </div>
        </div>
        <div className="np-module-assistant__foot">
          <p>
            <Info aria-hidden="true" />
            AI 助手暂未开放，问题只留在本页
          </p>
          {messages.length > 0 ? (
            <button type="button" className="np-hp-link" onClick={onClear}>清空对话</button>
          ) : null}
        </div>
      </form>
    </div>
  );
}

function SuggestionPills({
  label,
  items,
  onSend,
  quiet = false
}: {
  label: string;
  items: readonly Suggestion[];
  onSend: (text: string) => void;
  /** Follow-ups under the conversation: kept out of what the log announces. */
  quiet?: boolean;
}) {
  return (
    <ul className="np-module-assistant__pills" aria-label={label} aria-live={quiet ? "off" : undefined}>
      {items.map(({ text, Icon }) => (
        <li key={text}>
          <button type="button" onClick={() => onSend(text)}>
            <Icon aria-hidden="true" />
            <span>{text}</span>
          </button>
        </li>
      ))}
    </ul>
  );
}
