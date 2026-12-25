// Private gateway profile. Only the gateway and ingress credentials are mounted.
import {closeSync, constants, fstatSync, lstatSync, openSync, readFileSync, realpathSync} from "node:fs"

const paths = {
  OPENSCIENCE_M3_AUTH_SOCKET: "/run/dev9001/authority.sock",
  OPENSCIENCE_M3_GATEWAY_SOCKET: "/run/dev9001/assistant/gateway/gateway.sock",
  OPENSCIENCE_M3_INGRESS_KEY_FILE: "/run/dev9001/assistant/ingress.key",
  OPENSCIENCE_M3_GATEWAY_KEY_FILE: "/run/dev9001/gateway.key",
}

function domain(origin) {
  if (typeof origin !== "string" || origin.length > 256) return
  const host = origin.slice(8, -5)
  const labels = host.split(".")
  if (origin === "https://" + host + ":9001" && labels.length >= 3 &&
      labels.every(label => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label)) &&
      !/^\d+$/.test(labels.at(-1))) return labels.slice(1).join(".")
}

function key(path) {
  if (realpathSync(path) !== path) throw Error("Invalid private gateway identity")
  const fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK)
  try {
    const st = fstatSync(fd)
    if (!st.isFile() || st.uid !== process.getuid() || st.nlink !== 1 ||
        (st.mode & 0o7777) !== 0o600 || st.size > 257) throw Error("Invalid private gateway identity")
    const value = readFileSync(fd, "utf8").replace(/\n$/, "")
    if (!/^[a-zA-Z0-9_-]{32,256}$/.test(value)) throw Error("Invalid private gateway identity")
    return value
  } finally {
    closeSync(fd)
  }
}

export function gatewayRuntime() {
  const env = process.env
  const enabled = env.NEXPOLY_DEV9001_RUNTIME ?? "0"
  if (enabled === "0") return null
  const parent = env.OPENSCIENCE_DEV9001_PARENT_ORIGIN, agent = env.OPENSCIENCE_DEV9001_AGENT_ORIGIN
  const httpDev = env.OPENSCIENCE_DEV9001_HTTP ?? "0"
  if (enabled !== "1" || process.getuid() === 0 || !["0","1"].includes(httpDev) ||
      (httpDev === "1" ? parent !== "http://114.214.255.154:9001" || agent !== parent :
        !domain(parent) || parent === agent || domain(agent) !== domain(parent)) ||
      /\.(test|invalid|localhost):9001$/.test(parent) ||
      Object.entries(paths).some(([name, path]) => env[name] !== path) ||
      Object.keys(env).some(k => env[k] && /^(DEV9001_|OPENSCIENCE_|M3_|M4_|NEXPOLY_CAPACITY20_)/.test(k) &&
        !Object.hasOwn(paths, k) && !["OPENSCIENCE_DEV9001_HTTP","OPENSCIENCE_DEV9001_PARENT_ORIGIN","OPENSCIENCE_DEV9001_AGENT_ORIGIN"].includes(k)))
    throw Error("Invalid 9001 gateway profile")
  const interfaces = readFileSync("/proc/net/dev", "utf8").trim().split("\n").slice(2)
  const authority = paths.OPENSCIENCE_M3_AUTH_SOCKET
  const directory = "/run/dev9001/assistant/gateway"
  const st = lstatSync(directory)
  if (interfaces.length !== 1 || interfaces[0].split(":")[0].trim() !== "lo" ||
      realpathSync(authority) !== authority || !lstatSync(authority).isSocket() ||
      realpathSync(directory) !== directory || !st.isDirectory() || st.uid !== process.getuid() ||
      (st.mode & 0o7777) !== 0o700) throw Error("Expected private offline 9001 gateway transport")
  const ingress = key(paths.OPENSCIENCE_M3_INGRESS_KEY_FILE)
  const gateway = key(paths.OPENSCIENCE_M3_GATEWAY_KEY_FILE)
  if (ingress === gateway) throw Error("Expected independent gateway credentials")
  return {
    parent,
    credential(name) {
      if (name === "OPENSCIENCE_M3_INGRESS_KEY_FILE") return ingress
      if (name === "OPENSCIENCE_M3_GATEWAY_KEY_FILE") return gateway
      throw Error("Unknown gateway identity")
    },
  }
}

export function requireTg(tool, args) {
  if (tool !== "predict_polymer_properties" || !args || typeof args !== "object" ||
      Object.keys(args).length !== 2 || typeof args.smiles !== "string" ||
      !args.smiles.trim() || args.smiles.length > 4096 || !Array.isArray(args.properties) ||
      args.properties.length !== 1 || args.properties[0] !== "Glass transition temperature")
    throw Error("Only one Tg prediction is allowed")
}
