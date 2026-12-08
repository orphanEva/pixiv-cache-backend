<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { api } from './api'
const props=defineProps({auto:{type:Boolean,default:true}})
const data=ref(null), error=ref(''), loading=ref(false), chartMode=ref('versions')
const categories=[['novel','小说','本 / 章节'],['illust','插画','作品'],['manga','漫画','作品'],['ugoira','动图','作品']]
let timer, disposed=false
const recent=computed(()=>data.value?.recent)
const history=computed(()=>data.value?.history??[])
const peak=computed(()=>Math.max(1,...history.value.map(b=>b[chartMode.value]||0)))
const historyTotal=computed(()=>history.value.reduce((sum,b)=>sum+(b[chartMode.value]||0),0))
const fmt=n=>Number(n??0).toLocaleString('zh-CN')
function bytes(value){
  let n=Number(value??0), i=0
  const units=['B','KiB','MiB','GiB','TiB']
  while(n>=1024&&i<units.length-1){n/=1024;i++}
  return n.toLocaleString('zh-CN',{maximumFractionDigits:i?2:0})+' '+units[i]
}
function time(value){
  if(!value)return '—'
  return new Date(value).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',second:'2-digit'})
}
function height(value){return 100*(Number(value)||0)/peak.value+'%'}
function barLabel(bucket){
  return time(bucket.start_at)+' – '+time(bucket.end_at)+'：'+
    (chartMode.value==='versions'?fmt(bucket.versions)+' 个归档版本':bytes(bucket.size_bytes))
}
async function load(){
  if(loading.value||disposed)return
  loading.value=true
  try{
    const value=await api('/api/dashboard/archive-activity')
    if(!disposed){data.value=value;error.value=''}
  }catch(e){if(!disposed)error.value=e.message}
  finally{if(!disposed)loading.value=false}
}
function visible(){if(props.auto&&!document.hidden)load()}
onMounted(()=>{
  load()
  timer=setInterval(visible,5000)
  document.addEventListener('visibilitychange',visible)
})
onUnmounted(()=>{
  disposed=true
  clearInterval(timer)
  document.removeEventListener('visibilitychange',visible)
})
</script>
<template>
  <section class="archive-activity" aria-label="实时归档看板">
    <div class="toolbar activity-heading">
      <div><h3>实时归档看板</h3><small>滚动最近 60 秒 · {{auto?'每 5 秒自动刷新':'自动刷新已关闭'}}</small></div>
      <button @click="load" :disabled="loading">刷新</button>
    </div>
    <p v-if="error" class="error" role="alert">统计暂不可用：{{error}}。{{data?'下方为上一次读取的指标，不是当前实时值。':'请检查后端版本和 Redis 连接。'}}</p>
    <p v-if="!data&&!error" class="muted">正在读取归档活动…</p>
    <template v-if="recent">
      <div class="activity-top">
        <div class="activity-total"><small>最近一分钟写入归档</small><strong>{{bytes(recent.size_bytes)}}</strong><small>已登记的文件大小合计</small></div>
        <div class="activity-total"><small>成功保存版本</small><strong>{{fmt(recent.versions)}} <span>个</span></strong><small>首次归档 {{fmt(recent.new_works)}} · 更新 {{fmt(recent.updated_versions)}}</small></div>
        <div class="activity-total"><small>保存文件</small><strong>{{fmt(recent.files)}} <span>个</span></strong><small>图片 {{fmt(recent.image_files)}} · 视频 {{fmt(recent.video_files)}}</small></div>
      </div>
      <div class="activity-types">
        <article v-for="[kind,label,unit] in categories" :key="kind" class="activity-kind" :data-kind="kind">
          <small>{{label}}</small>
          <strong>{{fmt(recent.by_type[kind]?.versions)}} <span>{{unit}}</span></strong>
          <small>{{bytes(recent.by_type[kind]?.size_bytes)}}</small>
          <small v-if="kind==='manga'||kind==='illust'">图片 {{fmt(recent.by_type[kind]?.image_files)}} 张</small>
          <small v-else-if="kind==='ugoira'">MP4 {{fmt(recent.by_type[kind]?.preview_files)}} 个（含单独生成）</small>
          <small v-else>首次 {{fmt(recent.by_type[kind]?.new_works)}} · 更新 {{fmt(recent.by_type[kind]?.updated_versions)}}</small>
        </article>
      </div>
      <div class="activity-chart-head">
        <div><strong>最近 {{data.history_minutes}} 分钟</strong><small class="block">合计 {{chartMode==='versions'?fmt(historyTotal)+' 个版本':bytes(historyTotal)}}</small></div>
        <div class="toolbar activity-chart-switch">
          <button :class="{active:chartMode==='versions'}" @click="chartMode='versions'">作品</button>
          <button :class="{active:chartMode==='size_bytes'}" @click="chartMode='size_bytes'">数据量</button>
        </div>
      </div>
      <div class="activity-chart" role="group" aria-label="每分钟归档趋势">
        <div class="activity-column" v-for="(bucket,index) in history" :key="index" :title="barLabel(bucket)" :aria-label="barLabel(bucket)">
          <div class="activity-track"><div class="activity-bar" :class="{'is-recent':index===history.length-1}" :style="{height:height(bucket[chartMode])}"></div></div>
          <small>{{index===0?'15分钟前':index===history.length-1?'最近1分':''}}</small>
        </div>
      </div>
      <p class="muted activity-note">更新于 {{time(data.as_of)}}。仅统计新版运行后成功提交的归档版本与生成文件，不含缓存命中、未变化检查或失败下载；数据量不是网络流量或磁盘净增长。统计为短期运行指标，Redis 故障可能漏记。</p>
      <p v-if="data.may_be_truncated" class="error">记录已达保留上限，统计可能不完整。</p>
    </template>
  </section>
</template>
