import { Fragment, useEffect, useRef, useState } from "react";
import { Check, LoaderCircle, RefreshCcw, Undo2 } from "lucide-react";
import { createPrivateObjectURL, revokePrivateObjectURL } from "../../auth/objectUrls";
import { AssistantHeader, AssistantInput, AssistantMessage, AssistantWelcome } from "../assistant/AssistantChatView";
import { SafeMarkdown } from "../assistant/SafeMarkdown";
import { getSession, getSessionEpoch, onSessionRetired } from "../../auth/session";
import { requestServiceAccess } from "../../auth/guestAccess";
import { useWorkbenchAssistant, type WorkbenchTurn } from "../../hooks/useWorkbenchAssistant";
import { fetchStructure2D } from "../../services/api";
import { getWorkbenchAssistantStatus, type WorkbenchAssistantAdapter } from "../../services/workbenchAssistant";
import type { TgAssistantStatusResponse } from "../../types";
import { StructureSvg } from "../StructureSvg";
import { getWorkbenchSuggestions, type WorkbenchSuggestionState } from "./workbenchSuggestions";
import { WORKBENCH_MODULES } from "./workbenchModules";
import "../../styles/workbench-assistant.css";

function StructureComparison({ smiles, original }: { smiles: string | null; original: boolean }) {
  const [svg, setSvg] = useState("");
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    setSvg("");
    setFailed(false);
    if (!smiles) return;
    const abort = new AbortController();
    const epoch = getSessionEpoch();
    const current = () => !abort.signal.aborted && epoch === getSessionEpoch();
    void fetchStructure2D(smiles, abort.signal).then(result => {
      if (current()) { setSvg(result.structure_svg); setFailed(!result.structure_svg); }
    }).catch(() => { if (current()) setFailed(true); });
    return () => abort.abort();
  }, [smiles]);
  const name = original ? "发送时的结构" : "候选结构";
  return <figure>
    <figcaption>{name}</figcaption>
    {svg ? <StructureSvg svg={svg} alt={name + "二维图"} /> :
      <small>{!smiles ? "空画板" : failed ? "二维预览不可用" : "正在生成二维预览…"}</small>}
    <code data-testid={original ? "workbench-original-smiles" : "workbench-candidate-smiles"}>{smiles}</code>
  </figure>;
}

const cardLabels = { pending: "", applying: "正在执行…", applied: "已应用", expired: "建议已过期", failed: "操作失败", ignored: "已忽略", undone: "已撤销" };

function ProposalCard({ card, busy, decide }: {
  card: WorkbenchTurn["cards"][number]; busy: boolean; decide: (choice: "apply" | "ignore" | "undo") => void
}) {
  const p = card.proposal;
  const moduleName = p.type === "navigate" ? WORKBENCH_MODULES.find(m => m.id === p.target)?.name : null;
  return <section className={`tg-assistant-action-card is-${card.state}`} data-testid={p.type === "set_structure" ? "workbench-structure-proposal" : "workbench-navigation"}>
    <strong>{p.type === "set_structure" ? "建议替换画板结构" : "推荐模块"}</strong>
    {p.reason && <p>{p.reason}</p>}
    {p.type === "set_structure" && <>
      <div className="wb-assistant-comparison"><StructureComparison smiles={p.previous} original /><StructureComparison smiles={p.smiles} original={false} /></div>
      <small>应用后将替换整个结构，二维布局可能变化。</small>
    </>}
    {card.state === "pending" && <div>
      <button type="button" disabled={busy} onClick={() => decide("apply")}><Check />{moduleName ? "前往" + moduleName : "应用候选结构"}</button>
      <button type="button" disabled={busy} onClick={() => decide("ignore")}>忽略建议</button>
    </div>}
    {card.state !== "pending" && <small role="status">{card.detail || cardLabels[card.state]}</small>}
    {card.undoRevision && card.state === "applied" && <button type="button" disabled={busy} onClick={() => decide("undo")}><Undo2 />撤销此次替换</button>}
  </section>;
}

export function WorkbenchAssistantPanel({ active, open, adapter, canvasState, onClose }: {
  active: boolean; open: boolean; adapter: WorkbenchAssistantAdapter; canvasState: WorkbenchSuggestionState; onClose: () => void
}) {
  const session = useWorkbenchAssistant(active, adapter);
  const [text, setText] = useState("");
  const [attachCanvas, setAttachCanvas] = useState(false);
  const [image, setImage] = useState<{ file: File; url: string | null } | null>(null);
  const [notice, setNotice] = useState("");
  const [status, setStatus] = useState<TgAssistantStatusResponse>();
  const [statusError, setStatusError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const input = useRef<HTMLTextAreaElement>(null);
  const thread = useRef<HTMLDivElement>(null);
  const scrollWithAnswer = useRef(true);
  const visible = active && open;

  useEffect(() => {
    if (!visible || !getSession().authenticated || getSession().account_type === "free") return;
    const abort = new AbortController();
    setStatusError(false);
    void getWorkbenchAssistantStatus(abort.signal).then(result => {
      if (!abort.signal.aborted) setStatus(result);
    }).catch(() => { if (!abort.signal.aborted) setStatusError(true); });
    return () => abort.abort();
  }, [visible, refresh]);
  useEffect(() => () => { if (image?.url) revokePrivateObjectURL(image.url); }, [image]);

  useEffect(() => onSessionRetired(() => {
    setText(""); setAttachCanvas(false); setImage(null); setNotice(""); setStatus(undefined);
  }), []);
  useEffect(() => {
    if (visible && thread.current && scrollWithAnswer.current) thread.current.scrollTop = thread.current.scrollHeight;
  }, [visible, session.turns]);

  useEffect(() => {
    if (!active) { setImage(null); setAttachCanvas(false); }
  }, [active]);

  const available = !statusError && (!status || (status.enabled && status.configured));
  function newChat() {
    session.reset();
    setImage(null); setText(""); setNotice(""); setAttachCanvas(false);
    scrollWithAnswer.current = true;
  }
  function chooseFile(next?: File) {
    if (!next) return;
    const types: readonly string[] = status?.image.accepted_mime_types ?? ["image/png", "image/jpeg", "image/webp"];
    if (!types.includes(next.type) || next.size <= 0 || next.size > (status?.image.max_bytes ?? 5 * 1024 * 1024)) {
      setNotice("请选择大小符合限制的 PNG、JPEG 或 WebP 图片。"); return;
    }
    let url: string | null = null;
    try { url = createPrivateObjectURL(next); } catch { /* Retain the file if previews are unavailable. */ }
    setImage({ file: next, url });
    setNotice("");
  }
  function submit() {
    const question = text.trim() || (image ? "请分析这张图片" : "");
    if (!available || !visible || !question) return;
    if (session.send(question, { attachCanvas, file: image?.file })) {
      setImage(null); setText(""); setNotice(""); scrollWithAnswer.current = true;
      input.current?.focus();
    }
  }

  const identity = getSession();
  const serviceStatus = !identity.authenticated ? "登录后可使用" : identity.account_type === "free" ? "会员可用" :
    !available ? "AI 服务暂不可用" : status ? "AI 服务已就绪" : "正在检查 AI 服务";
  return (
    <>
      <AssistantHeader titleId="structure-assistant-title" title="结构 AI 助手" status={serviceStatus}
        onClear={newChat} onClose={onClose} />
      <div ref={thread} className="tg-assistant-body" role="log" aria-label="结构助手对话" aria-live="polite"
        onScroll={event => {
          const el = event.currentTarget;
          scrollWithAnswer.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
        }}>
        <div className="np-sw-assistant-context tg-assistant-context" aria-label="当前 AI 上下文">
          <span className={attachCanvas ? "is-ready" : undefined}><i />{attachCanvas ? "本轮附带画板" : "本轮未附带画板"}</span>
          {image && <span><i />已选参考图</span>}
        </div>
        {session.turns.length === 0 ? (
          <AssistantWelcome
            suggestions={available ? getWorkbenchSuggestions(canvasState, attachCanvas, Boolean(image)) : []}
            onSelect={prompt => { setText(prompt); input.current?.focus(); }}
          />
        ) : (
          <div className="tg-assistant-thread">
            {session.turns.map(turn => (
              <Fragment key={turn.id}>
                <AssistantMessage role="user">
                  <SafeMarkdown content={turn.question} />
                  {turn.canvasAttachment && <small>{turn.canvasAttachment}</small>}
                  {turn.attachment && <small>参考图 · {turn.attachment}</small>}
                </AssistantMessage>
                <AssistantMessage role="assistant">
                  {turn.answer && <SafeMarkdown content={turn.answer} />}
                  {turn.stage && <small className="tg-assistant-thinking" role="status">
                    <LoaderCircle className="np-sw-spin" />{turn.stage}
                  </small>}
                  {turn.status === "stopped" && <small>已停止生成</small>}
                  {turn.notice && <small role="status">{turn.notice}</small>}
                  {session.retryId === turn.id && <div className="tg-assistant-message-error">
                    <button type="button" disabled={session.busy} onClick={session.retry}><RefreshCcw />重试原请求</button>
                  </div>}
                  {turn.canRefill && turn === session.turns.at(-1) && <div className="tg-assistant-message-error">
                    <button type="button" disabled={session.busy || !!text}
                      onClick={() => { setText(turn.question); input.current?.focus(); }}>填入原问题</button>
                  </div>}
                </AssistantMessage>
                {visible && turn.cards.map((card, index) => (
                  <ProposalCard key={index} card={card} busy={session.busy}
                    decide={choice => void session.decide(turn.id, index, choice)} />
                ))}
              </Fragment>
            ))}
          </div>
        )}
      </div>
      <footer className="tg-assistant-composer">
        {statusError && <p className="tg-assistant-unavailable" role="alert">
          未能读取服务状态。<button type="button" onClick={() => setRefresh(v => v + 1)}>重新检查</button>
        </p>}
        <div className="tg-assistant-context-toggle">
          <label><input type="checkbox" checked={attachCanvas}
            onChange={event => setAttachCanvas(event.currentTarget.checked)} />附带画板二维图（含 SMILES）</label>
        </div>
        <AssistantInput
          inputRef={input} text={text} onText={setText} label="发送给结构 AI 助手的消息"
          placeholder="向 AI 助手提问，或描述想尝试的结构修改…" fileLabel="上传参考图片"
          selectedImage={image} onImage={chooseFile} onRemoveImage={() => setImage(null)}
          canChooseImage={requestServiceAccess} available={available} busy={session.busy}
          streaming={session.turns.some(turn => turn.status === "working")} onStop={session.stop} onSend={submit}
        />
        {notice && <p className="tg-assistant-image-error" role="alert">{notice}</p>}
      </footer>
    </>
  );
}
