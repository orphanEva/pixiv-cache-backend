<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { api, query } from './api'
import ArchiveActivity from './ArchiveActivity.vue'
import ArchiveSubmit from './ArchiveSubmit.vue'
const props = defineProps({detail: Function})
const kind=ref('archive'), status=ref('running'), page=ref(1), cursor=ref('0'), previous=ref([])
const data=ref(null), error=ref(''), loading=ref(false), auto=ref(true), updated=ref('')
const lookup=ref(''), appliedLookup=ref(''), replayBusy=ref('')
let timer, generation=0, disposed=false
const ops=ref({pool:null,pressure:null,disk:null,circuit:null}), opsError=ref(''), opsLoading=ref(false)
const recovery=ref(null), recoveryCursor=ref('0'), recoveryBusy=ref(false), recoveryMessage=ref('')
const accountStates={starting:'认证中',ready:'就绪',busy:'执行中',auth_cooldown:'认证冷却',auth_failed:'认证失败',disabled:'已禁用',offline:'离线'}
function accountName(a){return a.index===0?'主账号':'子账号 '+a.index}
function gib(bytes){return bytes==null?'—':(bytes/1073741824).toFixed(1)+' GiB'}
function rate(a){return a.success_rate==null?'—':(a.success_rate*100).toFixed(1)+'%'}
async function loadOps(){
  if(opsLoading.value)return
  opsLoading.value=true
  const requests=[['pool','/api/dashboard/accounts/pool'],['pressure','/api/dashboard/queue-pressure'],['disk','/api/dashboard/storage-pressure'],['circuit','/api/dashboard/remote-circuit']]
  try{
    const results=await Promise.allSettled(requests.map(([,path])=>api(path)))
    if(disposed)return
    const next={}, errors=[]
    results.forEach((result,i)=>{const key=requests[i][0];next[key]=result.status==='fulfilled'?result.value:null;if(result.status==='rejected')errors.push(key)})
    ops.value=next
    opsError.value=errors.length?'部分运行指标不可用（后端版本或接口状态）：'+errors.join('、'):''
  }finally{opsLoading.value=false}
}
async function reviewRecovery(cursor='0'){
  if(recoveryBusy.value)return
  recoveryBusy.value=true;recovery.value=null;recoveryMessage.value=''
  try{
    const result=await api(query('/api/dashboard/queues/archive/recover-local',{dry_run:true,limit:100,cursor}),'POST')
    if(!disposed){recovery.value=result;recoveryCursor.value=cursor}
  }catch(e){if(!disposed)recoveryMessage.value=e.message}finally{recoveryBusy.value=false}
}
async function replayRecovery(){
  if(recoveryBusy.value||!recovery.value?.jobs?.length)return
  if(!window.confirm('确认重投本批已识别的本地数据库冲突任务？不会自动恢复权限或限流异常。'))return
  recoveryBusy.value=true
  try{
    const result=await api(query('/api/dashboard/queues/archive/recover-local',{dry_run:false,limit:100,cursor:recoveryCursor.value}),'POST')
    if(!disposed){recoveryMessage.value='本批已重投或去重 '+result.replayed+' 项';recovery.value=null;load();loadOps()}
  }catch(e){if(!disposed)recoveryMessage.value=e.message}finally{recoveryBusy.value=false}
}
const labels={queued:'待处理',running:'执行中',finalizing:'正在落库',retry_wait:'等待重试',succeeded:'任务成功',failed:'失败',dead:'死信'}
const statuses=computed(()=>kind.value==='sync'?['running','queued','succeeded','failed']:['running','queued','finalizing','retry_wait','succeeded','failed','dead'])
const rows=computed(()=>data.value?.items??[])
async function load(silent=false){
  if(silent && loading.value)return
  const token=++generation
  loading.value=true;error.value=''
  try {
    const d=await api(query('/api/dashboard/queues/'+kind.value, {status:status.value,...(kind.value==='sync'?{cursor:cursor.value}:{page:page.value,page_size:20,lookup:appliedLookup.value})}))
    if(!disposed && token===generation){data.value=d;updated.value=new Date().toLocaleTimeString()}
  } catch(e){if(!disposed && token===generation)error.value=e.message}
  finally{if(!disposed && token===generation)loading.value=false}
}
function reset(){page.value=1;cursor.value='0';previous.value=[];data.value=null;load()}
function change(k){kind.value=k;status.value='running';lookup.value='';appliedLookup.value='';reset()}
function searchId(){appliedLookup.value=lookup.value.trim();status.value='';reset()}
function clearId(){lookup.value='';appliedLookup.value='';reset()}
function submitted(id){lookup.value=id;searchId()}
async function replay(j){
  if(replayBusy.value||!window.confirm('重新投递原任务，保留原来源？'))return
  replayBusy.value=j.job_id;error.value=''
  try{const result=await api('/api/ops/jobs/'+encodeURIComponent(j.job_id)+'/replay','POST');if(!disposed){props.detail('重新投递结果',result);status.value='';reset()}}
  catch(e){if(!disposed)error.value=e.message}finally{replayBusy.value=''}
}
function next(){if(kind.value==='sync'){if(!data.value?.next_cursor)return;previous.value.push(cursor.value);cursor.value=data.value.next_cursor}else page.value++;data.value=null;load()}
function back(){if(kind.value==='sync'){if(!previous.value.length)return;cursor.value=previous.value.pop()}else page.value--;data.value=null;load()}
function name(j){return j.source?.author_name || j.source?.author_id || j.source?.remote_user_id || '来源已删除或未知'}
function sourceText(j){return (j.sources??[]).map(s=>s.type+' #'+s.remote_user_id+(s.author_name?' '+s.author_name:'')).join('、') || (j.source_ids??[]).join('、') || '手动或未知来源'}
onMounted(()=>{load();loadOps();timer=setInterval(()=>{if(auto.value && !document.hidden){loadOps();if(page.value===1 && cursor.value==='0')load(true)}},10000)})
onUnmounted(()=>{disposed=true;generation++;clearInterval(timer)})
</script>
<template>
  <h2>同步与归档队列</h2>
  <p class="muted">同步源负责发现作者与作品，归档队列负责实际下载和落库。任务成功不代表所有章节都已下载。</p>
  <ArchiveActivity :auto="auto"/>
  <section class="queue-ops" aria-label="归档运行中心">
    <div class="toolbar"><h3>运行中心</h3><button :disabled="opsLoading" @click="loadOps">刷新指标</button></div>
    <p class="muted" v-if="opsError">{{opsError}}</p>
    <div class="metrics">
      <div class="metric" v-if="ops.pressure"><small>归档积压（含等待重试）</small><strong>{{ops.pressure.backlog.toLocaleString()}}</strong><span :class="ops.pressure.paused?'error':'ok'">{{ops.pressure.paused?'同步生产暂停':'允许同步生产'}}</span><small class="block">高 / 低水位 {{ops.pressure.high}} / {{ops.pressure.low}}</small></div>
      <div class="metric" v-if="ops.disk"><small>磁盘可用容量</small><strong>{{gib(ops.disk.free_bytes)}}</strong><span :class="ops.disk.paused?'error':'ok'">{{ops.disk.paused?'空间不足，暂停领取':'空间正常'}}</span><small class="block">保留 {{gib(ops.disk.minimum_free_bytes)}} · 总容量 {{gib(ops.disk.total_bytes)}}</small></div>
      <div class="metric" v-if="ops.circuit"><small>共享远程状态</small><strong>{{({ready:'就绪',cooldown:'冷却',manual_pause:'暂停'})[ops.circuit.state]??ops.circuit.state}}</strong><small class="block">剩余冷却 {{Math.ceil((ops.circuit.cooldown_ms||0)/1000)}} 秒</small></div>
    </div>
    <div v-if="ops.pool" class="account-cards">
      <article v-for="a in ops.pool.accounts" :key="a.index" class="account-card">
        <div class="account-head"><strong>{{accountName(a)}}</strong><span class="status" :data-status="a.state==='busy'?'running':a.state==='ready'?'succeeded':a.state==='auth_failed'?'failed':a.state">{{accountStates[a.state]??a.state}}</span></div>
        <div class="account-stats"><div><small>成功</small><strong>{{a.metrics?.succeeded??'—'}}</strong></div><div><small>死信</small><strong>{{a.metrics?.dead??'—'}}</strong></div><div><small>成功率</small><strong>{{rate(a)}}</strong></div></div>
        <small class="block">重试 {{a.metrics?.retried??'—'}} · 认证延迟 {{a.metrics?.auth_deferred??'—'}}</small>
        <small class="block" v-if="a.current_job">当前任务 {{a.current_job.kind}} #{{a.current_job.pixiv_id}}</small>
      </article>
    </div>
    <p class="muted" v-if="ops.pool?.metrics_day_utc">统计日（UTC）：{{ops.pool.metrics_day_utc}}；升级后开始记录，不回填历史数据。</p>
    <div class="toolbar"><button :disabled="recoveryBusy" @click="reviewRecovery()">检查可恢复的数据库死信</button></div>
    <p v-if="recoveryMessage" class="muted" role="status">{{recoveryMessage}}</p>
    <div v-if="recovery" class="recovery-review">
      <p>本批识别 {{recovery.matches}} 项本地数据库异常，未执行重投。权限异常和远程限流不在此范围。</p>
      <small v-for="j in recovery.jobs" :key="j.job_id" class="block">{{j.kind}} #{{j.pixiv_id}} · {{j.error_type}}</small>
      <div class="toolbar"><button :disabled="recoveryBusy||!recovery.jobs?.length" @click="replayRecovery">确认重投本批</button><button :disabled="recoveryBusy||recovery.next_cursor==='0'" @click="reviewRecovery(recovery.next_cursor)">检查下一批</button></div>
    </div>
  </section>
  <div class="toolbar">
    <button :class="{active:kind==='sync'}" @click="change('sync')">作者 / 同步源</button>
    <button :class="{active:kind==='archive'}" @click="change('archive')">小说 / 作品归档</button>
    <select v-model="status" @change="reset"><option value="">全部状态</option><option v-for="s in statuses" :key="s" :value="s">{{labels[s]}}</option></select>
    <button @click="reset">刷新并回首页</button>
    <label><input type="checkbox" v-model="auto">首页自动刷新（10 秒）</label>
    <small v-if="updated">更新于 {{updated}}</small>
  </div>
  <ArchiveSubmit v-if="kind==='archive'" @submitted="submitted"/>
  <form v-if="kind==='archive'" class="toolbar" @submit.prevent="searchId">
    <input type="search" v-model.trim="lookup" placeholder="Pixiv 作品 ID / Redis 任务 ID" maxlength="32" pattern="(?:[1-9][0-9]{0,19}|[0-9a-fA-F]{32})?">
    <button :disabled="loading">精确搜索</button><button type="button" @click="clearId">清除</button>
  </form>
  <p v-if="data?.search_index_ready===false" class="muted">历史搜索索引正在初始化，当前结果可能不完整。</p>
  <p v-if="data?.search_limited" class="muted">此 ID 的历史索引超过 1000 条，当前仅展示有限结果。</p>
  <p v-if="error" class="error" role="alert">{{error}}</p>
  <p v-if="loading" class="muted">正在读取任务…</p>
  <p v-if="data" class="muted">历史保留约 {{Math.round(data.retention_seconds/86400*10)/10}} 天（以 Redis 实际保留为准）。{{kind==='sync'?'同步源按游标分批读取；本批无记录不代表全队列为空，仍可继续翻页。':'已下载历史可在作品库查看。'}}</p>
  <div class="table-wrap" v-if="data">
    <table class="responsive-table" role="table">
      <thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">状态</th><th scope="col" role="columnheader" v-if="kind==='sync'">同步来源 / 作者</th><th scope="col" role="columnheader" v-else>作品 / 作者</th><th scope="col" role="columnheader">任务 ID</th><th scope="col" role="columnheader">创建 / 开始 / 完成</th><th scope="col" role="columnheader">进度 / 来源</th><th scope="col" role="columnheader">尝试 / 错误</th><th scope="col" role="columnheader">操作</th></tr></thead>
      <tbody role="rowgroup"><tr role="row" v-for="j in rows" :key="j.job_id">
        <td role="cell" data-label="状态"><div class="cell-value"><span class="status" :data-status="j.status">{{labels[j.status]??j.status}}</span><small v-if="kind==='archive'" class="block">{{j.priority==='manual'?'手动优先':'普通'}} · {{j.execution_account||'未分配'}}</small></div></td>
        <td role="cell" data-label="同步来源 / 作者" v-if="kind==='sync'"><div class="cell-value">{{name(j)}}<small class="block">{{j.source?.type??'未知'}} · 来源 #{{j.source_id}}</small></div></td>
        <td role="cell" data-label="作品 / 作者" v-else><div class="cell-value">{{j.title||'标题尚未缓存'}}<small class="block">{{j.kind==='novel'?'小说':'插画/漫画'}} #{{j.pixiv_id}}</small><small class="block">{{j.author_name||j.author_id||'作者尚未缓存'}}</small></div></td>
        <td role="cell" data-label="任务 ID"><div class="cell-value">{{j.job_id}}</div></td>
        <td role="cell" data-label="创建 / 开始 / 完成"><div class="cell-value"><small class="block">{{j.created_at||'—'}}</small><small class="block">{{j.started_at||'—'}}</small><small class="block">{{j.finished_at||'—'}}</small></div></td>
        <td role="cell" data-label="进度 / 来源" v-if="kind==='sync'"><div class="cell-value"><span v-if="j.result?.skipped">本次跳过</span><span v-else-if="j.result?.complete===false">本次结束，尚未扫完</span><span v-else-if="j.result?.complete===true">扫描完成</span><span v-else>{{j.source?.continuation_pending?'有续扫检查点':'—'}}</span><small class="block" v-if="j.result?.archive_jobs!==undefined">投递 {{j.result.archive_jobs}} 项</small></div></td>
        <td role="cell" data-label="进度 / 来源" v-else><div class="cell-value">{{sourceText(j)}}<small v-if="j.retry_at" class="block">重试：{{j.retry_at}}</small></div></td>
        <td role="cell" data-label="尝试 / 错误"><div class="cell-value">{{j.attempts??0}}<small class="block">{{j.error_type||'—'}}</small><small v-if="j.dead_reason" class="block">{{j.dead_reason}}</small></div></td>
        <td role="cell" data-label="操作"><div class="cell-value"><button @click="props.detail('队列任务详情',j)">详情</button><button v-if="kind==='archive'&&['succeeded','dead','failed'].includes(j.status)&&!['PixivNotFoundError','PixivRestrictedError','ResourceCooldown'].includes(j.error_type)" :disabled="!!replayBusy" @click="replay(j)">重新投递</button></div></td>
      </tr></tbody>
    </table>
    <p v-if="!rows.length" class="muted">本批没有匹配任务。</p>
  </div>
  <div v-if="data" class="pager">
    <button :disabled="loading||(kind==='sync'?!previous.length:page<=1)" @click="back">上一批</button>
    <span v-if="kind==='sync'">本批 {{rows.length}} 条 · 第 {{previous.length+1}} 批</span>
    <span v-else>第 {{page}} / {{Math.max(1,data.pagination.pages)}} 页 · {{data.pagination.total}} 项</span>
    <button :disabled="loading||(kind==='sync'?!data.next_cursor:page>=data.pagination.pages)" @click="next">下一批</button>
  </div>
</template>
