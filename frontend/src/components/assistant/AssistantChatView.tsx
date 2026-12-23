import "../../styles/assistant-panel.css";
import { ArrowUp, Plus, Sparkles, Square, Trash2, X } from "lucide-react";
import { useRef, type ReactNode, type RefObject } from "react";

export function AssistantHeader({ titleId, title, status, onClear, onClose }: {
  titleId: string; title: string; status: string; onClear: () => void; onClose: () => void;
}) {
  return (
    <header className="np-sw-popover__header tg-assistant-header">
      <div>
        <span className="np-sw-popover__mark tg-assistant-mark"><Sparkles aria-hidden="true" /></span>
        <span><h2 id={titleId}>{title}</h2><small>{status}</small></span>
      </div>
      <span className="np-sw-popover__actions tg-assistant-header-actions">
        <button type="button" className="np-sw-icon-button" aria-label="清空当前对话（不可恢复）"
          title="清空当前对话（不可恢复）" onClick={onClear}><Trash2 /></button>
        <button type="button" className="np-sw-icon-button" aria-label="收起 AI 助手" onClick={onClose}><X /></button>
      </span>
    </header>
  );
}

export function AssistantWelcome({ diagnostic, suggestions, onSelect }: {
  diagnostic?: string; suggestions: string[]; onSelect: (suggestion: string) => void;
}) {
  return (
    <div className="np-sw-assistant-welcome tg-assistant-welcome">
      <span className="tg-assistant-orb"><Sparkles aria-hidden="true" /></span>
      <h3><em>你好，</em><br />今天想一起研究什么？</h3>
      {diagnostic && <p>{diagnostic}</p>}
      <div className="np-sw-assistant-suggestions tg-assistant-suggestions">
        {suggestions.map(suggestion => (
          <button type="button" key={suggestion} onClick={() => onSelect(suggestion)}>
            <Sparkles aria-hidden="true" />{suggestion}
          </button>
        ))}
      </div>
    </div>
  );
}

export function AssistantMessage({ role, children }: { role: "user" | "assistant"; children: ReactNode }) {
  return (
    <article className={`tg-assistant-message is-${role}`}>
      <span>{role === "user" ? "你" : "AI"}</span>
      <div>{children}</div>
    </article>
  );
}

type AssistantInputProps = {
  inputRef: RefObject<HTMLTextAreaElement | null>;
  text: string;
  onText: (value: string) => void;
  label: string;
  placeholder: string;
  fileLabel: string;
  selectedImage: { file: File; url: string | null } | null;
  onImage: (file?: File) => void;
  onRemoveImage: () => void;
  available: boolean;
  busy: boolean;
  streaming: boolean;
  canChooseImage?: () => boolean;
  onSend: () => void;
  onStop: () => void;
};

export function AssistantInput({
  inputRef, text, onText, label, placeholder, fileLabel, selectedImage, onImage, onRemoveImage,
  available, busy, streaming, canChooseImage, onSend, onStop,
}: AssistantInputProps) {
  const fileInput = useRef<HTMLInputElement>(null);
  const composing = useRef(false);
  return (
    <div className="tg-assistant-input-shell">
      <input ref={fileInput} className="np-sw-visually-hidden" type="file" tabIndex={-1}
        accept="image/png,image/jpeg,image/webp" aria-label={fileLabel}
        onChange={event => {
          const file = event.currentTarget.files?.[0];
          event.currentTarget.value = "";
          onImage(file);
        }} />
      {selectedImage && (
        <div className="tg-assistant-image-preview">
          {selectedImage.url && <img src={selectedImage.url} alt="待发送图片预览" />}
          <span title={selectedImage.file.name}>{selectedImage.file.name}</span>
          <button type="button" aria-label="删除待发送图片" onClick={onRemoveImage}><X /></button>
        </div>
      )}
      <textarea ref={inputRef} rows={2} value={text} maxLength={8000} disabled={!available}
        aria-label={label} placeholder={placeholder} onChange={event => onText(event.currentTarget.value)}
        onCompositionStart={() => { composing.current = true; }}
        onCompositionEnd={() => { composing.current = false; }}
        onKeyDown={event => {
          if (event.key === "Enter" && !event.shiftKey && !composing.current &&
              !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) {
            event.preventDefault();
            if (!busy) onSend();
          }
        }} />
      <div className="tg-assistant-input-actions">
        <button type="button" className="tg-assistant-add-image" aria-label="上传图片给 AI 分析"
          title="上传图片给 AI 分析" disabled={!available || busy}
          onClick={() => { if (!canChooseImage || canChooseImage()) fileInput.current?.click(); }}><Plus /></button>
        {streaming ? (
          <button type="button" aria-label="停止生成" onClick={onStop}><Square /></button>
        ) : (
          <button type="button" aria-label="发送消息" disabled={(!text.trim() && !selectedImage) || !available || busy}
            onClick={onSend}><ArrowUp /></button>
        )}
      </div>
    </div>
  );
}
