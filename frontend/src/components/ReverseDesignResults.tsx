import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import {
  Atom,
  BookOpen,
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Copy,
  SearchX,
  TriangleAlert
} from "lucide-react";
import { usePopoverMenu } from "../hooks/usePopoverMenu";
import type {
  KnowledgeNavigationRequest,
  ReverseDesignTgCandidate,
  ReverseDesignTgJobStatusResponse,
  ReverseDesignTgRequest,
  ReverseDesignTgResponse
} from "../types";
import { withDisplayMinus } from "./homopolymer-prediction/predictionFormat";
import { StructureSvg } from "./StructureSvg";

type ReverseDesignResultsProps = {
  data: ReverseDesignTgResponse | null;
  error: string | null;
  isLoading?: boolean;
  job?: ReverseDesignTgJobStatusResponse | null;
  submittedRequest: ReverseDesignTgRequest | null;
  onOpenKnowledge: (request: KnowledgeNavigationRequest) => void;
  page?: number;
  onPageChange?: (page: number) => void;
  /** Shown as a 重试 button on the failure notice. */
  onRetry?: () => void;
};

export const RESULTS_PAGE_SIZE = 5;
/** Room a three-item menu needs below its trigger before it opens upwards instead. */
const MENU_ROOM = 176;

function formatInteger(value: number | null | undefined) {
  return value == null ? "0" : value.toLocaleString();
}

async function writeClipboard(value: string) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(value);
    return;
  }
  const field = document.createElement("textarea");
  field.value = value;
  field.style.position = "fixed";
  field.style.opacity = "0";
  document.body.appendChild(field);
  field.select();
  const copied = typeof document.execCommand === "function" && document.execCommand("copy");
  field.remove();
  if (!copied) throw new Error("copy failed");
}

/** Small copy control beside a value; the icon turns into a check for a moment, and the result is announced. */
function CopyValueButton({ value, label }: { value: string; label: string }) {
  const [state, setState] = useState<"idle" | "copied" | "failed">("idle");
  const timerRef = useRef<number | null>(null);
  useEffect(() => () => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
  }, []);

  async function copy() {
    let copied = true;
    try {
      await writeClipboard(value);
    } catch {
      copied = false;
    }
    setState(copied ? "copied" : "failed");
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => {
      timerRef.current = null;
      setState("idle");
    }, 1400);
  }

  const notice = state === "copied" ? `已复制${label}` : state === "failed" ? "复制失败，请手动选择文字" : "";
  return (
    <>
      <button
        type="button"
        className={`np-tg-copy${state === "idle" ? "" : ` is-${state}`}`}
        aria-label={`复制${label}`}
        title={notice || `复制${label}`}
        onClick={() => void copy()}
      >
        {state === "copied" ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
      </button>
      <span className="np-sw-visually-hidden" role="status">{notice}</span>
    </>
  );
}

/** A labelled identifier (SMILES or name) with its copy button. */
function IdentifierRow({ term, value, empty, copyLabel, mono = false }: {
  term: string;
  value: string;
  empty: string;
  copyLabel: string;
  mono?: boolean;
}) {
  return (
    <div className="np-tg-id">
      <dt>{term}</dt>
      <dd>
        {value ? (mono ? <code>{value}</code> : <span>{value}</span>) : <span className="is-empty">{empty}</span>}
        {value ? <CopyValueButton value={value} label={copyLabel} /> : null}
      </dd>
    </div>
  );
}

/** One decimal with a typographic minus; differences carry an explicit plus. */
function formatTemperature(value: number, signed = false) {
  const rounded = Number(value.toFixed(1));
  if (rounded === 0) return "0.0";
  const text = rounded.toFixed(1);
  return withDisplayMinus(signed && rounded > 0 ? `+${text}` : text);
}

export function ResultPagination({
  page,
  totalPages,
  start,
  end,
  total,
  onChange
}: {
  page: number;
  totalPages: number;
  start: number;
  end: number;
  total: number;
  onChange: (page: number) => void;
}) {
  if (total <= RESULTS_PAGE_SIZE) return null;
  return (
    <nav className="np-tg-pager" aria-label="候选结果分页">
      <span className="np-tg-pager__range">{`${start + 1}–${end} / ${total}`}</span>
      <button type="button" className="np-tg-pager__step" onClick={() => onChange(page - 1)} disabled={page <= 1} aria-label="上一页">
        <ChevronLeft aria-hidden="true" />
      </button>
      <span className="np-tg-pager__page" aria-current="page">{`${page} / ${totalPages}`}</span>
      <button type="button" className="np-tg-pager__step" onClick={() => onChange(page + 1)} disabled={page >= totalPages} aria-label="下一页">
        <ChevronRight aria-hidden="true" />
      </button>
    </nav>
  );
}

function KnowledgeMenu({
  monomerA,
  monomerB,
  onOpen
}: {
  monomerA: string;
  monomerB: string;
  onOpen: (terms: string[]) => void;
}) {
  const menu = usePopoverMenu();
  const [upwards, setUpwards] = useState(false);
  const items = [
    { id: "a", label: "单体 A", hint: monomerA || "暂无单体 A 名称", terms: [monomerA] },
    { id: "b", label: "单体 B", hint: monomerB || "暂无单体 B 名称", terms: [monomerB] },
    { id: "ab", label: "A + B", hint: "两个单体一起检索", terms: [monomerA, monomerB] }
  ];

  // Candidates sit in a scrolling list; near its lower edge the menu opens upwards so it is not cut off.
  useLayoutEffect(() => {
    if (!menu.open) return;
    const root = menu.rootRef.current;
    const scroller = root?.closest(".np-hp-results__body");
    if (!root || !scroller) return;
    const room = scroller.getBoundingClientRect().bottom - root.getBoundingClientRect().bottom;
    setUpwards(room < MENU_ROOM);
  }, [menu.open, menu.rootRef]);

  return (
    <div ref={menu.rootRef} className="np-tg-knowledge">
      <button
        {...menu.triggerProps}
        type="button"
        className="np-tg-action np-hp-trigger"
        disabled={!monomerA && !monomerB}
      >
        <BookOpen aria-hidden="true" />
        <span>知识检索</span>
        <ChevronDown className="np-hp-trigger__chevron" aria-hidden="true" />
      </button>
      {menu.open ? (
        <div {...menu.menuProps} className={`np-pop is-end${upwards ? " is-up" : ""}`} aria-label="检索单体知识">
          {items.map((item) => {
            const terms = item.terms.filter(Boolean);
            return (
              <button
                key={item.id}
                type="button"
                role="menuitem"
                tabIndex={-1}
                className="np-pop__item"
                aria-label={item.label}
                title={item.hint}
                disabled={terms.length === 0}
                onClick={() => {
                  menu.close();
                  onOpen(terms);
                }}
              >
                <span className="np-pop__text">
                  <b>{item.label}</b>
                  <small>{item.hint}</small>
                </span>
              </button>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

function CandidateCard({
  candidate,
  targetTg,
  onOpenKnowledge
}: {
  candidate: ReverseDesignTgCandidate;
  targetTg: number | null;
  onOpenKnowledge: (request: KnowledgeNavigationRequest) => void;
}) {
  const titleId = useId();
  const displaySmiles = candidate.canonical_polym || candidate.polymer_smiles;
  const monomerA = candidate.monomer_a_iupac?.trim() || candidate.monomer_a_smiles.trim();
  const monomerB = candidate.monomer_b_iupac?.trim() || candidate.monomer_b_smiles.trim();
  const similarity = Math.min(1, Math.max(0, candidate.similarity_score));
  // The service reports |Tg − target|; the sign comes from the submitted target so above and below read apart.
  const difference = targetTg === null ? candidate.tg_difference : candidate.tg_value - targetTg;
  // Above or below the target, judged on the shown (rounded) value; without a target the size has no direction.
  const shownDifference = Number(difference.toFixed(1));
  const direction = targetTg === null || shownDifference === 0 ? "" : shownDifference > 0 ? " is-up" : " is-down";
  const monomerPreview = [monomerA, monomerB].filter(Boolean).join(" + ");

  function openKnowledge(terms: string[]) {
    if (terms.length === 0) return;
    onOpenKnowledge({
      query: terms.join("；"),
      groups: terms.map((term) => ({ terms: [term] }))
    });
  }

  return (
    <article className="np-tg-candidate" aria-labelledby={titleId}>
      <header className="np-tg-candidate__head">
        <span className="np-tg-candidate__rank">{`#${candidate.rank}`}</span>
        <h3 id={titleId} className="np-tg-candidate__id">{`PI ${candidate.pi_id}`}</h3>
        <KnowledgeMenu monomerA={monomerA} monomerB={monomerB} onOpen={openKnowledge} />
      </header>

      <div className="np-tg-candidate__body">
        <div className="np-tg-candidate__structure">
          {candidate.structure_svg ? (
            <StructureSvg svg={candidate.structure_svg} alt={`PI ${candidate.pi_id} 的重复单元结构`} transparentBackground cropToDrawingHeight />
          ) : (
            <span className="np-tg-candidate__no-figure">暂无结构图</span>
          )}
        </div>
        <dl className="np-tg-candidate__metrics">
          <div className="is-tg">
            <dt>Tg</dt>
            <dd>{formatTemperature(candidate.tg_value)}<small>{candidate.tg_unit}</small></dd>
          </div>
          <div className="is-difference">
            <dt>与目标差</dt>
            <dd>
              <span className={`np-tg-delta${direction}`}>{formatTemperature(difference, targetTg !== null)}</span>
              <small>°C</small>
            </dd>
          </div>
          <div className="is-similarity">
            <dt>相似度</dt>
            <dd>{candidate.similarity_score.toFixed(3)}</dd>
            <span className="np-tg-meter" aria-hidden="true"><i style={{ width: `${similarity * 100}%` }} /></span>
          </div>
        </dl>
      </div>

      {/* The polymer SMILES is part of the candidate itself, so it stays in view; only the monomers fold away. */}
      <dl className="np-tg-ids np-tg-candidate__smiles">
        <IdentifierRow term="聚合物 SMILES" value={displaySmiles} empty="暂无数据" copyLabel="聚合物 SMILES" mono />
      </dl>

      <details className="np-tg-candidate__details">
        {/* Built like the 知识检索 trigger (icon, label, chevron) so the entry's two controls read as a pair. */}
        <summary>
          <Atom className="np-tg-fold__icon" aria-hidden="true" />
          <span className="np-tg-fold__label">单体信息</span>
          {/* Collapsed, the row already names both monomers, so a glance tells candidates apart. */}
          {monomerPreview ? <span className="np-tg-fold__preview">{monomerPreview}</span> : null}
          <ChevronDown className="np-tg-fold__chevron" aria-hidden="true" />
        </summary>
        <div className="np-tg-candidate__monomers">
          {([
            ["单体 A", candidate.monomer_a_structure_svg, candidate.monomer_a_smiles, candidate.monomer_a_iupac],
            ["单体 B", candidate.monomer_b_structure_svg, candidate.monomer_b_smiles, candidate.monomer_b_iupac]
          ] as const).map(([label, svg, smiles, iupac]) => (
            <section key={label} className="np-tg-monomer" aria-label={label}>
              <span className="np-tg-monomer__label" aria-hidden="true">{label}</span>
              {svg ? <StructureSvg svg={svg} alt={`PI ${candidate.pi_id} 的${label}结构`} transparentBackground /> : null}
              <dl className="np-tg-ids">
                <IdentifierRow term="SMILES" value={smiles.trim()} empty="暂无数据" copyLabel={`${label} SMILES`} mono />
                <IdentifierRow term="IUPAC 名称" value={iupac?.trim() ?? ""} empty="暂无名称" copyLabel={`${label} IUPAC 名称`} />
              </dl>
            </section>
          ))}
        </div>
      </details>
    </article>
  );
}

export function ReverseDesignResults({
  data,
  error,
  isLoading = false,
  job,
  submittedRequest,
  onOpenKnowledge,
  page,
  onPageChange,
  onRetry
}: ReverseDesignResultsProps) {
  const [internalPage, setInternalPage] = useState(1);
  const activePage = page ?? internalPage;
  const changePage = onPageChange ?? setInternalPage;
  const total = data?.results.length ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / RESULTS_PAGE_SIZE));
  const currentPage = Math.min(activePage, totalPages);
  const start = (currentPage - 1) * RESULTS_PAGE_SIZE;
  const end = Math.min(start + RESULTS_PAGE_SIZE, total);
  const results = data?.results.slice(start, end) ?? [];
  const targetTg = submittedRequest?.target_tg ?? data?.target_tg ?? null;

  useEffect(() => {
    if (page === undefined) setInternalPage(1);
  }, [data, page]);

  if (error) {
    return (
      <div className="np-hp-alert" role="alert">
        <TriangleAlert aria-hidden="true" />
        <div>
          <strong>Tg 搜索失败</strong>
          <p>{error}</p>
        </div>
        {onRetry ? <button type="button" className="np-hp-button" onClick={onRetry}>重试</button> : null}
      </div>
    );
  }

  if (isLoading) {
    return (
      <div className="np-tg-progress">
        <strong>正在搜索候选</strong>
        <span className="np-tg-progress__bar" role="progressbar" aria-label="搜索进度" aria-valuetext="进行中" />
        <p className="np-tg-progress__message" role="status">
          {job?.message || "正在按 Tg 距离和结构相似度扫描 PI 数据库…"}
        </p>
        {/* Outside the status region: the counts change on every poll and would be read out each time. */}
        <p className="np-tg-progress__counts">
          已扫描<b>{formatInteger(job?.scanned_rows)}</b>条 · 已命中<b>{formatInteger(job?.matched_count)}</b>个
        </p>
      </div>
    );
  }

  if (!data) {
    return (
      <div className="np-tg-idle">
        <strong>候选会显示在这里</strong>
        {/* The canvas sits to the left of the panel side by side, and above it when stacked; the CSS shows
            the sentence that matches the layout (the other is display: none, so it is never read twice).
            Each clause is kept whole, so a line only breaks at a comma. */}
        <p className="np-tg-idle__wide">
          <span>请在左侧画板画好参考结构，</span>
          <span>确认上方的搜索条件后，点击“运行搜索”。</span>
        </p>
        <p className="np-tg-idle__stacked">
          <span>请在上方画板画好参考结构，</span>
          <span>确认搜索条件后，点击下方的“运行搜索”。</span>
        </p>
      </div>
    );
  }

  if (data.total === 0 || data.results.length === 0) {
    return (
      <div className="np-tg-none">
        <SearchX aria-hidden="true" />
        <div>
          <strong>没有找到候选</strong>
          <p>可以降低相似度阈值、扩大候选数量，或调整参考结构后再搜索。</p>
        </div>
      </div>
    );
  }

  return (
    <div className="np-tg-found">
      <dl className="np-tg-stats is-summary" aria-label="本次搜索摘要">
        <div><dt>目标 Tg</dt><dd>{formatTemperature(targetTg ?? data.target_tg)}<small>°C</small></dd></div>
        <div><dt>相似度阈值</dt><dd>{submittedRequest ? submittedRequest.similarity_threshold.toFixed(2) : "—"}</dd></div>
        <div><dt>已扫描</dt><dd>{formatInteger(job?.scanned_rows)}</dd></div>
        <div><dt>候选池</dt><dd>{data.candidate_pool_size.toLocaleString()}</dd></div>
      </dl>
      <ol className="np-tg-candidates" aria-label="候选列表">
        {results.map((candidate) => (
          <li key={candidate.pi_id}>
            <CandidateCard candidate={candidate} targetTg={targetTg} onOpenKnowledge={onOpenKnowledge} />
          </li>
        ))}
      </ol>
      <ResultPagination
        page={currentPage}
        totalPages={totalPages}
        start={start}
        end={end}
        total={total}
        onChange={(nextPage) => changePage(Math.min(Math.max(1, nextPage), totalPages))}
      />
      <p className="np-hp-footnote">候选来自 PI 数据库，按与目标 Tg 的差距从小到大排列，差距相同时相似度高的在前；只列出相似度不低于阈值的结构。</p>
    </div>
  );
}
