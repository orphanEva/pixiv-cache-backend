<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { api, query } from './api'
const props = defineProps({detail: Function})
const kind=ref('sync'), status=ref('running'), page=ref(1), cursor=ref('0'), previous=ref([])
const data=ref(null), error=ref(''), loading=ref(false), auto=ref(true), updated=ref('')
let timer, generation=0, disposed=false
const labels={queued:'待处理',running:'执行中',finalizing:'正在落库',retry_wait:'等待重试',succeeded:'任务成功',failed:'失败',dead:'死信'}
const statuses=computed(()=>kind.value==='sync'?['running','queued','succeeded','failed']:['running','queued','finalizing','retry_wait','succeeded','failed','dead'])
const rows=computed(()=>data.value?.items??[])
async function load(silent=false){
  if(silent && loading.value)return
  const token=++generation
  loading.value=true;error.value=''
  try {
    const d=await api(query('/api/dashboard/queues/'+kind.value, {status:status.value,...(kind.value==='sync'?{cursor:cursor.value}:{page:page.value,page_size:30})}))
    if(!disposed && token===generation){data.value=d;updated.value=new Date().toLocaleTimeString()}
  } catch(e){if(!disposed && token===generation)error.value=e.message}
  finally{if(!disposed && token===generation)loading.value=false}
}
function reset(){page.value=1;cursor.value='0';previous.value=[];data.value=null;load()}
function change(k){kind.value=k;status.value='running';reset()}
function next(){if(kind.value==='sync'){if(!data.value?.next_cursor)return;previous.value.push(cursor.value);cursor.value=data.value.next_cursor}else page.value++;data.value=null;load()}
function back(){if(kind.value==='sync'){if(!previous.value.length)return;cursor.value=previous.value.pop()}else page.value--;data.value=null;load()}
function name(j){return j.source?.author_name || j.source?.author_id || j.source?.remote_user_id || '来源已删除或未知'}
function sourceText(j){return (j.sources??[]).map(s=>s.type+' #'+s.remote_user_id+(s.author_name?' '+s.author_name:'')).join('、') || (j.source_ids??[]).join('、') || '手动或未知来源'}
onMounted(()=>{load();timer=setInterval(()=>{if(auto.value && !document.hidden && page.value===1 && cursor.value==='0')load(true)},10000)})
onUnmounted(()=>{disposed=true;generation++;clearInterval(timer)})
</script>
<template>
  <h2>同步与归档队列</h2>
  <p class="muted">同步源负责发现作者与作品，归档队列负责实际下载和落库。任务成功不代表所有章节都已下载。</p>
  <div class="toolbar">
    <button :class="{active:kind==='sync'}" @click="change('sync')">作者 / 同步源</button>
    <button :class="{active:kind==='archive'}" @click="change('archive')">小说 / 作品归档</button>
    <select v-model="status" @change="reset"><option value="">全部状态</option><option v-for="s in statuses" :key="s" :value="s">{{labels[s]}}</option></select>
    <button @click="reset">刷新并回首页</button>
    <label><input type="checkbox" v-model="auto">首页自动刷新（10 秒）</label>
    <small v-if="updated">更新于 {{updated}}</small>
  </div>
  <p v-if="error" class="error" role="alert">{{error}}</p>
  <p v-if="loading" class="muted">正在读取任务…</p>
  <p v-if="data" class="muted">历史保留约 {{Math.round(data.retention_seconds/86400*10)/10}} 天（以 Redis 实际保留为准）。{{kind==='sync'?'同步源按游标分批读取；本批无记录不代表全队列为空，仍可继续翻页。':'已下载历史可在作品库查看。'}}</p>
  <div class="table-wrap" v-if="data">
    <table>
      <thead><tr><th>状态</th><th v-if="kind==='sync'">同步来源 / 作者</th><th v-else>作品 / 作者</th><th>任务 ID</th><th>创建 / 开始 / 完成</th><th>进度 / 来源</th><th>尝试 / 错误</th><th>操作</th></tr></thead>
      <tbody><tr v-for="j in rows" :key="j.job_id">
        <td><span class="status" :data-status="j.status">{{labels[j.status]??j.status}}</span></td>
        <td v-if="kind==='sync'">{{name(j)}}<small class="block">{{j.source?.type??'未知'}} · 来源 #{{j.source_id}}</small></td>
        <td v-else>{{j.title||'标题尚未缓存'}}<small class="block">{{j.kind==='novel'?'小说':'插画/漫画'}} #{{j.pixiv_id}}</small><small class="block">{{j.author_name||j.author_id||'作者尚未缓存'}}</small></td>
        <td>{{j.job_id}}</td>
        <td><small class="block">{{j.created_at||'—'}}</small><small class="block">{{j.started_at||'—'}}</small><small class="block">{{j.finished_at||'—'}}</small></td>
        <td v-if="kind==='sync'"><span v-if="j.result?.skipped">本次跳过</span><span v-else-if="j.result?.complete===false">本次结束，尚未扫完</span><span v-else-if="j.result?.complete===true">扫描完成</span><span v-else>{{j.source?.continuation_pending?'有续扫检查点':'—'}}</span><small class="block" v-if="j.result?.archive_jobs!==undefined">投递 {{j.result.archive_jobs}} 项</small></td>
        <td v-else>{{sourceText(j)}}<small v-if="j.retry_at" class="block">重试：{{j.retry_at}}</small></td>
        <td>{{j.attempts??0}}<small class="block">{{j.error_type||'—'}}</small></td>
        <td><button @click="props.detail('队列任务详情',j)">详情</button></td>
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
