// Public prompts used by both schedulers. Alternating enrolled owners submit together.
const short = "What colour is snow? Give a short answer.";
const measurements = Array.from({length: 16}, (_, i) =>
  `Reading ${i + 1}: the beaker held ${190 + i} ml of fresh water at ${4 + i % 4} degrees Celsius. An ice cube remained partly above the surface.`).join("\n");
const long = `A teacher collected these classroom observations. Each reading used a fresh beaker and a fresh ice cube.\n${measurements}\nExplain to the class why ordinary freshwater ice floats in liquid water. In three complete sentences, describe the density difference, the open structure of ice crystals, and how hydrogen bonds hold that structure. Use plain prose.`;

export function modelWorkload(tag, pattern) {
  if (!/^[a-t]$/.test(tag) || !["short", "mixed"].includes(pattern)) throw Error("Unexpected model workload");
  const extended = pattern === "mixed" && (tag.charCodeAt(0) - 97) % 2 === 1;
  return {kind: extended ? "ice" : "snow", question: extended ? long : short,
    readablePattern: extended ? /\b(?:density|less dense)\b/i.source : /\bwhite\b/i.source};
}

export function expectedFact(kind, text) {
  if (kind === "snow") return /\bwhite\b/i.test(text) && !/[{}]|<\/?tool|\b(?:not|cannot|unable|unknown|green)\b/i.test(text);
  if (kind !== "ice") throw Error("Unexpected model question");
  return /\bice\b/i.test(text) && /\b(?:less dense|lower density|density.{0,30}lower)\b/i.test(text) &&
    /hydrogen\s+bond/i.test(text) && /open|lattice|spac(?:e|ed)|hexagonal/i.test(text) &&
    text.trim().split(/\s+/).length >= 30 && (text.match(/[.!?](?:\s|$)/g) ?? []).length === 3;
}
