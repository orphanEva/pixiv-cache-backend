<script setup>
import { ref, onMounted, onUnmounted } from 'vue'
import { api, query } from './api'
const data=ref(null), kind=ref(''), state=ref(''), search=ref(''), page=ref(1)
const loading=ref(false), busy=ref(''), error=ref(''), notice=ref('')
let generation=0, disposed=false
const kinds={author:'作者',novel:'小说',illust:'插画 / 漫画 / 动图',novel_series:'小说合集',manga_series:'漫画合集'}
const states={suspected_missing:'疑似不存在',long_unavailable:'长期不可用',restricted:'访问受限',recovered:'已恢复'}
function key(row){return [row.resource_type,row.resource_id,row.scope].join(':')}
function date(v){if(!v)return '—';const d=new Date(/[zZ]|[+-]\d\d:\d\d$/.test(v)?v:v+'Z');return Number.isNaN(d.valueOf())?v:d.toLocaleString()}
async function load(reset=false){
  if(reset)page.value=1
  const token=++generation;loading.value=true;error.value=''
  try{
    const result=await api(query('/api/dashboard/resources',{kind:kind.value,state:state.value,q:search.value.trim(),page:page.value,page_size:50}))
    if(!disposed&&token===generation)data.value=result
  }catch(e){if(!disposed&&token===generation)error.value=e.message}
  finally{if(!disposed&&token===generation)loading.value=false}
}
async function recheck(row){
  if(busy.value||!row.can_recheck)return
  if(!window.confirm('使用原主账号提交一次复查？不会切换账号、解除访问限制或自动收藏。'))return
  busy.value=key(row);notice.value='';error.value=''
  try{
    const r=await api('/api/dashboard/resources/recheck','POST',{
      resource_type:row.resource_type,resource_id:row.resource_id,scope:row.scope})
    if(!disposed){notice.value='已提交复查任务 '+r.job_id+'，需等待调度及远程冷却。';await load()}
  }catch(e){if(!disposed)error.value=e.message}
  finally{busy.value=''}
}
function step(n){page.value+=n;load()}
onMounted(()=>load())
onUnmounted(()=>{disposed=true;generation++})
</script>
<template>
  <h2>失效资源中心</h2>
  <p class="muted">保留曾经发现的作者、作品与合集线索。404 不等于永久删除；403 和账号范围分别记录。记录恢复后继续保留历史线索。</p>
  <p v-if="error" class="error" role="alert">{{error}}</p>
  <p v-if="notice" class="ok" role="status">{{notice}}</p>
  <p v-if="loading" class="muted">正在读取…</p>
  <div v-if="data && !data.enabled" class="panel">
    <h3>功能尚未启用</h3>
    <p>请先执行后端的 <code>sql/upgrades/v9_resource_status.sql</code>，然后设置 <code>RESOURCE_STATUS_ENABLED=true</code> 并重建后端容器。</p>
    <button @click="load()">刷新</button>
  </div>
  <template v-if="data?.enabled">
    <div class="metrics">
      <div class="metric" v-for="(label,value) in states" :key="value"><small>{{label}}</small><strong>{{data.counts[value]??0}}</strong></div>
    </div>
    <form class="toolbar" @submit.prevent="load(true)">
      <select v-model="kind" @change="load(true)"><option value="">所有资源类型</option><option v-for="(label,value) in kinds" :value="value" :key="value">{{label}}</option></select>
      <select v-model="state" @change="load(true)"><option value="">所有状态</option><option v-for="(label,value) in states" :value="value" :key="value">{{label}}</option></select>
      <input type="search" v-model="search" maxlength="128" placeholder="作品 / 作者 ID、标题、作者名">
      <button type="submit" :disabled="loading">查询</button><button type="button" @click="load()" :disabled="loading">刷新</button>
    </form>
    <div class="table-wrap"><table class="responsive-table" role="table">
      <thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">类型 / 资源</th><th scope="col" role="columnheader">观察范围 / 状态</th><th scope="col" role="columnheader">归档线索</th><th scope="col" role="columnheader">失败检查</th><th scope="col" role="columnheader">检查时间</th><th scope="col" role="columnheader">操作</th></tr></thead>
      <tbody role="rowgroup"><tr role="row" v-for="row in data.items" :key="key(row)">
        <td role="cell" data-label="类型 / 资源"><div class="cell-value"><strong>{{row.title||row.author_name||'标题未知'}}</strong><small class="block">{{kinds[row.resource_type]}} #{{row.resource_id}}</small><small v-if="row.author_id" class="block">{{row.author_name||'作者'}} #{{row.author_id}}</small></div></td>
        <td role="cell" data-label="观察范围 / 状态"><div class="cell-value"><span class="status" :data-status="row.status==='recovered'?'succeeded':row.status==='restricted'?'failed':'retry_wait'">{{states[row.status]}}</span><small class="block">{{row.scope==='legacy:unknown'?'历史记录 · 身份未知':row.scope}}</small><small class="block">{{row.last_error_type||'—'}}</small></div></td>
        <td role="cell" data-label="归档线索"><div class="cell-value">{{row.archived?'已有本地归档':'仅保留线索'}}<small class="block">来源 {{row.source_ids?.join('、')||'—'}}</small><small class="block">合集 {{row.series_refs?.join('、')||'—'}}</small></div></td>
        <td role="cell" data-label="失败检查"><div class="cell-value">{{row.failure_count}} 次<small class="block">间隔 404：{{row.missing_count}}</small></div></td>
        <td role="cell" data-label="检查时间"><div class="cell-value"><small class="block">首次失败 {{date(row.first_failed_at)}}</small><small class="block">最近失败 {{date(row.last_failed_at)}}</small><small class="block">最后成功 {{date(row.last_seen_at)}}</small><small class="block">下次允许 {{date(row.next_check_at)}}</small></div></td>
        <td role="cell" data-label="操作"><div class="cell-value"><button v-if="row.can_recheck" :disabled="!!busy" @click="recheck(row)">{{busy===key(row)?'提交中…':'提交复查'}}</button><small v-else>仅保留 / 已恢复</small></div></td>
      </tr></tbody>
    </table></div>
    <p class="muted" v-if="!data.items.length">当前筛选下没有记录。</p>
    <div class="pager"><button :disabled="loading||page<=1" @click="step(-1)">上一页</button><span>第 {{page}} / {{Math.max(1,data.pagination.pages)}} 页 · {{data.pagination.total}} 条观察记录</span><button :disabled="loading||page>=data.pagination.pages" @click="step(1)">下一页</button></div>
    <p class="muted">同一资源可能有多个账号范围的观察记录。只有原主账号范围允许从本页复查；停用的订阅不会被自动重新启用。现有归档内容仍受原访问规则约束。</p>
  </template>
</template>
