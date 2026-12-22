import { computed, ref } from 'vue'
import { defineStore } from 'pinia'

const PROFILE = 'travus-auth'
const ACCESS = 'access_token'
const REFRESH = 'refresh_token'

function removeSession(storage) {
  for (const key of [PROFILE, ACCESS, REFRESH]) storage.removeItem(key)
}

function validSession({ user, access, refresh }) {
  return Boolean(user?.id && typeof access === 'string' && access.trim() &&
    typeof refresh === 'string' && refresh.trim())
}

export const useAuthStore = defineStore('auth', () => {
  const currentUser = ref(null)
  const isLoggedIn = computed(() => currentUser.value !== null)
  // Identify the login that issued a request without copying its refresh token into Axios.
  let sequence = 0
  let session = null

  function restore() {
    if (typeof window === 'undefined') return
    for (const storage of [window.sessionStorage, window.localStorage]) {
      try {
        const user = JSON.parse(storage.getItem(PROFILE))?.currentUser
        const access = storage.getItem(ACCESS)
        const refresh = storage.getItem(REFRESH)
        if (validSession({ user, access, refresh })) {
          session = { id: ++sequence, access, refresh, storage }
          setUser(user)
          return
        }
      } catch {
        // Ignore incomplete profile data from an older version.
      }
      removeSession(storage)
    }
  }

  function credentials() {
    // Another tab may have ended or replaced this persistent login.
    if (session && session.storage.getItem(REFRESH) !== session.refresh) {
      session = null
      currentUser.value = null
    }
    if (!session) return null
    const { id, access, refresh } = session
    return { id, access, refresh }
  }

  function setUser(user) {
    if (!credentials() || !user?.id || (currentUser.value && user.id !== currentUser.value.id)) return
    session.storage.setItem(PROFILE, JSON.stringify({ currentUser: user }))
    currentUser.value = user
  }

  function logout() {
    if (credentials()) removeSession(session.storage)
    currentUser.value = null
    session = null
  }

  function startSession(data, keep = true) {
    if (!validSession(data)) throw new Error('로그인 응답을 확인해 주세요.')
    const { user, access, refresh } = data
    logout()
    const storage = keep ? window.localStorage : window.sessionStorage
    removeSession(keep ? window.sessionStorage : window.localStorage)
    try {
      storage.setItem(ACCESS, access)
      storage.setItem(REFRESH, refresh)
      session = { id: ++sequence, access, refresh, storage }
      setUser(user)
    } catch (error) {
      removeSession(storage)
      session = null
      throw error
    }
  }

  function replaceAccess(id, access) {
    if (credentials()?.id !== id) throw new Error('로그인 상태가 변경되었습니다.')
    session.storage.setItem(ACCESS, access)
    session.access = access
  }

  function updateProfile(payload) {
    if (!credentials()) return { ok: false, message: '로그인 후 이용해 주세요.' }
    setUser({ ...currentUser.value, ...payload })
    return { ok: true }
  }

  restore()
  return { currentUser, isLoggedIn, credentials, startSession, replaceAccess, setUser, logout, updateProfile }
})
