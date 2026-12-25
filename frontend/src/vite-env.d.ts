/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_STRUCTURE_EDITOR_ENGINE?: "react" | "iframe";
  readonly VITE_DEV_GPU_SESSION_CONTROL?: string;
  readonly VITE_AGENT_WORKSPACE_URL?: string;
  readonly VITE_DEV9001_WORKSPACE?: "isolated" | "closed";
  readonly VITE_DEV9001_PARENT_ORIGIN?: string;
  readonly VITE_DEV9001_HTTP?: string;
  readonly VITE_OPENSCIENCE_PER_USER?: string;
  readonly VITE_OPENSCIENCE_REUSE_FRAME?: string;
  readonly VITE_OPENSCIENCE_LOGIN_PRELOAD_TRIAL?: string;
  readonly VITE_OPENSCIENCE_EARLY_ENTRY_CHECK_TRIAL?: string;
  readonly VITE_OPENSCIENCE_WAIT_AT_LOGIN?: string;
  readonly VITE_OPENSCIENCE_ROUTER_URL?: string;
  readonly VITE_SUBSCRIPTION_ENABLED?: string;
  readonly VITE_REGISTRATION_ENABLED?: string;
  readonly VITE_SERVER_MONITORING_ENABLED?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
