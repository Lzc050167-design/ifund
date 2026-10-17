import axios from 'axios'

// 统一 axios 实例：baseURL=部署路径+/api(开发 /api 不变, 生产 /ifund/api)，注入 JWT，401 跳登录
const request = axios.create({
  baseURL: `${import.meta.env.BASE_URL}api`,
  timeout: 30000,
})

// 登录页完整路径(子路径部署下是 /ifund/login, 不是 /login, 否则会跳到别的应用)
export function errorDetail(error: unknown, fallback = '操作失败'): string {
  if (axios.isAxiosError(error)) return error.response?.data?.detail || error.response?.data?.error || fallback
  return error instanceof Error ? error.message : fallback
}

// Reuse a command key after transport failure; concurrent duplicate submissions share it.
const pendingKeys = new Map<string, string>()
const signature = (config: { method?: string; url?: string; data?: unknown; params?: unknown }) =>
  JSON.stringify([config.method, config.url, config.params, typeof config.data === 'string' ? config.data : JSON.stringify(config.data)])

const loginPath = `${import.meta.env.BASE_URL}login`

request.interceptors.request.use((config) => {
  const token = localStorage.getItem('token')
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  if (config.url?.startsWith('/reconcile/') && ['post', 'put', 'patch', 'delete'].includes(config.method || '')) {
    const key = signature(config)
    const commandId = pendingKeys.get(key) || crypto.randomUUID()
    pendingKeys.set(key, commandId)
    config.headers['Idempotency-Key'] = commandId
  }
  return config
})

request.interceptors.response.use(
  (resp) => { pendingKeys.delete(signature(resp.config)); return resp },
  (error) => {
    if (error.response && error.config) pendingKeys.delete(signature(error.config))
    if (error.response?.status === 401) {
      localStorage.removeItem('token')
      if (window.location.pathname !== loginPath) {
        window.location.href = loginPath
      }
    }
    return Promise.reject(error)
  },
)

export default request
