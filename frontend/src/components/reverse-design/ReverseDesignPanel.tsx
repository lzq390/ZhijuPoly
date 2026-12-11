import { CornerDownLeft, ListOrdered, LoaderCircle, Search, SlidersHorizontal } from "lucide-react";
import { useId, useState, type FormEvent, type RefObject } from "react";
import type {
  KnowledgeNavigationRequest,
  ReverseDesignTgJobStatusResponse,
  ReverseDesignTgRequest,
  ReverseDesignTgResponse
} from "../../types";
import { ReverseDesignResults } from "../ReverseDesignResults";

const SHORTCUT_MODIFIER = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘" : "Ctrl";

type ReverseDesignPanelProps = {
  formRef: RefObject<HTMLFormElement | null>;
  firstFieldRef: RefObject<HTMLInputElement | null>;
  resultsHeadingRef: RefObject<HTMLHeadingElement | null>;
  request: ReverseDesignTgRequest;
  onRequestChange: (partial: Partial<ReverseDesignTgRequest>) => void;
  /** One line under the fields: SMILES sync, validation, or that the conditions changed since the last search. */
  status: string;
  statusIsError: boolean;
  parametersDirty: boolean;
  canSearch: boolean;
  /** Why the last 运行搜索 did not start (no structure, or it could not be submitted); shown under the button. */
  runHint: string | null;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
  loading: boolean;
  error: string | null;
  data: ReverseDesignTgResponse | null;
  job: ReverseDesignTgJobStatusResponse | null;
  submittedRequest: ReverseDesignTgRequest | null;
  page: number;
  onPageChange: (page: number) => void;
  onOpenKnowledge: (request: KnowledgeNavigationRequest) => void;
};

function numberValue(value: number) {
  return Number.isNaN(value) ? "" : value;
}

function parseNumber(value: string) {
  return value === "" ? Number.NaN : Number(value);
}

export function ReverseDesignPanel({
  formRef,
  firstFieldRef,
  resultsHeadingRef,
  request,
  onRequestChange,
  status,
  statusIsError,
  parametersDirty,
  canSearch,
  runHint,
  onSubmit,
  loading,
  error,
  data,
  job,
  submittedRequest,
  page,
  onPageChange,
  onOpenKnowledge
}: ReverseDesignPanelProps) {
  const conditionsId = useId();
  const statusId = useId();
  const targetHelpId = useId();
  const similarityHelpId = useId();
  const countHelpId = useId();
  const runHintId = useId();
  const resultsTitleId = useId();
  const [resultsScrolled, setResultsScrolled] = useState(false);
  const showResults = Boolean(data) && !loading && !error;
  // Each field marks itself, so the status line's reason has a place on the form.
  const targetInvalid = request.target_tg === null || !Number.isFinite(request.target_tg);
  const similarityInvalid = !Number.isFinite(request.similarity_threshold) ||
    request.similarity_threshold < 0 || request.similarity_threshold > 1;
  const countInvalid = !Number.isInteger(request.candidate_size) ||
    request.candidate_size < 1 || request.candidate_size > 200;

  return (
    <aside className={`np-hp-panel np-tg-panel${resultsScrolled ? " is-results-scrolled" : ""}`} aria-label="Tg 候选搜索">
      <form ref={formRef} id="np-tg-task" className="np-hp-task" noValidate onSubmit={onSubmit}>
        <section aria-labelledby={conditionsId}>
          <div className="np-hp-section-head">
            <span className="np-hp-glyph" aria-hidden="true"><SlidersHorizontal /></span>
            <h2 id={conditionsId} className="np-hp-label">搜索条件</h2>
            {parametersDirty ? <strong className="np-hp-badge is-caution">已修改</strong> : null}
          </div>
          <div className="np-tg-fields">
            <label className="np-tg-field">
              <span className="np-tg-field__label">目标 Tg</span>
              <span id={targetHelpId} className="np-tg-field__help" aria-hidden="true">希望候选接近的玻璃化转变温度。</span>
              <span className="np-tg-field__control">
                <input
                  ref={firstFieldRef}
                  type="number"
                  inputMode="decimal"
                  step="0.1"
                  aria-invalid={targetInvalid || undefined}
                  aria-describedby={`${targetHelpId} ${statusId}`}
                  value={request.target_tg ?? ""}
                  onChange={(event) => onRequestChange({
                    target_tg: event.currentTarget.value === "" ? null : Number(event.currentTarget.value)
                  })}
                />
                <small>°C</small>
              </span>
            </label>
            <label className="np-tg-field">
              <span className="np-tg-field__label">相似度阈值<small>0–1</small></span>
              <span id={similarityHelpId} className="np-tg-field__help" aria-hidden="true">只保留与参考结构相似度不低于这个值的候选。</span>
              <span className="np-tg-field__control">
                <input
                  type="number"
                  inputMode="decimal"
                  min="0"
                  max="1"
                  step="0.01"
                  aria-invalid={similarityInvalid || undefined}
                  aria-describedby={`${similarityHelpId} ${statusId}`}
                  value={numberValue(request.similarity_threshold)}
                  onChange={(event) => onRequestChange({ similarity_threshold: parseNumber(event.currentTarget.value) })}
                />
              </span>
            </label>
            <label className="np-tg-field">
              <span className="np-tg-field__label">候选数量<small>1–200</small></span>
              <span id={countHelpId} className="np-tg-field__help" aria-hidden="true">最多返回多少个候选，找够即停止搜索。</span>
              <span className="np-tg-field__control">
                <input
                  type="number"
                  inputMode="numeric"
                  min="1"
                  max="200"
                  step="1"
                  aria-invalid={countInvalid || undefined}
                  aria-describedby={`${countHelpId} ${statusId}`}
                  value={numberValue(request.candidate_size)}
                  onChange={(event) => onRequestChange({ candidate_size: parseNumber(event.currentTarget.value) })}
                />
              </span>
            </label>
          </div>
          <p id={statusId} className={`np-tg-status${statusIsError ? " is-error" : ""}`} role="status" aria-live="polite">
            {status}
          </p>
        </section>

        <div className="np-hp-run">
          <button
            type="submit"
            className="np-hp-primary"
            aria-busy={loading}
            disabled={!canSearch}
            aria-describedby={runHint ? runHintId : undefined}
            title="快捷键 Ctrl + Enter"
            aria-keyshortcuts="Control+Enter Meta+Enter"
          >
            {loading ? <LoaderCircle className="np-sw-spin" aria-hidden="true" /> : <Search aria-hidden="true" />}
            <span>{loading ? "搜索中" : "运行搜索"}</span>
            <span className="np-hp-primary__keys" aria-hidden="true">
              <kbd>{SHORTCUT_MODIFIER}</kbd>
              <kbd><CornerDownLeft /></kbd>
            </span>
          </button>
          {runHint ? (
            <p id={runHintId} className="np-hp-hint" role="alert">{runHint}</p>
          ) : null}
        </div>
      </form>

      <section
        className={`np-hp-results np-tg-results${resultsScrolled ? " is-scrolled" : ""}`}
        aria-labelledby={resultsTitleId}
        aria-busy={loading}
      >
        <div className="np-hp-results__head">
          <header className="np-hp-results__header">
            <h2 ref={resultsHeadingRef} id={resultsTitleId} tabIndex={-1}>
              <span className="np-hp-glyph" aria-hidden="true"><ListOrdered /></span>
              候选结果
              {showResults && data ? (
                <small className="np-hp-results__meta">
                  <span className="np-hp-badge is-accent">{data.total} 个候选</span>
                  <span>{data.query_time_ms.toFixed(1)} ms</span>
                </small>
              ) : null}
            </h2>
          </header>
        </div>

        <div className="np-hp-results__body" onScroll={(event) => setResultsScrolled(event.currentTarget.scrollTop > 2)}>
          {showResults && parametersDirty ? (
            <p className="np-hp-notice" role="status">搜索条件已变化；下列候选对应上次提交的条件。</p>
          ) : null}
          <ReverseDesignResults
            data={data}
            error={error}
            isLoading={loading}
            job={job}
            submittedRequest={submittedRequest}
            onOpenKnowledge={onOpenKnowledge}
            page={page}
            onPageChange={onPageChange}
            onRetry={() => formRef.current?.requestSubmit()}
          />
        </div>
      </section>
    </aside>
  );
}
