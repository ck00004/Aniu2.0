<template>
  <details @toggle="open">
    <summary>跟踪事件 {{trail?.stage||''}}</summary>
    <p v-for="(r,i) in trail?.history" :key="i">{{formatTime(r.at)}}　<b>{{r.stage}}</b>　{{r.reason}}　{{r.evidence.map(n=>'E'+n).join(' · ')}}</p>
    <form v-if="trail?.allowed.length" class="rd-row" @submit.prevent="submit">
      <select v-model="stage" aria-label="下一状态" required><option value="" disabled>下一状态</option><option v-for="x in trail.allowed" :key="x">{{x}}</option></select>
      <input v-model="reason" class="rd-grow" required minlength="2" maxlength="500" placeholder="核验结论与依据"/>
      <input v-model="refs" placeholder="佐证编号，如 E26,E30" />
      <button class="control" :disabled="busy">记录</button>
    </form>
    <small v-if="stage==='确认'">请先人工核实。至少提供另一来源且正文不同的事件编号。</small>
    <small v-if="error" role="alert">{{error}}</small>
  </details>
</template>
<script setup lang="ts">
import {ref} from 'vue'
import {api} from '@/services/api'
import {formatTime} from '@/utils/formatters'
import type {EventTrail} from './types'
const props=defineProps<{id:number}>()
const trail=ref<EventTrail>(),stage=ref(''),reason=ref(''),refs=ref(''),busy=ref(false),error=ref('')
async function open(e:Event){
  if(!(e.target as HTMLDetailsElement).open)return
  try{error.value='';trail.value=await api.eventReview(props.id)}catch(e){error.value=String(e)}
}
async function submit(){
  if(!trail.value||busy.value)return
  busy.value=true
  try{
    error.value=''
    const evidence=refs.value.split(/[,，\s]+/).filter(Boolean).map(s=>Number(s.replace(/^e/i,'')))
    if(evidence.some(x=>!Number.isSafeInteger(x)||x<=0))throw Error('请输入有效事件编号')
    trail.value=await api.eventReview(props.id,{revision:trail.value.revision,stage:stage.value,evidence,reason:reason.value})
    stage.value=refs.value=reason.value=''
  }catch(e){error.value=String(e)}finally{busy.value=false}
}
</script>
