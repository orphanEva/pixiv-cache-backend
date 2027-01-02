<script setup>
import {ref,onBeforeUnmount} from 'vue'
import {api,query} from './api'
import {requeuePath,canContinueRequeue,resultLabel} from './v10-contract'
const mode=ref('remote'),result=ref(null),offset=ref(0),busy=ref(false),working=ref(false),error=ref(''),notice=ref(''),progress=ref(null),resumeCursor=ref(null)
let disposed=false,generation=0,controller,stop=false
async function load(){const n=++generation;controller?.abort();controller=new AbortController();busy.value=true;error.value='';result.value=null;try{const d=await api(query('/api/resources',{mode:mode.value,offset:offset.value,limit:30}),'GET',undefined,controller.signal);if(n===generation&&!disposed)result.value=d}catch(e){if(n===generation&&!disposed)error.value=e.message}finally{if(n===generation&&!disposed)busy.value=false}}
function changeMode(){offset.value=0;progress.value=null;resumeCursor.value=null;notice.value='';load()}
function turn(delta){offset.value=delta===1?result.value.next_offset:Math.max(0,offset.value-30);load()}
async function bulk(resume=false){
 if(working.value||!window.confirm('将当前类别中可处理的资源分批重新入队？不会切换账号或恢复全局同步。'))return
 working.value=true;stop=false;error.value='';notice.value='';let cursor=resume?resumeCursor.value:null
 if(!resume)resumeCursor.value=null
 if(!resume||!progress.value)progress.value={queued:0,duplicate:0,scanned:0,batches:0,outcome:'处理中'}
 try{for(;;){
  if(disposed||stop)break
  const r=await api(requeuePath(mode.value,cursor),'POST')
  if(disposed)break
  progress.value={queued:progress.value.queued+(r.queued??0),duplicate:progress.value.duplicate+(r.duplicate??0),scanned:progress.value.scanned+(r.scanned??0),batches:progress.value.batches+1,outcome:resultLabel(r.outcome)}
  if(r.next_cursor!=null)resumeCursor.value=r.next_cursor
  else if(r.outcome==='complete')resumeCursor.value=null
  if(stop||!canContinueRequeue(r,cursor))break
  cursor=r.next_cursor
  await new Promise(resolve=>setTimeout(resolve,100))
 }
 if(!disposed){notice.value=stop?'已停止后续批次；已经提交的任务仍保留。':progress.value.outcome;offset.value=0;await load()}
 }catch(e){if(!disposed)error.value=e.message}finally{if(!disposed)working.value=false}
}
async function repair(row){if(working.value||!window.confirm('显式修复当前归档版本？'))return;working.value=true;notice.value='';error.value='';try{const d=await api('/api/resources/repair/'+row.resource_type+'/'+row.resource_id,'POST');if(!disposed){notice.value=resultLabel(d.outcome);await load()}}catch(e){if(!disposed)error.value=e.message}finally{if(!disposed)working.value=false}}
onBeforeUnmount(()=>{disposed=true;stop=true;generation++;controller?.abort()})
load()
</script>
<template>
<div><div class="library-heading"><div><h1>失效资源</h1><p class="muted">远端复查与本地修复分开处理，账号由后端选择。</p></div><button :disabled="busy||working" @click="load">刷新</button></div>
<div class="toolbar"><label>资源范围<select v-model="mode" :disabled="working" @change="changeMode"><option value="remote">远端复查</option><option value="local">本地修复</option></select></label><button class="primary-action" :disabled="working||busy" @click="bulk(false)">一键重新放入队列</button><button v-if="resumeCursor&&!working" :disabled="busy" @click="bulk(true)">从上次断点继续</button><button v-if="working&&progress" @click="stop=true">停止后续批次</button></div>
<p v-if="error" class="error" role="alert">{{error}}</p><p v-if="notice" class="ok" role="status">{{notice}}</p>
<div v-if="progress" class="metrics"><div v-for="[name,k] in [['已排队','queued'],['已存在','duplicate'],['扫描数','scanned'],['批次','batches']]" :key="k" class="metric"><small>{{name}}</small><strong>{{progress[k]}}</strong></div></div><p v-if="progress" class="muted">{{progress.outcome}}</p>
<p v-if="busy">读取资源…</p><div v-if="result?.items?.length" class="table-wrap"><table class="responsive-table"><thead><tr><th>作品</th><th>范围</th><th>状态 / 错误</th><th>次数</th><th>操作</th></tr></thead><tbody><tr v-for="r in result.items" :key="r.resource_type+':'+r.resource_id+':'+r.scope"><td data-label="作品"><div class="cell-value">{{r.title||'#'+r.resource_id}}<small class="block">{{r.resource_type}} · {{r.resource_id}}</small></div></td><td data-label="范围"><div class="cell-value">{{r.scope}}</div></td><td data-label="状态"><div class="cell-value">{{r.status}}<small class="block">{{r.last_error_type}}</small></div></td><td data-label="次数"><div class="cell-value">失败 {{r.failure_count??0}} / 缺失 {{r.missing_count??0}}</div></td><td data-label="操作"><div class="cell-value"><button v-if="mode==='local'&&r.archived&&r.dispatchable&&['novel','illust'].includes(r.resource_type)" :disabled="working" @click="repair(r)">修复当前版本</button><small v-else>{{r.dispatchable?'可批量入队':'不可直接入队'}}</small></div></td></tr></tbody></table></div>
<p v-if="result&&!result.items.length">暂无资源</p><div v-if="result" class="pager"><button :disabled="working||busy||offset===0" @click="turn(-1)">上一页</button><span>第 {{offset/30+1}} 页</span><button :disabled="working||busy||result.next_offset==null" @click="turn(1)">下一页</button></div></div>
</template>
