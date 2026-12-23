<template>
  <BootGate>
  <router-view v-if="isLoginPage" />
  <div v-else class="workspace">
    <header class="topbar">
      <div class="wrap bar-inner">
        <router-link to="/overview" class="wordmark" aria-label="Aniu 总览">
          <img src="/mark.svg" alt="" width="34" height="34" />Aniu
        </router-link>
        <nav aria-label="主要功能">
          <router-link v-for="tab in appNavigation" :key="tab.id" :to="tab.path" active-class="active">
            <component :is="icons[tab.id]" :size="17" />{{ tab.name }}
          </router-link>
        </nav>
        <div class="tools">
          <span class="simulation"><span />模拟交易</span>
          <a href="https://github.com/ck00004/Aniu2.0" class="icon-button" target="_blank"
            rel="noopener noreferrer" :title="'GitHub · v' + appPackage.version" aria-label="项目源码">
            <CodeXml :size="19"/>
          </a>
          <button class="icon-button" title="退出登录" aria-label="退出登录" @click="handleLogout">
            <LogOut :size="18" />
          </button>
        </div>
      </div>
    </header>
    <main class="wrap">
      <div v-if="errorMessage" role="alert" class="error-banner">{{ errorMessage }}</div>
      <router-view />
    </main>
  </div>
  </BootGate>
</template>

<script setup lang="ts">
import BootGate from "@/features/database/BootGate.vue"
import { computed, type Component } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { storeToRefs } from 'pinia'
import { Workflow, LayoutDashboard, ChartNoAxesCombined, MessagesSquare, BrainCircuit, CalendarClock, Settings2, LogOut, CodeXml } from '@lucide/vue'
import appPackage from '../package.json'
import { appNavigation } from '@/config/navigation'
import { useAppStore } from '@/stores/legacy'
import { clearStoredLoginFlag, clearStoredLoginNotice, clearStoredLoginRedirect, clearStoredToken } from '@/services/api'

const icons: Record<string, Component> = {
  research: Workflow, overview: LayoutDashboard, tasks: ChartNoAxesCombined, chat: MessagesSquare,
  memories: BrainCircuit, schedule: CalendarClock, settings: Settings2,
}
const store = useAppStore()
const router = useRouter()
const route = useRoute()
const { errorMessage } = storeToRefs(store)
const isLoginPage = computed(() => route.path === '/login')

function handleLogout() {
  clearStoredToken()
  clearStoredLoginFlag()
  clearStoredLoginNotice()
  clearStoredLoginRedirect()
  store.resetState()
  router.replace('/login')
}
</script>

<style scoped>
.wrap { width: min(94%, 1660px); margin: auto }
main.wrap { padding: 26px 0 44px }
.topbar { background: #101419; border-bottom: 1px solid var(--line) }
.bar-inner, nav, nav a, .wordmark, .tools, .simulation { display: flex; align-items: center }
.bar-inner { height: 68px; gap: clamp(22px, 3vw, 58px) }
.wordmark { gap: 10px; font-size: 25px; font-weight: 750; letter-spacing: -.8px; color: white }
a { text-decoration: none }
nav { height: 100%; gap: clamp(10px, 1.45vw, 30px) }
nav a { height: 100%; position: relative; gap: 8px; padding: 0 4px; color: #a1abb9; font-size: 14px; white-space: nowrap }
nav a:hover { color: #fff }
nav a.active { color: var(--accent); font-weight: 600 }
nav a.active::after { content: ''; position: absolute; inset: auto 0 -1px; height: 3px; background: var(--accent) }
.tools { margin-left: auto; gap: 6px }
.simulation { gap: 8px; color: var(--accent); font-size: 12px; padding: 0 18px 0 0; border-right: 1px solid var(--line); margin-right: 4px; white-space: nowrap }
.simulation span { width: 6px; height: 6px; border-radius: 50%; background: currentColor }
.error-banner { margin: 0 0 16px; overflow-wrap: anywhere }
@media (max-width: 1190px) { nav { gap: 12px } .bar-inner { gap: 24px } nav a { font-size: 13px; gap: 5px } }
</style>
