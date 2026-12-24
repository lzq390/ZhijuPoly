// Match the upload control in the pinned November build to the formats indexed by the private service.
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";

export const knowledgeChunk = "/assets/session-DxSaVjPe.js";

// This function runs in the pinned Solid turn component. Its only reactive
// inputs are the current turn and its native tool parts, never model prose.
export function turnPredictions(session, turn, assistants, parts) {
  const property = "Glass transition temperature";
  const readings = [];
  if (!session || !turn) return readings;
  for (const message of assistants) {
    if (message.role !== "assistant" || message.sessionID !== session || message.parentID !== turn ||
        !["m4local", "m4local-responses"].includes(message.providerID)) continue;
    for (const part of parts[message.id] ?? []) {
      if (part.type !== "tool" || part.tool !== "capability_gateway_predict_polymer_properties" ||
          !part.callID || part.messageID !== message.id || part.sessionID !== session) continue;
      const state = part.state, proof = state?.metadata?.nexpolyTg;
      if (state?.status !== "completed" || !proof || state.metadata.truncated ||
          proof.session !== session || proof.turn !== turn || proof.message !== message.id || proof.call !== part.callID ||
          !Array.isArray(state.input?.properties) || state.input.properties.length !== 1 ||
          state.input.properties[0] !== property || typeof proof.smiles !== "string" || !proof.smiles.trim() ||
          proof.smiles !== state.input.smiles || !Number.isFinite(proof.celsius)) continue;
      let result;
      try { result = JSON.parse(state.output); } catch { continue; }
      if (result?.predictions?.[property] !== proof.celsius || result?.units?.[property] !== "°C") continue;
      readings.push({ turn, message: message.id, call: part.callID, smiles: proof.smiles, property,
        value: new Intl.NumberFormat("en-US", { useGrouping: false, minimumFractionDigits: 2,
          maximumFractionDigits: 2 }).format(proof.celsius), unit: result.units[property] });
    }
  }
  return readings;
}

export function predictionCard(reading, locale) {
  const node = document.createElement("section");
  node.dataset.slot = "session-turn-prediction";
  node.dataset.turnId = reading.turn;
  node.dataset.toolMessageId = reading.message;
  node.dataset.callId = reading.call;
  node.setAttribute("role", "status");
  node.style.cssText = "padding:14px 16px;border:1px solid var(--border-weak-base,#8885);border-radius:10px;overflow-wrap:anywhere";
  const append = (tag, slot, text, style) => {
    const el = document.createElement(tag);
    el.dataset.slot = slot;
    el.textContent = text;
    el.style.cssText = style;
    node.append(el);
  };
  append("strong", "prediction-heading", locale.startsWith("zh") ? "RF 预测 · 玻璃化转变温度 (Tg)" : "RF prediction · Tg", "display:block");
  append("div", "prediction-property", reading.property, "font-size:13px");
  append("strong", "prediction-value", reading.value, "font-size:24px;line-height:1.7;font-variant-numeric:tabular-nums");
  node.append(" ");
  append("span", "prediction-unit", reading.unit, "font-size:16px");
  append("code", "prediction-smiles", reading.smiles, "display:block;white-space:pre-wrap;font-size:12px");
  return node;
}

// The offline assistant can return *CC* verbatim in its answer. In Markdown
// those stars turn into emphasis and silently change the polymer to CC.
// Keep the original text, including the stars, for this turn only.
export function literalTgAnswer(session, turn, assistants, parts, text) {
  if (!session || !turn || !text.includes("*")) return text;
  for (const message of assistants) {
    if (message.role !== "assistant" || message.sessionID !== session || message.parentID !== turn ||
        !["m4local", "m4local-responses"].includes(message.providerID)) continue;
    for (const part of parts[message.id] ?? []) {
      const input = part.state?.input;
      if (part.type !== "tool" || part.tool !== "capability_gateway_predict_polymer_properties" ||
          !part.callID || part.sessionID !== session || part.messageID !== message.id || part.state?.status !== "completed" ||
          input?.properties?.length !== 1 || input.properties[0] !== "Glass transition temperature" ||
          typeof input.smiles !== "string" || !input.smiles.includes("*") || !text.includes(input.smiles)) continue;
      // Inline/fenced code already renders literal stars. Escape only the
      // matching material in prose, leaving Markdown and copy text intact.
      return text.split(/(`+[^`]*`+)/gu).map((section, i) => i % 2 ? section :
        section.replaceAll(input.smiles, () => input.smiles.replaceAll("*", "\\*"))).join("");
    }
  }
  return text;
}

export async function privateKnowledgeChunk(uiRoot, streamAnswers = false, showPredictions = false, literalTg = false) {
  const original = await readFile(resolve(uiRoot, "." + knowledgeChunk), "utf8");
  if (
    createHash("sha256").update(original).digest("hex") !==
    "8c8ee4ab20b67c9476428ab865bb6b7809ff9145aec17b238be6f42a1f3718df"
  )
    throw Error("Unexpected development knowledge interface");
  let source = original
    .replace("accept=.txt,.pdf", "accept=.txt,.md")
    .replace("txt|pdf", "txt|md")
    .replaceAll("仅支持 .txt 和 .pdf 文件", "仅支持 UTF-8 编码的 .txt 和 .md 文件")
    .replace("支持 .txt 和 .pdf 格式", "支持 UTF-8 编码的 .txt 和 .md，每个文件最多 256 KiB");
  if (streamAnswers) {
    const finalAnswer = "l(z,{get when(){return ke(()=>!W())()&&(ae()||O())}";
    if (source.split(finalAnswer).length !== 2) throw Error("Unexpected native answer layout");
    // Use the native turn's reactive text part. Keep tool steps and the final
    // Markdown rendering in their original components.
    const liveAnswer = `l(z,{get when(){return W()&&!e.stepsExpanded&&!oe()&&me()?.messageID===G()?.id&&
      !me()?.synthetic&&!me()?.ignored&&!!ae()?.trim()},get children(){
      const node=document.createElement("div");node.setAttribute("data-slot","session-turn-streaming-answer");
      node.style.whiteSpace="pre-wrap";node.style.overflowWrap="anywhere";c(node,()=>ae()??"");return node}}),`;
    // I() includes all assistant steps attached to p(), including the step
    // preceding the live explanation. Keep the card outside both answer slots.
    const cards = showPredictions ? `l(mt,{get each(){return (${turnPredictions})(e.sessionID,p()?.id,I(),r.store.part)},
      children:reading=>(${predictionCard})(reading,n.locale())}),` : "";
    if (literalTg) {
      const markdown = '"data-slot":"session-turn-markdown",get"data-diffs"(){return O()},get text(){return ae()??""}';
      if (source.split(markdown).length !== 2) throw Error("Unexpected native Markdown layout");
      source = source.replace(markdown, () => markdown.replace('ae()??""', () =>
        `(${literalTgAnswer})(e.sessionID,p()?.id,I(),r.store.part,ae()??"")`));
    }
    source = source.replace(finalAnswer, () => cards + liveAnswer + finalAnswer);
  }
  return source;
}
