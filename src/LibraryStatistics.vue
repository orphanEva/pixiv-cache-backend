<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { api } from './api'

const snapshot=ref(null), error=ref(''), loading=ref(false), requesting=ref(false)
const pending=ref(false)
let disposed=false, timer, deadline=0, previousUpdate=null
const fmt=n=>n==null?'—':Number(n).toLocaleString('zh-CN')
const bytes=n=>n==null?'—':(n/1073741824).toFixed(2)+' GiB'
const metrics=computed(()=>{
  const s=snapshot.value
  return s?[
    ['作品',fmt(s.works_total)],['作者',fmt(s.authors)],['标签',fmt(s.tags)],
    ['合集',fmt(s.series)],['历史版本',fmt(s.versions)],
    ['当前文件',fmt(s.current_files)],['当前容量',bytes(s.current_storage_bytes)],
    ['历史文件',fmt(s.archived_files)],['历史容量',bytes(s.archive_storage_bytes)],
    ['同步来源',fmt(s.sync_sources)],['来源关联',fmt(s.source_links)]
  ]:[]
})
async function load(){
  if(disposed||loading.value)return
  loading.value=true
  try{
    const value=await api('/api/library/stats')
    if(disposed)return
    snapshot.value=value
    error.value=''
    if(pending.value&&value.updated_at!==previousUpdate)pending.value=false
  }catch(e){
    if(!disposed)error.value=e.message
  }finally{
    if(!disposed)loading.value=false
  }
}
async function refresh(){
  if(requesting.value||pending.value)return
  requesting.value=true
  try{
    previousUpdate=snapshot.value?.updated_at??null
    await api('/api/library/stats/refresh','POST')
    if(disposed)return
    pending.value=true
    deadline=Date.now()+210000
    await load()
  }catch(e){if(!disposed)error.value=e.message}
  finally{if(!disposed)requesting.value=false}
}
onMounted(()=>{
  load()
  timer=setInterval(()=>{
    if(disposed||document.hidden)return
    if(pending.value&&Date.now()>deadline){
      pending.value=false
      error.value='后台刷新仍未确认完成，可重新读取统计快照。'
      return
    }
    if(pending.value||!snapshot.value)load()
  },5000)
})
onUnmounted(()=>{disposed=true;clearInterval(timer)})
</script>
<template>
  <section aria-label="资源统计">
    <h2>资源统计</h2>
    <p class="muted">后台定时刷新；不影响登录、浏览或归档任务。</p>
    <div class="toolbar">
      <button @click="load" :disabled="loading">读取快照</button>
      <button @click="refresh" :disabled="requesting||pending">后台重新统计</button>
    </div>
    <p v-if="pending" role="status" class="muted">已提交后台刷新，仍可使用现有数据。</p>
    <p v-if="error" role="alert" class="error">统计暂不可用：{{error}}。{{snapshot?'正在显示上一次数据。':'首次统计可能尚未完成。'}}</p>
    <p v-if="loading&&!snapshot" class="muted">正在读取快照…</p>
    <template v-if="snapshot">
      <p class="muted">最后统计：{{new Date(snapshot.updated_at).toLocaleString()}} · {{snapshot.stale?'快照已过期，等待刷新':'快照有效'}}</p>
      <div class="metrics"><div v-for="[label,value] in metrics" :key="label" class="metric"><small>{{label}}</small><strong>{{value}}</strong></div></div>
      <h3>作品类型</h3>
      <div class="metrics"><div v-for="(count,key) in snapshot.works_by_type" :key="key" class="metric"><small>{{key}}</small><strong>{{fmt(count)}}</strong></div></div>
      <h3>归档状态</h3>
      <div class="metrics"><div v-for="(count,key) in snapshot.works_by_status" :key="key" class="metric"><small>{{key}}</small><strong>{{fmt(count)}}</strong></div></div>
    </template>
  </section>
</template>
