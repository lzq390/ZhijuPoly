import { useCallback, useEffect, useRef, useState } from "react";
import { cancelQueuedPrediction, predictionQueueStatus, predictSmiles } from "../services/api";
import { randomId } from "../auth/randomId";
import type { PredictRequest, PredictResponse } from "../types";

type PredictState = {
  isLoading: boolean;
  error: string | null;
  data: PredictResponse | null;
};

function localPredictionError(error: unknown) {
  if (!(error instanceof Error) || !error.message.trim()) {
    return "性质预测失败，请稍后重试。";
  }
  if (
    error instanceof TypeError ||
    /^Request (?:validation )?failed with status \d+$/.test(error.message)
  ) {
    return "性质预测请求失败，请检查网络或稍后重试。";
  }
  return error.message;
}

export function usePredict() {
  const [state, setState] = useState<PredictState>({
    isLoading: false,
    error: null,
    data: null
  });
  const abortRef = useRef<AbortController | null>(null);
  const requestRevisionRef = useRef(0);
  const currentId = useRef("");
  const [position, setPosition] = useState<number | null>(null);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [cancelled, setCancelled] = useState(false);

  useEffect(() => {
    return () => {
      requestRevisionRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, []);

  const submit = useCallback(async (request: PredictRequest) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    const revision = requestRevisionRef.current + 1;
    requestRevisionRef.current = revision;
    abortRef.current = controller;
    const requestId = currentId.current = randomId();
    setCancelled(false);
    setPosition(null);
    setCancelError(null);
    const live = () => abortRef.current === controller && !controller.signal.aborted;
    const poll = async () => {
      try {
        const status = await predictionQueueStatus(requestId, controller.signal);
        if (!live()) return;
        setPosition(status.state === "queued" ? status.position : null);
        if (status.state === "disabled" || status.state === "running") return;
      } catch {
        if (!live()) return;
      }
      timer = window.setTimeout(poll, 750);
    };
    let timer = window.setTimeout(poll, 500);

    setState({
      isLoading: true,
      error: null,
      data: null
    });

    try {
      const data = await predictSmiles(request, controller.signal, requestId);
      if (controller.signal.aborted || requestRevisionRef.current !== revision) {
        return data;
      }
      setState({
        isLoading: false,
        error: null,
        data
      });
      return data;
    } catch (error) {
      if (controller.signal.aborted || requestRevisionRef.current !== revision) {
        throw error;
      }
      setState({
        isLoading: false,
        error: localPredictionError(error),
        data: null
      });
      throw error;
    } finally {
      window.clearTimeout(timer);
      if (abortRef.current === controller) {
        setPosition(null);
        setCancelError(null);
        abortRef.current = null;
      }
    }
  }, []);

  const cancelWaiting = useCallback(async () => {
    const controller = abortRef.current;
    if (!controller) return;
    const revision = requestRevisionRef.current;
    try {
      await cancelQueuedPrediction(currentId.current, controller.signal);
      if (requestRevisionRef.current === revision) setCancelled(true);
    } catch (error) {
      if (abortRef.current === controller) setCancelError(localPredictionError(error));
    }
  }, []);

  return {
    ...state,
    position,
    cancelled,
    cancelWaiting,
    cancelError,
    submit
  };
}
