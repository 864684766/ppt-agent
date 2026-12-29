/** 访问授权保存在当前浏览器的 localStorage，不跨浏览器或设备同步。 */
const STORAGE_KEY = 'ppt-agent.access-permissions.v3'

type PermissionSettings = { fullAccess: boolean; scopes: string[] }
const empty = (): PermissionSettings => ({ fullAccess: false, scopes: [] })

/** 读取授权设置。数据损坏或浏览器禁止存储时，恢复为每次询问。 */
export function readAccessPermissions(): PermissionSettings {
  try {
    const value = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? 'null') as unknown
    if (!value || typeof value !== 'object') return empty()
    const settings = value as Partial<PermissionSettings>
    if (typeof settings.fullAccess !== 'boolean' || !Array.isArray(settings.scopes) || settings.scopes.length > 100 ||
        !settings.scopes.every(scope => typeof scope === 'string' && scope.length > 0 && scope.length <= 1024)) return empty()
    return { fullAccess: settings.fullAccess, scopes: settings.scopes }
  } catch { return empty() }
}

/** 写入设置，失败时返回 false，让界面提示并避免误称已经保存。 */
export function saveAccessPermissions(settings: PermissionSettings): boolean {
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(settings)); return true } catch { return false }
}

/** 只为服务端提供的非空范围保存许可，联网和各类文件操作分别授权。 */
export function rememberAccessPermission(scope: string): boolean {
  if (!scope || scope.length > 1024) return false
  const settings = readAccessPermissions()
  if (settings.scopes.length >= 100 && !settings.scopes.includes(scope)) return false
  return saveAccessPermissions({ ...settings, scopes: [...new Set([...settings.scopes, scope])] })
}

/** 清除长期授权及完全访问，之后的操作会重新询问。 */
export function clearAccessPermissions(): boolean {
  try { localStorage.removeItem(STORAGE_KEY); return true } catch { return false }
}

