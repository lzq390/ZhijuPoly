import { Fragment, type ReactNode } from "react";

const LATEX_SYMBOLS: Record<string, string> = {
  alpha: "α",
  beta: "β",
  gamma: "γ",
  Delta: "Δ",
  delta: "δ",
  degree: "°",
  circ: "°",
  cdot: "·",
  times: "×",
  pm: "±",
  le: "≤",
  ge: "≥",
  approx: "≈",
  sim: "∼",
  to: "→",
  rightarrow: "→"
};

const LATEX_TEXT_COMMANDS = ["\\mathrm{", "\\text{", "\\operatorname{", "\\ce{"];

function matchingBrace(value: string, openIndex: number): number {
  let depth = 0;
  for (let index = openIndex; index < value.length; index += 1) {
    if (value[index] === "{") depth += 1;
    if (value[index] === "}") {
      depth -= 1;
      if (depth === 0) return index;
    }
  }
  return -1;
}

function unwrapLatexText(value: string, depth = 0): string {
  if (depth >= 16) return value;
  let result = "";
  let index = 0;
  while (index < value.length) {
    const command = LATEX_TEXT_COMMANDS.find((candidate) => value.startsWith(candidate, index));
    if (!command) {
      result += value[index];
      index += 1;
      continue;
    }
    const openIndex = index + command.length - 1;
    const closeIndex = matchingBrace(value, openIndex);
    if (closeIndex < 0) {
      result += value.slice(index + 1, openIndex);
      index = openIndex + 1;
      continue;
    }
    result += unwrapLatexText(value.slice(openIndex + 1, closeIndex), depth + 1);
    index = closeIndex + 1;
  }
  return result;
}

function normalizeLatex(value: string): string {
  let normalized = value.trim();
  for (let pass = 0; pass < 3; pass += 1) {
    normalized = normalized
      .replace(/\\frac\{([^{}]+)\}\{([^{}]+)\}/g, "($1)/($2)")
      .replace(/\\sqrt\{([^{}]+)\}/g, "√($1)");
  }
  normalized = unwrapLatexText(normalized)
    .replace(/\\(?:left|right)\b/g, "")
    .replace(/\\([A-Za-z]+)(?![A-Za-z])/g, (_match, command: string) => LATEX_SYMBOLS[command] ?? command)
    .replace(/\\[,;:!]/g, " ")
    .replace(/\\([%_#&{}])/g, "$1")
    .replace(/~/g, " ")
    .replace(/\s+/g, " ");
  return normalized.trim();
}

type FormulaPart = { kind: "text" | "sub" | "sup"; value: string };

function formulaParts(source: string): FormulaPart[] {
  const value = normalizeLatex(source);
  const parts: FormulaPart[] = [];
  let text = "";
  const flushText = () => {
    if (!text) return;
    parts.push({ kind: "text", value: text });
    text = "";
  };
  for (let index = 0; index < value.length; index += 1) {
    const character = value[index];
    if (character !== "_" && character !== "^") {
      if (character !== "{" && character !== "}") text += character;
      continue;
    }
    const kind = character === "_" ? "sub" : "sup";
    const nextIndex = index + 1;
    if (nextIndex >= value.length) {
      text += character;
      continue;
    }
    flushText();
    if (value[nextIndex] === "{") {
      const closeIndex = matchingBrace(value, nextIndex);
      if (closeIndex >= 0) {
        parts.push({ kind, value: normalizeLatex(value.slice(nextIndex + 1, closeIndex)) });
        index = closeIndex;
        continue;
      }
    }
    parts.push({ kind, value: value[nextIndex] });
    index = nextIndex;
  }
  flushText();
  return parts;
}

function FormulaText({ source }: { source: string }) {
  return formulaParts(source).map((part, index) => {
    if (part.kind === "sub") return <sub key={index}>{part.value}</sub>;
    if (part.kind === "sup") return <sup key={index}>{part.value}</sup>;
    return <Fragment key={index}>{part.value}</Fragment>;
  });
}

function formulaLabel(source: string): string {
  return formulaParts(source).map((part) => {
    if (part.kind === "sub") return ` 下标 ${part.value}`;
    if (part.kind === "sup") return ` 上标 ${part.value}`;
    return part.value;
  }).join("");
}

function inlineMarkdown(text: string): ReactNode[] {
  const parts = text.split(/(`[^`]+`|\*\*[^*]+\*\*|\\\([^\n]*?\\\)|\$[^$\n]+\$)/g).filter(Boolean);
  return parts.map((part, index) => {
    if (part.startsWith("`") && part.endsWith("`")) {
      return <code key={index}>{part.slice(1, -1)}</code>;
    }
    if (part.startsWith("**") && part.endsWith("**")) {
      return <strong key={index}>{part.slice(2, -2)}</strong>;
    }
    const slashDelimited = part.startsWith("\\(") && part.endsWith("\\)");
    const dollarDelimited = part.startsWith("$") && part.endsWith("$");
    if (slashDelimited || dollarDelimited) {
      const source = part.slice(slashDelimited ? 2 : 1, slashDelimited ? -2 : -1);
      const looksLikeFormula = slashDelimited || /[\\_^=]|[A-Za-z]/.test(source);
      if (looksLikeFormula) {
        return <span className="tg-assistant-md-inline-math" key={index}><FormulaText source={source} /></span>;
      }
    }
    return <Fragment key={index}>{part}</Fragment>;
  });
}

function tableCells(line: string): string[] {
  let value = line.trim();
  if (value.startsWith("|")) value = value.slice(1);
  if (value.endsWith("|")) value = value.slice(0, -1);
  const cells: string[] = [];
  let cell = "";
  for (let index = 0; index < value.length; index += 1) {
    if (value[index] === "\\" && value[index + 1] === "|") {
      cell += "|";
      index += 1;
    } else if (value[index] === "|") {
      cells.push(cell.trim());
      cell = "";
    } else {
      cell += value[index];
    }
  }
  cells.push(cell.trim());
  return cells;
}

function tableDivider(line: string): boolean {
  const cells = tableCells(line);
  return cells.length >= 2 && cells.every((cell) => /^:?-{3,}:?$/.test(cell));
}

function tableAlignment(divider: string): "left" | "center" | "right" {
  if (divider.startsWith(":") && divider.endsWith(":")) return "center";
  if (divider.endsWith(":")) return "right";
  return "left";
}

function MarkdownHeading({ level, children }: { level: number; children: ReactNode }) {
  if (level === 1) return <h3 className="tg-assistant-md-heading">{children}</h3>;
  if (level === 2) return <h4 className="tg-assistant-md-heading">{children}</h4>;
  return <h5 className="tg-assistant-md-heading">{children}</h5>;
}

export function SafeMarkdown({ content }: { content: string }) {
  const lines = content.split("\n");
  const nodes: ReactNode[] = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    const trimmed = line.trim();
    if (trimmed.startsWith("```")) {
      const startIndex = index;
      const code: string[] = [];
      index += 1;
      while (index < lines.length && !lines[index].trim().startsWith("```")) {
        code.push(lines[index]);
        index += 1;
      }
      if (index < lines.length) index += 1;
      nodes.push(<pre key={`code-${startIndex}`}><code>{code.join("\n")}</code></pre>);
      continue;
    }

    const sameLineMath = /^\\\[(.*)\\\]$/.exec(trimmed) ?? /^\$\$(.*)\$\$$/.exec(trimmed);
    const mathFence = trimmed === "\\[" ? "\\]" : trimmed === "$$" ? "$$" : null;
    if (sameLineMath || mathFence) {
      const startIndex = index;
      const formula: string[] = sameLineMath ? [sameLineMath[1]] : [];
      index += 1;
      if (mathFence) {
        while (index < lines.length && lines[index].trim() !== mathFence) {
          formula.push(lines[index].trim());
          index += 1;
        }
        if (index < lines.length) index += 1;
      }
      const source = formula.join(" ").trim();
      nodes.push(
        <div className="tg-assistant-md-equation" role="math" aria-label={`公式：${formulaLabel(source)}`} tabIndex={0} key={`math-${startIndex}`}>
          <FormulaText source={source} />
        </div>
      );
      continue;
    }

    if (index + 1 < lines.length && line.includes("|") && tableDivider(lines[index + 1])) {
      const startIndex = index;
      const headers = tableCells(line);
      const dividers = tableCells(lines[index + 1]);
      const alignments = headers.map((_header, cellIndex) => tableAlignment(dividers[cellIndex] ?? "---"));
      const rows: string[][] = [];
      index += 2;
      while (index < lines.length && lines[index].trim() && lines[index].includes("|")) {
        const cells = tableCells(lines[index]);
        if (cells.length < 2) break;
        rows.push(cells);
        index += 1;
      }
      nodes.push(
        <div
          className="tg-assistant-md-table-wrap"
          role="region"
          aria-label={`数据表：${headers.join("、")}`}
          tabIndex={0}
          key={`table-${startIndex}`}
        >
          <table>
            <thead>
              <tr>{headers.map((header, cellIndex) => (
                <th className={`is-${alignments[cellIndex]}`} scope="col" key={cellIndex}>{inlineMarkdown(header)}</th>
              ))}</tr>
            </thead>
            <tbody>{rows.map((row, rowIndex) => (
              <tr key={rowIndex}>{headers.map((_header, cellIndex) => (
                <td className={`is-${alignments[cellIndex]}`} key={cellIndex}>{inlineMarkdown(row[cellIndex] ?? "")}</td>
              ))}</tr>
            ))}</tbody>
          </table>
        </div>
      );
      continue;
    }

    const heading = /^(#{1,3})\s+(.+)$/.exec(line);
    if (heading) {
      nodes.push(<MarkdownHeading level={heading[1].length} key={index}>{inlineMarkdown(heading[2])}</MarkdownHeading>);
      index += 1;
      continue;
    }
    const bullet = /^\s*[-*]\s+(.+)$/.exec(line);
    const numbered = /^\s*(\d+)\.\s+(.+)$/.exec(line);
    if (bullet) {
      nodes.push(<div className="tg-assistant-md-list" key={index}>• <span>{inlineMarkdown(bullet[1])}</span></div>);
    } else if (numbered) {
      nodes.push(<div className="tg-assistant-md-list" key={index}>{numbered[1]}. <span>{inlineMarkdown(numbered[2])}</span></div>);
    } else if (line.trim()) {
      nodes.push(<p key={index}>{inlineMarkdown(line)}</p>);
    } else {
      nodes.push(<span className="tg-assistant-md-space" key={index} />);
    }
    index += 1;
  }
  return <div className="tg-assistant-markdown">{nodes}</div>;
}
