<script setup>
import {ref,onMounted,onBeforeUnmount} from 'vue'
import {api,query} from './api'
import RuntimeMonitor from './RuntimeMonitor.vue'
const status=ref(null),failures=ref(null),failureCursor=ref(0),audit=ref(null),auditCursor=ref(0),busy=ref(false),actionBusy=ref(false),error=ref(''),notice=ref('')
let disposed=false,timer,controller
async function load(){if(busy.value||disposed)return;busy.value=true;controller=new AbortController();try{const s=await api('/api/compression/status','GET',undefined,controller.signal);if(!disposed)status.value=s}catch(e){if(!disposed)error.value=e.message}finally{if(!disposed)busy.value=false}}
async function act(fn){if(actionBusy.value||disposed)return;actionBusy.value=true;error.value='';notice.value='';try{await fn();if(!disposed)await load()}catch(e){if(!disposed)error.value=e.message}finally{if(!disposed)actionBusy.value=false}}
function toggle(){return act(async()=>{const d=await api('/api/compression/'+(status.value.paused?'resume':'pause'),'POST');if(!disposed)status.value={...status.value,paused:d.paused}})}
async function readFailures(cursor=0){const d=await api(query('/api/compression/failures',{cursor,count:30}));if(!disposed){failures.value=d;failureCursor.value=cursor}}
function retry(id){return act(async()=>{const d=await api('/api/compression/failures/'+id+'/retry','POST');if(!disposed){notice.value=d.requeued?'已重新排队':'该失败任务已不存在或未能重新入队';await readFailures(0)}})}
function readAudit(cursor=0){return act(async()=>{const d=await api(query('/api/compression/audit',{after_id:cursor,limit:16}));if(!disposed){if(d.busy){notice.value='审计正在进行，请稍后重试';return}audit.value=d;auditCursor.value=cursor}})}
onMounted(()=>{load();timer=setInterval(()=>{if(!actionBusy.value)load()},10000)})
onBeforeUnmount(()=>{disposed=true;clearInterval(timer);controller?.abort()})
</script>
<template>
<div><div class="library-heading"><div><h1>压缩管理</h1><p class="muted">压缩队列独立于同步。图片读取会自动按需解码。</p></div><button :disabled="busy||actionBusy" @click="load">刷新</button></div>
<p v-if="error" class="error" role="alert">{{error}}</p><p v-if="notice" class="ok" role="status">{{notice}}</p>
<template v-if="status"><div class="control-card"><div><small>压缩消费</small><h2>{{status.paused?'已暂停':'运行中'}}</h2></div><button class="primary-action" :disabled="actionBusy||busy" @click="toggle">{{status.paused?'恢复压缩':'暂停压缩'}}</button></div>
<div class="metrics"><div v-for="[name,k] in [['新增任务','normal'],['历史回填','backfill'],['执行中','running'],['延迟','delayed'],['挂起失败','failed']]" :key="k" class="metric"><small>{{name}}</small><strong>{{status[k]}}</strong></div></div></template>
<RuntimeMonitor mode="compression"/>
<h3>挂起失败</h3><button :disabled="actionBusy" @click="act(()=>readFailures(0))">读取失败任务</button>
<div v-if="failures" class="panel"><div v-for="f in failures.items" :key="f.file_id" class="chapter-row"><div>文件 #{{f.file_id}}<small class="block">{{f.reason}}</small></div><button :disabled="actionBusy" @click="retry(f.file_id)">重试</button></div><p v-if="!failures.items.length">当前批次没有失败记录</p><div class="pager"><button :disabled="actionBusy||failureCursor===0" @click="act(()=>readFailures(0))">回到开头</button><button :disabled="actionBusy||!failures.next_cursor" @click="act(()=>readFailures(failures.next_cursor))">下批</button></div></div>
<h3>文件完整性审计</h3><p class="muted">按批读取登记文件，不删除原图或修改文件。</p><button :disabled="actionBusy" @click="readAudit(0)">开始审计</button>
<div v-if="audit" class="panel"><div v-for="f in audit.items" :key="f.file_id" class="chapter-row"><span>文件 #{{f.file_id}}</span><strong>{{f.state}}</strong></div><p v-if="!audit.items.length">没有更多文件</p><div class="pager"><button :disabled="actionBusy||auditCursor===0" @click="readAudit(0)">从头审计</button><button :disabled="actionBusy||audit.end||!audit.next_cursor" @click="readAudit(audit.next_cursor)">下一批</button></div></div></div>
</template>
