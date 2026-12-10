// A failed history read and a running generation are separate observations.
export function modelVerdict(history, post) {
  if (history.history_http !== 200) return "history_unverified";
  if (history.valid_answer) return "verified_answer";
  if (history.error_category) return history.error_category;
  if (post.http && post.http !== 200) return "http_" + post.http;
  if (history.completed) return history.finish === "length" ? "truncated_answer" : "unexpected_answer";
  return "no_terminal_reply_at_deadline";
}

export function mayAbortSyntheticTurn(verdict, post, workspace, now, deadline) {
  return (
    now >= deadline &&
    !post.http &&
    ["history_unverified", "no_terminal_reply_at_deadline"].includes(verdict) &&
    ["busy", "retry"].includes(workspace?.type)
  );
}
