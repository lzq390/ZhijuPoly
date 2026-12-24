import type { AuthSession } from "./session";

// Ordinary builds keep their existing shared/private selection. A dedicated
// 9001 build must never fall through to the shared assistant, even on rollback.
export const dedicatedWorkspaceBuild = () => import.meta.env.VITE_DEV9001_WORKSPACE !== undefined;

export function privateWorkspaceEnabled() {
  if (import.meta.env.VITE_OPENSCIENCE_PER_USER !== "true") return false;
  if (!dedicatedWorkspaceBuild()) return true;
  if (import.meta.env.VITE_DEV9001_WORKSPACE !== "isolated" ||
      import.meta.env.VITE_DEV9001_PARENT_ORIGIN !== window.location.origin) return false;
  try {
    const parent = window.location;
    const agent = new URL(import.meta.env.VITE_OPENSCIENCE_ROUTER_URL ?? "");
    return parent.protocol === "https:" && parent.port === "9001" &&
      agent.protocol === "https:" && agent.port === "9001" && agent.href === agent.origin + "/" &&
      agent.hostname !== parent.hostname &&
      agent.hostname.slice(agent.hostname.indexOf(".")) === parent.hostname.slice(parent.hostname.indexOf("."));
  } catch {
    return false;
  }
}

// The session flag is only a preload hint. The authority checks the original
// login, membership and workspace binding again on every ticket and handoff.
export function workspaceAllowed(session: AuthSession) {
  return session.capabilities["openscience.use"] === true &&
    (!dedicatedWorkspaceBuild() || (privateWorkspaceEnabled() && session.authenticated &&
      !!session.user && !session.user.must_change_password && session.capabilities["openscience.private"] === true));
}
