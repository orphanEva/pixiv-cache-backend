<script setup>
import { ref, onMounted, onUnmounted } from 'vue'
import { api, query } from './api'
import { submitRecheckPages } from './resource-requeue.js'
const data=ref(null), kind=ref(''), state=ref(''), scope=ref(''), search=ref(''), page=ref(1)
const selected=ref(new Map()), panel=ref(false), range=ref('all'), priority=ref('normal'), account=ref(''), accounts=ref([]), accountLoading=ref(false), totals=ref(null), stopRequested=ref(false)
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
    const result=await api(query('/api/dashboard/resources',{kind:kind.value,state:state.value,scope:scope.value,q:search.value.trim(),page:page.value,page_size:50}))
    if(!disposed&&token===generation)data.value=result
  }catch(e){if(!disposed&&token===generation)error.value=e.message}
  finally{if(!disposed&&token===generation)loading.value=false}
}
function rowKey(row){return {resource_type:row.resource_type,resource_id:row.resource_id,scope:row.scope}}
function toggle(row,checked){
  const next=new Map(selected.value)
  if(checked){if(next.size>=1000&&!next.has(key(row))){error.value='最多勾选 1000 条，请使用筛选或全部范围。';return}next.set(key(row),rowKey(row))}
  else next.delete(key(row))
  selected.value=next
}
function selectPage(checked){for(const row of data.value?.items||[])if(row.status!=='recovered')toggle(row,checked)}
async function openBulk(mode='all',row=null){
  if(busy.value||accountLoading.value)return
  if(row){selected.value=new Map([[key(row),rowKey(row)]])}
  range.value=mode;account.value='';priority.value='normal';totals.value=null;panel.value=true;error.value=''
  accountLoading.value=true
  try{const result=await api('/api/dashboard/resources/recheck/accounts');if(!disposed)accounts.value=result.accounts||[]}
  catch(e){if(!disposed){error.value=e.message;accounts.value=[]}}
  finally{accountLoading.value=false}
}
const countLabels={observations:'观察记录',resources:'去重资源',queued:'新任务',merged:'已有任务合并',skipped_account_ineligible:'账号不符合条件',skipped_active_conflict:'已有任务执行账号/状态冲突',skipped_no_subscription:'未启用订阅',skipped_invalid:'无效资源'}
async function submitBulk(){
  if(busy.value||accountLoading.value)return
  if(range.value==='selected'&&!selected.value.size){error.value='请先勾选资源';return}
  if(range.value==='filtered'&&state.value==='recovered'){error.value='已恢复资源不需要重新复查';return}
  const payload={priority:priority.value,account_user_id:account.value||null,limit:200}
  if(range.value==='selected')payload.keys=[...selected.value.values()]
  if(range.value==='filtered')Object.assign(payload,{kind:kind.value||null,state:state.value||null,scope:scope.value||null,q:search.value.trim()||null})
  if(!window.confirm('将所选范围内的失效资源分批提交到任务队列？不会自动收藏或解除访问限制。'))return
  busy.value='bulk';notice.value='';error.value='';totals.value={};stopRequested.value=false
  try{
    await submitRecheckPages(api,payload,counts=>{if(!disposed)totals.value=counts},()=>stopRequested.value||disposed)
    if(!disposed){notice.value=stopRequested.value?'已停止后续批次，已提交任务继续执行。':'批量提交完成，任务将在队列中等待执行。';await load()}
  }catch(e){if(!disposed)error.value=e.message+'；之前成功的批次不会撤销，可重新提交（队列会去重）。'}
  finally{busy.value=''}
}
function step(n){page.value+=n;load()}
onMounted(()=>load())
onUnmounted(()=>{disposed=true;stopRequested.value=true;generation++})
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
      <select v-model="scope" @change="load(true)"><option value="">所有观察账号</option><option v-for="s in data.scopes||[]" :key="s" :value="s">{{s}}</option></select>
      <input type="search" v-model="search" maxlength="128" placeholder="作品 / 作者 ID、标题、作者名">
      <button type="submit" :disabled="loading">查询</button><button type="button" @click="load()" :disabled="loading">刷新</button>
    </form>
    <div class="toolbar"><button type="button" :disabled="!!busy" @click="openBulk()">批量重新入队</button><button type="button" :disabled="!!busy||!selected.size" @click="openBulk('selected')">重新入队已选（{{selected.size}}）</button><button type="button" :disabled="!!busy||!selected.size" @click="selected=new Map()">清空选择</button></div>
    <section v-if="panel" class="panel" aria-label="批量重新入队">
      <h3>批量重新入队</h3>
      <p class="muted">同一作品只提交一次；指定账号不符合原有权限条件时跳过。作者和合集使用主账号的同步队列。</p>
      <div class="toolbar">
        <label>资源范围 <select v-model="range" :disabled="!!busy"><option value="all">全部失效资源</option><option value="filtered">当前筛选条件</option><option value="selected">已选 {{selected.size}} 条</option></select></label>
        <label>执行账号 <select v-model="account" :disabled="!!busy||accountLoading"><option value="">自动分发</option><option v-for="a in accounts" :key="a.user_id" :value="a.user_id" :disabled="!a.enabled">{{a.index===0?'主账号':'辅助账号 '+a.index}} · {{a.user_id}}{{a.enabled?'':'（已停用）'}}</option></select></label>
        <label>优先级 <select v-model="priority" :disabled="!!busy"><option value="normal">普通队列</option><option value="manual">优先队列</option></select></label>
      </div>
      <div class="toolbar">
        <button :disabled="!!busy||accountLoading" @click="submitBulk">{{busy?'提交中…':'确认入队'}}</button>
        <button v-if="busy" :disabled="stopRequested" @click="stopRequested=true">停止后续批次</button>
        <button v-else @click="panel=false">关闭</button>
      </div>
      <div v-if="totals" class="metrics" role="status"><div v-for="(label,name) in countLabels" :key="name" class="metric"><small>{{label}}</small><strong>{{totals[name]||0}}</strong></div></div>
    </section>
    <div class="table-wrap"><table class="responsive-table" role="table">
      <thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader"><label><input type="checkbox" :checked="data.items.some(r=>r.status!=='recovered')&&data.items.filter(r=>r.status!=='recovered').every(r=>selected.has(key(r)))" :disabled="!!busy" @change="selectPage($event.target.checked)"> 本页</label></th><th scope="col" role="columnheader">类型 / 资源</th><th scope="col" role="columnheader">观察范围 / 状态</th><th scope="col" role="columnheader">归档线索</th><th scope="col" role="columnheader">失败检查</th><th scope="col" role="columnheader">检查时间</th><th scope="col" role="columnheader">操作</th></tr></thead>
      <tbody role="rowgroup"><tr role="row" v-for="row in data.items" :key="key(row)">
        <td role="cell" data-label="选中"><input type="checkbox" :aria-label="'选择资源 '+row.resource_id" :checked="selected.has(key(row))" :disabled="!!busy||row.status==='recovered'" @change="toggle(row,$event.target.checked)"></td>
        <td role="cell" data-label="类型 / 资源"><div class="cell-value"><strong>{{row.title||row.author_name||'标题未知'}}</strong><small class="block">{{kinds[row.resource_type]}} #{{row.resource_id}}</small><small v-if="row.author_id" class="block">{{row.author_name||'作者'}} #{{row.author_id}}</small></div></td>
        <td role="cell" data-label="观察范围 / 状态"><div class="cell-value"><span class="status" :data-status="row.status==='recovered'?'succeeded':row.status==='restricted'?'failed':'retry_wait'">{{states[row.status]}}</span><small class="block">{{row.scope==='legacy:unknown'?'历史记录 · 身份未知':row.scope}}</small><small class="block">{{row.last_error_type||'—'}}</small></div></td>
        <td role="cell" data-label="归档线索"><div class="cell-value">{{row.archived?'已有本地归档':'仅保留线索'}}<small class="block">来源 {{row.source_ids?.join('、')||'—'}}</small><small class="block">合集 {{row.series_refs?.join('、')||'—'}}</small></div></td>
        <td role="cell" data-label="失败检查"><div class="cell-value">{{row.failure_count}} 次<small class="block">间隔 404：{{row.missing_count}}</small></div></td>
        <td role="cell" data-label="检查时间"><div class="cell-value"><small class="block">首次失败 {{date(row.first_failed_at)}}</small><small class="block">最近失败 {{date(row.last_failed_at)}}</small><small class="block">最后成功 {{date(row.last_seen_at)}}</small><small class="block">下次允许 {{date(row.next_check_at)}}</small></div></td>
        <td role="cell" data-label="操作"><div class="cell-value"><button v-if="row.status!=='recovered'" :disabled="!!busy" @click="openBulk('selected',row)">提交复查</button><small v-else>已恢复</small></div></td>
      </tr></tbody>
    </table></div>
    <p class="muted" v-if="!data.items.length">当前筛选下没有记录。</p>
    <div class="pager"><button :disabled="loading||page<=1" @click="step(-1)">上一页</button><span>第 {{page}} / {{Math.max(1,data.pagination.pages)}} 页 · {{data.pagination.total}} 条观察记录</span><button :disabled="loading||page>=data.pagination.pages" @click="step(1)">下一页</button></div>
    <p class="muted">同一资源可能有多个账号范围的观察记录。复查结果按实际执行账号的观察范围记录；停用的订阅不会被自动重新启用。现有归档内容仍受原访问规则约束。</p>
  </template>
</template>
