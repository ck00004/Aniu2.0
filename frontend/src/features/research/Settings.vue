<template>
  <form class="rd-surface" @submit.prevent="save">
    <div class="rd-row">
      <h2>协作与预算</h2>
      <span class="rd-muted">保存后对新任务生效</span>
      <span class="rd-right" role="status">{{notice}}</span>
      <button class="button primary" :disabled="busy">{{busy?'保存中…':'保存配置'}}</button>
    </div>
    <div class="rd-options">
      <label v-for="row in flags" :key="row.key">
        <input type="checkbox" v-model="form[row.key]"/>
        <span>{{row.name}}<small>{{row.hint}}</small></span>
      </label>
    </div>
    <div class="rd-inputs">
      <label v-for="r in numbers" :key="r.key">{{r.name}}
        <input type="number" v-model.number="form[r.key]" :min="r.min" :max="r.max" required />
        <small>{{r.hint}}</small>
      </label>
      <label>研究角色推理等级<select v-model="form.effort"><option v-for="k in ['low','medium','high','max']" :key="k">{{k}}</option></select>
        <small>需在系统设置开启思考。主决策与复核沿用系统等级。</small></label>
    </div>
  </form>
</template>
<script setup lang="ts">
import { ref } from 'vue'
import { api } from '@/services/api'
import type { Options } from './types'
const props=defineProps<{ options:Options }>()
const emit=defineEmits<{saved:[values:Options]}>()
const form=ref({...props.options}), busy=ref(false), notice=ref('')
const flags=[
  {key:'collaborate',name:'多 Agent 协作',hint:'额外读取行情和账户，调用三个只读研究角色。有写计划时再调用反方复核。会增加模型和数据接口用量。'},
  {key:'incremental',name:'增量处理资讯',hint:'每路单独回看 10 分钟，每小时回查当日数据。关闭后每轮重新分析。'},
  {key:'parallel',name:'并行研究',hint:'同时处理金十和财联社，并行运行三个研究角色。低并发网关可关闭。'},
  {key:'memory',name:'关联历史经验',hint:'协作模式下按证券代码检索记忆，仅用作参考，保留逐标的核验。'},
] as const
const numbers=[
  {key:'seconds',name:'任务时间上限（秒）',min:30,max:5400,hint:'在调用和执行边界检查'},
  {key:'tokens',name:'Token 预算',min:2048,max:5000000,hint:'没有用量回执时按内容估算，单轮回复可能超出'},
  {key:'tools',name:'工具调用上限',min:5,max:500,hint:'研究和主决策共享'},
  {key:'repeats',name:'相同查询上限',min:2,max:50,hint:'行情、选股、资讯和记忆查询'},
  {key:'max_age',name:'研究快照时限（秒）',min:15,max:1800,hint:'协作模式从采集开始计时'},
  {key:'max_orders',name:'单轮委托上限',min:1,max:50,hint:'协作模式下包含买入、卖出和撤单'},
] as const
async function save(){
  busy.value=true
  try{const values=await api.saveOptions(form.value);emit('saved',values);notice.value='配置已保存'}
  catch(e){notice.value=(e as Error).message}
  finally{busy.value=false}
}
</script>
