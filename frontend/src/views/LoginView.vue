<template>
  <main class="login-page">
    <div class="login-shell">
      <div class="identity">
        <div class="login-brand"><img src="/mark.svg" width="44" height="44" alt="" />Aniu</div>
        <h1>AI 模拟交易</h1>
        <p>账户跟踪 · 策略分析 · 模拟执行</p>
        <svg viewBox="0 0 520 220" class="waves" aria-hidden="true">
          <path v-for="n in 29" :key="n"
            :d="'M-10 ' + (40 + 5*n) + ' C 120 ' + (230 - n*5) + ', 218 ' + (85+n*6) + ', 327 ' + (82+n*3) + ' S480 ' + (n*4) + ', 545 ' + (25+n*2)" />
        </svg>
      </div>
      <form @submit.prevent="handleSubmit">
        <h2>登录工作台</h2>
        <label for="password">登录密码</label>
        <div class="password">
          <KeyRound :size="17" />
          <input id="password" v-model="password" :type="visible ? 'text' : 'password'" placeholder="请输入密码" autocomplete="current-password" />
          <button type="button" class="icon-button" :aria-label="visible ? '隐藏密码' : '显示密码'" @click="visible = !visible">
            <EyeOff v-if="visible" :size="17" /><Eye v-else :size="17" />
          </button>
        </div>
        <label class="remember"><input v-model="rememberCredentials" type="checkbox" />在此浏览器记住密码</label>
        <p v-if="errorMessage" class="login-error" role="alert">{{ errorMessage }}</p>
        <button class="button primary login-submit" :disabled="submitting" type="submit">{{ submitting ? '登录中…' : '登录' }}<ArrowRight :size="17" /></button>
      </form>
    </div>
  </main>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { KeyRound, Eye, EyeOff, ArrowRight } from '@lucide/vue'
import { useRouter } from 'vue-router'

import {
  api,
  clearStoredLoginFlag,
  clearStoredLoginNotice,
  clearStoredToken,
  consumeStoredLoginNotice,
  consumeStoredLoginRedirect,
  getStoredLoginFlag,
  getStoredToken,
  setStoredLoginFlag,
  setStoredToken,
} from '@/services/api'
import {
  REMEMBERED_PASSWORD_STORAGE_KEY,
} from '@/constants'

const router = useRouter()
const password = ref('')
const visible = ref(false)
const rememberCredentials = ref(true)
const errorMessage = ref('')
const submitting = ref(false)

function resolvePostLoginPath() {
  return consumeStoredLoginRedirect() || '/overview'
}

onMounted(() => {
  password.value = window.localStorage.getItem(REMEMBERED_PASSWORD_STORAGE_KEY) ?? ''
  const pendingNotice = consumeStoredLoginNotice()
  if (pendingNotice) {
    errorMessage.value = pendingNotice
  }

  if (getStoredLoginFlag() && getStoredToken()) {
    router.replace(resolvePostLoginPath())
  }
})

async function handleSubmit() {
  if (!password.value.trim()) {
    errorMessage.value = '请输入密码。'
    return
  }

  submitting.value = true
  try {
    const response = await api.login({
      password: password.value,
    })
    if (!response.authenticated || !response.token) {
      throw new Error('登录失败，请检查密码。')
    }
    setStoredToken(response.token)
    setStoredLoginFlag(response.authenticated)
    if (rememberCredentials.value) {
      window.localStorage.setItem(REMEMBERED_PASSWORD_STORAGE_KEY, password.value)
    } else {
      window.localStorage.removeItem(REMEMBERED_PASSWORD_STORAGE_KEY)
    }
    errorMessage.value = ''
    clearStoredLoginNotice()
    router.replace(resolvePostLoginPath())
  } catch (error) {
    clearStoredToken()
    clearStoredLoginFlag()
    errorMessage.value = (error as Error).message
  } finally {
    submitting.value = false
  }
}
</script>

<style scoped>
.login-page { min-height: 100vh; display: grid; place-items: center; background: radial-gradient(ellipse at 38% 60%, #122724, #0c0f13 68%) }
.login-shell { display: grid; grid-template-columns: 1.12fr 1fr; width: 880px; min-height: 442px; border: 1px solid #2c383b; border-radius: 20px; overflow: hidden; background: var(--surface); box-shadow: 0 32px 95px #0004 }
.identity { position: relative; isolation: isolate; background: linear-gradient(131deg, #152f2b, #0f2522); padding: 52px }
.login-brand { display: flex; align-items: center; gap: 14px; font-weight: 700; font-size: 30px }
h1 { margin: 54px 0 8px; letter-spacing: .04em; font-size: 31px }
.identity p { color: #a9c6c0; margin: 0; font-size: 15px; letter-spacing: .05em }
.waves { position: absolute; bottom: 0; left: 0; width: 100%; fill: none; stroke: #60e5bf69; stroke-width: .8; z-index: -1 }
form { align-self: center; padding: 54px }
h2 { margin: 0 0 36px; font-size: 22px }
label { display: flex; align-items: center; gap: 7px; font-size: 13px; color: #c6cdd5 }
.password { display: flex; gap: 9px; align-items: center; background: #0e1217; padding: 0 8px 0 14px; border: 1px solid #343b45; border-radius: 7px; height: 45px; margin: 9px 0 15px; color: var(--muted) }
.password:focus-within { border-color: var(--accent) }
.password input { flex: 1; min-width: 0; background: transparent; border: 0; outline: none; color: white }
.remember { cursor: pointer; color: var(--muted) }
.remember input { margin: 0; width: 14px; height: 14px }
.login-error { color: var(--gain); font-size: 13px }
.login-submit { width: 100%; height: 43px; margin-top: 28px; font-size: 15px }
</style>
