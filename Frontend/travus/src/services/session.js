import { useAuthStore } from '../stores/auth.js'

async function requestAccess(client, refresh) {
  const { data } = await client.post('/auth/refresh/', { refresh })
  if (typeof data?.access !== 'string' || !data.access.trim()) {
    throw new Error('인증 서버 응답을 확인해 주세요.')
  }
  return data.access
}

function currentSession(config) {
  const session = useAuthStore().credentials()
  if (config.sessionId && session?.id !== config.sessionId) {
    throw new Error('로그인 상태가 변경되었습니다.')
  }
  return session
}

// authClient has no interceptors: refresh and logout cannot recursively refresh.
export function bindSession(apiClient, authClient) {
  let pending

  async function renew(session) {
    const store = useAuthStore()
    try {
      const access = await requestAccess(authClient, session.refresh)
      store.replaceAccess(session.id, access)
    } catch (error) {
      const status = error.response?.status
      if (store.credentials()?.id === session.id && [400, 401].includes(status)) store.logout()
      // Do not forward the refresh request body or its headers to page-level logs.
      throw new Error('로그인 정보를 갱신하지 못했습니다.')
    } finally {
      if (pending?.id === session.id) pending = null
    }
  }

  apiClient.interceptors.request.use(
    (config) => {
      const session = currentSession(config)
      if (session) {
        config.sessionId = session.id
        config.headers.Authorization = `Bearer ${session.access}`
      }
      return config
    },
    (error) => { throw error },
    { synchronous: true }
  )

  apiClient.interceptors.response.use(
    (response) => {
      currentSession(response.config)
      return response
    },
    async (error) => {
      const { config, response } = error
      if (!config?.sessionId) throw error
      const session = currentSession(config)
      if (response?.status !== 401) throw error

      // A delayed 401 may refer to the access token that was already replaced.
      const stillCurrent = config.headers.Authorization === `Bearer ${session.access}`
      if (config.replayed) {
        if (stillCurrent) useAuthStore().logout()
        throw error
      }
      if (stillCurrent) {
        if (pending?.id !== session.id) pending = { id: session.id, promise: renew(session) }
        await pending.promise
      }
      return apiClient.request({ ...config, replayed: true })
    }
  )

  // Existing consumers inspect response.status/data. Drop Axios request details.
  apiClient.interceptors.response.use(undefined, (error) => {
    const failure = new Error('요청을 처리하지 못했습니다.')
    if (error.response) {
      const { status, data } = error.response
      failure.response = { status, data }
    }
    failure.code = error.code
    throw failure
  })
}

export async function logoutSession(authClient) {
  const store = useAuthStore()
  const snapshot = store.credentials()
  store.logout()
  if (!snapshot) return false

  const { access, refresh } = snapshot
  const revoke = (token) => authClient.post('/auth/logout/', { refresh }, {
    headers: { Authorization: `Bearer ${token}` }
  })
  try {
    const response = await revoke(access)
    return response.status === 205
  } catch (error) {
    if (error.response?.status !== 401) return false
    // An expired access token can be replaced once solely for this logout.
    try {
      const response = await revoke(await requestAccess(authClient, refresh))
      return response.status === 205
    } catch {
      return false
    }
  }
}
