import { createApp, watch } from 'vue'
import { createPinia } from 'pinia'

import App from './App.vue'
import router from './router'
import { useAuthStore } from './stores/auth'

const app = createApp(App)

app.use(createPinia())
app.use(router)

const auth = useAuthStore()
watch(() => auth.isLoggedIn, (active) => {
  if (!active && router.currentRoute.value.meta.requiresAuth) router.replace({ name: 'login' })
})

app.mount('#app')
