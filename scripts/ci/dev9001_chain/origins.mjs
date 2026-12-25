// Fixed endpoints inside run.py's private network namespace. Origin alone
// cannot distinguish the assistant from the portal in HTTP development mode.
export const httpDev = process.env.DEV9001_CHAIN_HTTP === '1'
export const portal = httpDev ? 'http://114.214.255.154:9001' : 'https://app.dev.test:9001'
export const agent = httpDev ? portal : 'https://agent.dev.test:9001'
export const prefix = httpDev ? '/assistant' : ''
export const pageCookie = key => (httpDev ? 'np_os_dev9001_http_' : '__Host-np_os_dev9001_') + key
export const chatPath = id => prefix + '/chat/' + id

export function assistantPath(url) {
  if (url.origin !== agent || !url.pathname.startsWith(prefix + '/')) return null
  return url.pathname.slice(prefix.length)
}
