import assert from 'node:assert/strict'
import { afterEach, beforeEach, test } from 'node:test'
import { createPinia, setActivePinia } from 'pinia'
import axios from 'axios'
import { useAuthStore } from '../src/stores/auth.js'
import { bindSession, logoutSession } from '../src/services/session.js'

const first = { user: { id: 1 }, access: 'old-access', refresh: 'first-refresh' }
const second = { user: { id: 2 }, access: 'next-access', refresh: 'second-refresh' }

function deferred() {
  let resolve
  const promise = new Promise((done) => { resolve = done })
  return { promise, resolve }
}

function memoryStorage() {
  const values = new Map()
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: (key) => values.delete(key)
  }
}

function reload() {
  setActivePinia(createPinia())
  return useAuthStore()
}

beforeEach(() => {
  globalThis.window = { localStorage: memoryStorage(), sessionStorage: memoryStorage() }
  reload()
})
afterEach(() => { delete globalThis.window })

function clients(handler) {
  const calls = []
  const adapter = async (config) => {
    const call = { path: config.url, auth: config.headers.Authorization, body: config.data }
    calls.push(call)
    const [status, data = {}] = await handler(call)
    const response = { config, status, data, headers: {} }
    if (status >= 400) throw new axios.AxiosError('Rejected', 'ERR_BAD_RESPONSE', config, null, response)
    return response
  }
  const api = axios.create({ adapter })
  const auth = axios.create({ adapter })
  bindSession(api, auth)
  return { api, auth, calls }
}

test('keep chooses a single storage, reload restores Pinia without duplicating credentials', () => {
  for (const keep of [true, false]) {
    const selected = keep ? window.localStorage : window.sessionStorage
    const other = keep ? window.sessionStorage : window.localStorage
    useAuthStore().startSession(first, keep)
    assert.equal(selected.getItem('access_token'), first.access)
    assert.equal(selected.getItem('refresh_token'), first.refresh)
    assert.deepEqual(JSON.parse(selected.getItem('travus-auth')), { currentUser: first.user })
    assert.equal(other.getItem('access_token'), null)
    assert.equal(reload().isLoggedIn, true)
    assert.equal(useAuthStore().currentUser.id, 1)
  }
  window.sessionStorage = memoryStorage()
  assert.equal(reload().isLoggedIn, false)
})

test('incomplete or corrupted browser state is discarded without removing other preferences', () => {
  const storage = window.localStorage
  storage.setItem('travus-font-size', '18')
  for (const value of ['{}', '{']) {
    storage.setItem('travus-auth', value)
    storage.setItem('access_token', first.access)
    assert.equal(reload().isLoggedIn, false)
    assert.equal(storage.getItem('access_token'), null)
    assert.equal(storage.getItem('travus-auth'), null)
    assert.equal(storage.getItem('travus-font-size'), '18')
  }
})

test('concurrent 401s share a single refresh and replay each request once', async () => {
  useAuthStore().startSession(first, false)
  const { api, calls } = clients(({ path, auth }) => {
    if (path === '/auth/refresh/') return [200, { access: 'renewed' }]
    return auth === 'Bearer renewed' ? [200] : [401]
  })
  const responses = await Promise.all(Array.from({ length: 10 }, (_, i) => api.get('/items/' + i)))
  assert.equal(responses.length, 10)
  const renewals = calls.filter(c => c.path === '/auth/refresh/')
  assert.equal(renewals.length, 1)
  assert.equal(renewals[0].auth, undefined)
  assert.deepEqual(JSON.parse(renewals[0].body), { refresh: first.refresh })
  assert.equal(calls.filter(c => c.auth === 'Bearer renewed').length, 10)
  assert.equal(calls.length, 21)
  assert.equal(window.sessionStorage.getItem('access_token'), 'renewed')
  assert.equal(window.localStorage.getItem('access_token'), null)
  assert.equal(reload().credentials().access, 'renewed')
})

test('late 401 reuses the new token and preserves the original request body', async () => {
  useAuthStore().startSession(first)
  const late = deferred()
  const { api, calls } = clients(({ path, auth }) => {
    if (path === '/auth/refresh/') return [200, { access: 'renewed' }]
    if (auth === 'Bearer renewed') return [200]
    return path === '/one' ? late.promise : [401]
  })
  const saving = api.post('/one', { item: 1 })
  await api.get('/two')
  late.resolve([401])
  await saving
  assert.equal(calls.filter(c => c.path === '/auth/refresh/').length, 1)
  assert.deepEqual(calls.filter(c => c.path === '/one').map(c => JSON.parse(c.body)), [{ item: 1 }, { item: 1 }])
})

test('401 after replay ends the session without a second refresh or leaking Axios request details', async () => {
  useAuthStore().startSession(first)
  const { api, calls } = clients(({ path }) =>
    path === '/auth/refresh/' ? [200, { access: 'renewed' }] : [401])
  await assert.rejects(api.get('/me'), (error) =>
    error.response.status === 401 && !error.config && !error.response.config)
  assert.equal(calls.length, 3)
  assert.equal(useAuthStore().isLoggedIn, false)
  assert.equal(reload().isLoggedIn, false)
})

test('guest 401, forbidden and server failures do not renew or end another session', async () => {
  const { api, calls } = clients(({ path }) => [Number(path.slice(1))])
  await assert.rejects(api.get('/401'))
  useAuthStore().startSession(first)
  for (const status of [403, 500]) await assert.rejects(api.get('/' + status))
  assert.equal(calls.length, 3)
  assert.equal(useAuthStore().isLoggedIn, true)
})

test('invalid refresh ends the session, temporary refresh errors keep it', async () => {
  for (const status of [400, 401, 503, 'network', 'timeout', 'empty']) {
    useAuthStore().startSession(first)
    const { api, calls } = clients(({ path }) => {
      if (path !== '/auth/refresh/') return [401]
      if (status === 'network' || status === 'timeout') throw new Error(status)
      return [status === 'empty' ? 200 : status]
    })
    await assert.rejects(api.get('/me'))
    assert.equal(calls.length, 2)
    assert.equal(useAuthStore().isLoggedIn, ![400, 401].includes(status))
    assert.equal(reload().isLoggedIn, ![400, 401].includes(status))
  }
})

test('late refresh cannot restore a logged-out user or affect a new login', async () => {
  for (const next of [null, second]) {
    for (const status of [200, 401]) {
      const store = useAuthStore()
      store.startSession(first)
      const started = deferred()
      const late = deferred()
      const { api, calls } = clients(({ path }) => {
        if (path !== '/auth/refresh/') return [401]
        started.resolve()
        return late.promise
      })
      const result = api.get('/me')
      await started.promise
      store.logout()
      if (next) store.startSession(next)
      late.resolve([status, { access: 'stale' }])
      await assert.rejects(result)
      assert.equal(calls.length, 2)
      assert.equal(reload().credentials()?.access, next?.access)
    }
  }
})

test('responses sent before an account switch cannot update the new account', async () => {
  for (const status of [200, 401]) {
    useAuthStore().startSession(first)
    const late = deferred()
    const { api, calls } = clients(() => late.promise)
    const result = api.get('/me')
    useAuthStore().startSession(second)
    late.resolve([status, first.user])
    await assert.rejects(result)
    assert.equal(calls.length, 1)
    assert.equal(useAuthStore().currentUser.id, 2)
  }
})

test('logout clears local state immediately, even if remote logout fails', async () => {
  for (const status of [205, 503]) {
    useAuthStore().startSession(first, false)
    const late = deferred()
    const { auth, calls } = clients(() => late.promise)
    const result = logoutSession(auth)
    assert.equal(useAuthStore().isLoggedIn, false)
    assert.equal(window.sessionStorage.getItem('refresh_token'), null)
    late.resolve([status])
    assert.equal(await result, status === 205)
    assert.equal(calls.length, 1)
    assert.equal(calls[0].auth, 'Bearer old-access')
    assert.deepEqual(JSON.parse(calls[0].body), { refresh: first.refresh })
  }
})

test('expired logout retries once with isolated credentials, preserving any new login', async () => {
  const store = useAuthStore()
  store.startSession(first)
  const { auth, calls } = clients(({ path, auth }) => {
    if (path === '/auth/refresh/') return [200, { access: 'logout-only' }]
    return auth === 'Bearer logout-only' ? [205] : [401]
  })
  const result = logoutSession(auth)
  store.startSession(second)
  assert.equal(await result, true)
  assert.deepEqual(calls.map(c => c.path), ['/auth/logout/', '/auth/refresh/', '/auth/logout/'])
  assert.equal(calls[1].auth, undefined)
  assert.ok(calls.every(c => JSON.parse(c.body).refresh === first.refresh))
  assert.equal(reload().credentials().access, second.access)
})
