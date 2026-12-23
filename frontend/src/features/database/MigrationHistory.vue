<template>
  <details class="db-archive" @toggle="load">
    <summary>数据库版本与迁移记录 <span>{{ data ? 'v' + data.version : '查看升级与备份情况' }}</span></summary>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-else-if="loading">读取记录中…</p>
    <template v-else-if="data">
      <p>最近 20 个已提交步骤，时间为上海时间。同一次升级的各步骤共用一份备份。文件名仅表示当时备份成功。</p>
      <article v-for="r in data.history" :key="r.id">
        <div>
          <strong>{{stepName(r.kind)}}　{{versionName(r.previous)}} → {{r.version}}</strong>
          <time>{{formatTime(r.applied_at.replace(' ','T')+'Z')}}</time>
        </div>
        <div>
          <small>{{r.backup?'迁移前备份':'首次建库，无旧数据'}}</small>
          <code v-if="r.backup">migration_backups/{{r.backup}}</code>
        </div>
        <div v-if="r.backup">
          <small>升级前记录</small>
          任务 {{r.counts.strategy_runs ?? '—'}}　订单 {{r.counts.trade_orders ?? '—'}}　意图 {{r.counts.trade_intents ?? '—'}}
        </div>
      </article>
    </template>
  </details>
</template>
<script setup lang="ts">
import { ref } from 'vue'
import { api } from '@/services/api'
import { formatTime } from '@/utils/formatters'
import { stepName, versionName, type History } from './status'
const data=ref<History>()
const error=ref('')
const loading=ref(false)
async function load(event:Event) {
  if (!(event.target as HTMLDetailsElement).open || loading.value) return
  error.value=''
  loading.value=true
  try { data.value=await api.databaseHistory() }
  catch(e) { error.value=(e as Error).message }
  finally { loading.value=false }
}
</script>
<style scoped>
.db-archive { background:var(--surface); border:1px solid var(--line); padding:17px 21px; margin-bottom:20px; border-radius:12px; color:var(--text) }
summary { cursor:pointer; font-size:15px; font-weight:600 }
summary span { margin-left:14px; font-size:13px; color:var(--accent); font-weight:400 }
article { border-top:1px solid var(--line); display:grid; grid-template-columns:1fr 1.7fr 1fr; gap:18px; padding:14px 0; font-size:13px; line-height:1.8 }
time, p, small { display:block; font-size:13px; color:#a2afbf }
code { overflow-wrap:anywhere; color:#b1decf; font-size:12px }
</style>
