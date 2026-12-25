import type { AuthSession } from "./session";

// Ordinary builds keep their existing shared/private selection. A dedicated
// 9001 build must never fall through to the shared assistant, even on rollback.
export const dedicatedWorkspaceBuild = () => import.meta.env.VITE_DEV9001_WORKSPACE !== undefined ||
  import.meta.env.VITE_DEV9001_HTTP !== undefined;

export function privateWorkspaceEnabled() {
  if (import.meta.env.VITE_OPENSCIENCE_PER_USER !== "true") return false;
  if (!dedicatedWorkspaceBuild()) return true;
  if (import.meta.env.VITE_DEV9001_WORKSPACE !== "isolated" ||
      import.meta.env.VITE_DEV9001_PARENT_ORIGIN !== window.location.origin) return false;
  try {
    const parent = window.location;
    // The publication script pins the IP. Do not infer HTTP mode from a URL
    // or follow an alternate path supplied by an iframe or a ticket.
    const mode = import.meta.env.VITE_DEV9001_HTTP ?? "0";
    if (mode === "1") {
      return parent.protocol === "http:" && parent.port === "9001" &&
        /^\d+\.\d+\.\d+\.\d+$/.test(parent.hostname) &&
        import.meta.env.VITE_OPENSCIENCE_ROUTER_URL === parent.origin + "/";
    }
    if (mode !== "0") return false;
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
