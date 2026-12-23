<template>
  <slot v-if="boot?.status==='ready'" />
  <main v-else class="boot">
    <section aria-live="polite">
      <div class="boot-head"><img src="/mark.svg" alt="" width="36" height="36"/>Aniu <small>{{ boot?.version }}</small></div>
      <template v-if="disconnected">
        <h1>等待服务连接</h1>
        <p>正在重新获取启动状态，请保持此页面打开。</p>
      </template>
      <template v-else-if="boot?.status==='failed'">
        <h1>数据库尚未就绪</h1>
        <p class="boot-warn">{{ failureText(boot.error) }}</p>
        <p>停止在「{{ phaseName(boot.phase) }}」。自动调度与交易接口保持关闭。请保留原库和备份，检查服务日志后重启。</p>
      </template>
      <template v-else>
        <h1>{{ boot ? '准备数据库' : '正在连接服务' }}</h1>
        <div class="boot-row">
          {{phaseName(boot?.phase || 'checking')}} <b>{{boot?.progress ?? 0}}%</b>
        </div>
        <progress :value="boot?.progress ?? 0" max="100" aria-label="启动进度"></progress>
        <p>迁移期间暂停调度和交易。大库备份及完整性检查可能需要较长时间，完成后将自动进入工作台。</p>
      </template>
    </section>
  </main>
</template>
<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import type { Boot } from './status'
import { failureText, phaseName } from './status'

const boot = ref<Boot>()
const disconnected = ref(false)
let timer = 0
let active = true
async function poll() {
  try {
    const res = await fetch('/health/migration', { cache: 'no-store', signal: AbortSignal.timeout(8000) })
    if (!res.ok) throw new Error()
    const data: Boot = await res.json()
    if (!['migrating','ready','failed'].includes(data.status)) throw new Error()
    boot.value = data
    disconnected.value = false
    if (data.status === 'ready') return
  } catch { disconnected.value = true }
  if (active) timer = window.setTimeout(poll, 1600)
}
onMounted(poll)
onUnmounted(() => { active = false; window.clearTimeout(timer) })
</script>
<style scoped>
.boot { min-height:100vh; display:grid; place-items:center; padding:50px; color:var(--text); background:radial-gradient(ellipse at top,#102b27,transparent 52%) }
.boot section { width:560px; padding:38px; border:1px solid var(--line); border-radius:15px; background:var(--surface); box-shadow:0 18px 64px #0004 }
.boot-head,.boot-row { display:flex; align-items:center; gap:12px }
.boot-head { font-size:23px; font-weight:650 }
.boot-head small { font-size:14px; color:var(--accent); margin-left:auto }
.boot h1 { margin:34px 0 24px; font-size:25px }
.boot-row { justify-content:space-between; font-size:15px }
.boot-row b { color:var(--accent); font-variant-numeric:tabular-nums }
.boot progress { display:block; width:100%; height:9px; margin:15px 0 25px; accent-color:var(--accent) }
.boot p { color:#9eacbb; line-height:1.9; margin:12px 0 0 }
.boot .boot-warn { color:#ffd296 }
</style>
