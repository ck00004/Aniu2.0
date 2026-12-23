<template>
  <section class="rd-surface">
    <div class="rd-row">
      <h2>事件档案</h2>
      <input type="date" v-model="day" required aria-label="上海日期" @change="refresh()" />
      <button v-for="key in ['', 'jin10','cls']" :key="key" class="rd-filter" :aria-pressed="source===key"
        @click="source=key; refresh()">{{key ? label(key)+' '+(page?.counts[key] || 0) : '全部'}}</button>
      <label class="rd-check"><input type="checkbox" v-model="history" @change="refresh()" />包含旧版本</label>
      <form @submit.prevent="refresh()" class="rd-row rd-right">
        <input v-model="q" aria-label="检索资讯" placeholder="标题或正文" maxlength="100" type="search" />
        <button class="control">搜索</button>
      </form>
    </div>
    <p class="rd-muted">按入库顺序排列，时间为上海时间。同文只表示两路正文相同，不能作为独立信源确认。类别由关键词标记。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <div class="rd-events" v-for="item in page?.items" :key="item.id">
      <time>{{item.time}}<small>E{{item.id}} · v{{item.version}}</small></time>
      <div><span class="rd-tag" :class="{blue:item.source==='cls'}">{{label(item.source)}}</span></div>
      <div>
        <strong>{{item.title}}</strong> <small class="rd-inline">{{item.kind}}</small>
        <p v-if="item.content!==item.title">{{item.content}}</p>
        <small>首次采集 {{formatTime(new Date(item.first_seen*1000).toISOString())}}
          <template v-if="item.related.length"> · {{item.related.map(label).join('、')}}同文</template>
        </small>
        <EventReview :id="item.id" />
      </div>
      <div class="rd-end"><span :class="item.active && item.analyzed ? 'rd-good':'rd-warn'">
        {{!item.active?'旧版本':item.analyzed?'已分析':'待分析'}}</span><small v-if="item.important">来源标记重要</small></div>
    </div>
    <p v-if="!busy && !page?.items.length && !error" class="rd-empty">所选日期没有匹配的资讯。运行任务并成功获取资讯后，系统会在这里保留事件版本。</p>
    <button class="control" v-if="page?.before" @click="refresh(page.before)" :disabled="busy">更早的事件</button>
    <p v-if="busy" role="status">读取事件中…</p>
  </section>
</template>
<script setup lang="ts">
import EventReview from './EventReview.vue'
import { ref, onMounted } from 'vue'
import { api } from '@/services/api'
import { getBeijingDateKey, formatTime } from '@/utils/formatters'
import { eventsQuery, label } from './display'
import type { EventPage } from './types'
const day=ref(getBeijingDateKey(new Date()) || ''), source=ref(''), q=ref(''), history=ref(false)
const page=ref<EventPage>(), busy=ref(false), error=ref('')
let index=0
async function refresh(before?:number) {
  const req=++index
  if(!before) page.value=undefined
  busy.value=true
  error.value=''
  try{
    if(!day.value) throw new Error('请选择日期')
    const data=await api.marketEvents(eventsQuery(day.value,source.value,q.value,history.value,before))
    if(req===index) page.value={...data,items:[...(page.value?.items??[]),...data.items]}
  }catch(e){ if(req===index) error.value=(e as Error).message }
  finally{if(req===index) busy.value=false}
}
onMounted(()=>refresh())
defineExpose({refresh})
</script>
