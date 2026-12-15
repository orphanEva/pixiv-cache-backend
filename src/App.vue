<script setup>
import { ref, computed, onBeforeUnmount } from 'vue'
import { api,query,setKey } from './api'
import QueueCenter from './QueueCenter.vue'
import ArchiveActivity from './ArchiveActivity.vue'
import ArchiveSubmit from './ArchiveSubmit.vue'
import ResourceCenter from './ResourceCenter.vue'
import LibraryBrowser from './LibraryBrowser.vue'
const nav={library:'资料库',authors:'作者',series:'合集索引',overview:'系统概览',sources:'同步来源',relations:'作者关系',queues:'任务队列',resources:'失效资源',works:'归档明细',jobs:'归档任务',media:'媒体任务',ai:'AI 处理',logs:'运行日志'}
const browserKey=ref(0)
const mobileMore=ref(false)
const mobilePrimary=[['library','资料库','▤'],['authors','作者','♙'],['queues','队列','≡']]
const mobileExtra=Object.entries(nav).filter(([key])=>!mobilePrimary.some(([id])=>id===key))
const isExtraView=computed(()=>mobileExtra.some(([key])=>key===view.value))
const password=ref(''),logged=ref(false),view=ref('library'),error=ref(''),notice=ref(''),busy=ref(false)
const page=ref(1),q=ref(''),type=ref(''),status=ref(''),author=ref(''),series=ref(''),seriesType=ref(''),body=ref(false),component=ref('api'),level=ref('')
const data=ref(null), selected=ref([]),annotation=ref('manual'),audio=ref('manual'),modal=ref(null),detailTitle=ref(''),detailBody=ref('')
let generation=0,authGeneration=0
const detail=(title,value)=>{detailTitle.value=title;detailBody.value=typeof value==='string'?value:JSON.stringify(value,null,2);if(!modal.value?.open)modal.value?.showModal()}
const size=30
const rows=computed(()=>data.value?.items??[])
const pagination=computed(()=>data.value?.pagination)
const typeOptions=computed(()=>view.value==='series'?['novel','manga']:['novel','manga','illust','ugoira'])
const baseParams=()=>({page:page.value,page_size:size,q:q.value})
const bytes=n=>Number.isFinite(n)?(n/1073741824).toFixed(2)+' GiB':'—'
const metrics=computed(()=>{const s=data.value?.stats??{},o=data.value?.ops??{};return [['作品',s.works_total],['小说',s.works_by_type?.novel??0],['作者',s.authors],['合集',s.series],['归档容量',bytes(s.archive_storage_bytes)],['剩余空间',bytes(o.storage?.free_bytes)],['MySQL',o.checks?.mysql?'正常':'异常'],['Redis',o.checks?.redis?'正常':'异常'],['Schema',o.schema?.actual]]})
async function load(){
  if(!logged.value||['queues','library','resources'].includes(view.value))return
  const token=++generation,v=view.value
  busy.value=true;error.value='';selected.value=[]
  try {
    let d
    if(v==='overview'){const [stats,ops]=await Promise.all([api('/api/library/stats'),api('/api/ops/status')]);d={stats,ops}}
    else if(v==='works')d=await api(query('/api/library/works',{...baseParams(),type:type.value,author_id:author.value,series_id:series.value,series_type:seriesType.value,search_novel_text:body.value}))
    else if(v==='authors'||v==='series')d=await api(query('/api/library/'+v,{...baseParams(),...(v==='series'?{type:type.value}:{})}))
    else if(v==='sources'){const list=(await api('/api/sync/sources')).sources??[];d={items:list.slice((page.value-1)*size,page.value*size),pagination:{page:page.value,total:list.length,pages:Math.ceil(list.length/size)}}}
    else if(v==='relations')d=await api(query('/api/sync/author-relations',{page:page.value,page_size:size}))
    else if(v==='jobs'||v==='media')d=await api(query(v==='jobs'?'/api/ops/jobs':'/api/media-jobs',{page:page.value,page_size:size,status:status.value,...(v==='jobs'?{lookup:q.value.trim()}:{})}))
    else if(v==='ai'){const [settings,requests]=await Promise.all([api('/api/dashboard/ai/settings'),api(query('/api/dashboard/ai/requests',{page:page.value,page_size:size}))]);d={...requests,settings}}
    else if(v==='logs')d=await api(query('/api/dashboard/logs',{component:component.value,level:level.value,limit:100}))
    if(token===generation&&logged.value){data.value=d;if(v==='ai'){annotation.value=d.settings.annotation_mode;audio.value=d.settings.audio_mode}}
  }catch(e){if(token===generation){data.value=null;error.value=e.message}}finally{if(token===generation)busy.value=false}
}
function go(v,filters={}){mobileMore.value=false;if(window.matchMedia('(max-width: 760px)').matches)window.scrollTo({top:0,behavior:'auto'});generation++;if(v==='library')browserKey.value++;busy.value=false;view.value=v;page.value=1;q.value='';type.value=filters.type??'';status.value='';author.value=filters.author??'';series.value=filters.series??'';seriesType.value=filters.seriesType??'';body.value=false;data.value=null;selected.value=[];error.value='';notice.value='';load()}
function search(){page.value=1;load()}
function turn(n){page.value+=n;load()}
async function login(){const token=++authGeneration;setKey(password.value);password.value='';error.value='';busy.value=true;try{await api('/api/library/stats');if(token===authGeneration){logged.value=true;go('library')}}catch(e){if(token===authGeneration){setKey('');error.value=e.message;busy.value=false}}}
function logout(){mobileMore.value=false;authGeneration++;generation++;setKey('');logged.value=false;busy.value=false;data.value=null;selected.value=[];password.value='';error.value='';notice.value='';detailBody.value='';modal.value?.close()}
onBeforeUnmount(logout)
async function run(fn,message){const token=authGeneration;try{if(message&&!window.confirm(message))return;await fn(token)}catch(e){if(token===authGeneration)error.value=e.message}}
async function show(path,title){const token=authGeneration;const value=await api(path);if(logged.value&&token===authGeneration)detail(title,value)}
async function mutate(path,method='POST',payload,refresh=true){const token=authGeneration;const value=await api(path,method,payload);if(logged.value&&token===authGeneration){detail('操作结果',value);if(refresh)await load()}}
const wp=w=>'/api/library/works/'+encodeURIComponent(w.pixiv_id)
const kind=w=>w.type==='novel'?'novel':'illust'
const workLink=(w,suffix='',extra={})=>query(wp(w)+suffix,{kind:kind(w),...extra})
function selectAll(){selected.value=rows.value.filter(w=>w.type==='novel'&&w.accessible).map(w=>w.pixiv_id)}
function stage(action){if(!selected.value.length){error.value='请先勾选可用小说';return}return run(()=>mutate('/api/dashboard/ai/requests','POST',{action,work_ids:[...selected.value]},false),'登记 '+selected.value.length+' 部小说的 AI 请求？本阶段不会执行模型。')}
function saveModes(){return run(()=>mutate('/api/dashboard/ai/settings','PUT',{annotation_mode:annotation.value,audio_mode:audio.value}))}
const taskPath=j=>(view.value==='media'?'/api/media-jobs/':'/api/ops/jobs/')+encodeURIComponent(j.job_id)+(view.value==='media'?'/retry':'/replay')
</script>
<template>
<header><div><strong>Amore Library</strong><small>私人多媒体资料库</small></div><span id="connection">{{logged?'已连接':'未登录'}}</span><button v-if="logged" @click="logout">退出</button></header>
<main :class="{'app-shell':logged}">
<section v-if="!logged" id="login" class="panel"><h1>连接私人资料库</h1><p>API Key 仅保存在当前页面内存，不写入浏览器存储。</p><form @submit.prevent="login"><label>API Key <input v-model="password" type="password" required minlength="32" autocomplete="off"></label><button :disabled="busy">登录</button></form><p class="muted">请通过可信内网或 HTTPS 使用。</p><p class="error" role="alert">{{error}}</p></section>
<template v-else>
<nav class="app-nav" aria-label="桌面资料库导航"><button v-for="(label,k) in nav" :key="k" :class="{active:view===k}" :aria-current="view===k?'page':undefined" @click="go(k)">{{label}}</button></nav>
<div class="mobile-navigation" @keydown.esc="mobileMore=false">
  <div v-if="mobileMore" id="mobile-more-menu" class="mobile-more-menu">
    <div class="mobile-more-heading"><strong>更多功能</strong><button @click="mobileMore=false">关闭</button></div>
    <div class="mobile-more-grid"><button v-for="[key,label] in mobileExtra" :key="key" :class="{active:view===key}" :aria-current="view===key?'page':undefined" @click="go(key)">{{label}}</button></div>
  </div>
  <nav class="mobile-tabbar" aria-label="移动端主导航">
    <button v-for="[key,label,mark] in mobilePrimary" :key="key" :class="{active:view===key&&!mobileMore}" :aria-current="view===key?'page':undefined" @click="go(key)"><span class="mobile-nav-icon" aria-hidden="true">{{mark}}</span><span>{{label}}</span></button>
    <button :class="{active:mobileMore||isExtraView}" :aria-expanded="mobileMore" :aria-controls="mobileMore?'mobile-more-menu':undefined" @click="mobileMore=!mobileMore"><span class="mobile-nav-icon" aria-hidden="true">···</span><span>更多</span></button>
  </nav>
</div>
<p v-if="error" class="error" role="alert">{{error}} <button @click="load">重试</button></p><p v-if="notice" class="ok">{{notice}}</p>
<section class="panel app-content" :class="{'library-content':view==='library'}">
<LibraryBrowser v-if="view==='library'" :key="browserKey" :initial-author="author" :initial-type="type" :initial-series="series" :initial-series-type="seriesType"/>
<QueueCenter v-else-if="view==='queues'" :detail="detail"/>
<ResourceCenter v-else-if="view==='resources'"/>
<template v-else>
<h2>{{nav[view]}}</h2>
<ArchiveActivity v-if="view==='overview'"/>
<ArchiveSubmit v-if="view==='jobs'" @submitted="id=>{q=id;status='';search()}"/>
<form v-if="view==='jobs'" class="toolbar" @submit.prevent="search"><input type="search" v-model.trim="q" placeholder="Pixiv 作品 ID / Redis 任务 ID" maxlength="32" pattern="(?:[1-9][0-9]{0,19}|[0-9a-fA-F]{32})?"><button :disabled="busy">精确搜索</button><button type="button" @click="q='';search()" :disabled="busy">清除</button></form>
<div v-if="['works','authors','series'].includes(view)" class="toolbar"><form @submit.prevent="search"><input type="search" v-model.trim="q" placeholder="搜索"><button>搜索</button></form><select v-if="view!=='authors'" v-model="type" @change="search"><option value="">全部类型</option><option v-for="t in typeOptions" :key="t">{{t}}</option></select><label v-if="view==='works'"><input type="checkbox" v-model="body" @change="search">正文搜索</label><button v-if="author||series" @click="go('works')">清除作者/合集筛选</button></div>
<div v-if="['jobs','media'].includes(view)" class="toolbar"><select v-model="status" @change="search"><option value="">全部状态</option><option v-for="s in ['queued','running','finalizing','retry_wait','succeeded','failed','dead']" :key="s">{{s}}</option></select></div>
<div v-if="view==='logs'" class="toolbar"><select v-model="component" @change="load"><option v-for="s in ['api','archive','sync','media','integrity','supervisor']" :key="s">{{s}}</option></select><select v-model="level" @change="load"><option value="">全部级别</option><option v-for="s in ['INFO','WARNING','ERROR','DEBUG']" :key="s">{{s}}</option></select></div>
<button @click="load" :disabled="busy">刷新</button><p v-if="busy" class="muted">加载中…</p>
<template v-if="data&&!busy">
<p v-if="data.search_index_ready===false" class="muted">历史搜索索引正在初始化，当前结果可能不完整。</p>
<p v-if="data.search_limited" class="muted">此 ID 的历史索引超过 1000 条，当前仅展示有限结果。</p>
<template v-if="view==='overview'"><div class="metrics"><div class="metric" v-for="[label,value] in metrics" :key="label"><small>{{label}}</small><strong>{{value??'—'}}</strong></div></div><h3>Worker 状态</h3><div v-for="(w,k) in data.ops.workers" :key="k">{{k}}：{{w.healthy?'正常':'异常'}} · TTL {{w.ttl_seconds}}</div><h3>队列与维护</h3><button @click="go('queues')">查看任务队列</button><pre>{{JSON.stringify({queues:data.ops.queues,maintenance:data.ops.maintenance},null,2)}}</pre></template>
<template v-else-if="view==='works'"><div class="toolbar"><span>已选 {{selected.length}}</span><button @click="selectAll">全选本页可用小说</button><button @click="stage('annotate')">手动打标</button><button @click="stage('audio')">手动生成音频</button></div><p class="muted">阶段一只登记 AI 请求，执行器尚未接入。</p><div class="table-wrap"><table class="responsive-table" role="table"><thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">选择</th><th scope="col" role="columnheader">作品</th><th scope="col" role="columnheader">作者</th><th scope="col" role="columnheader">类型 / 状态</th><th scope="col" role="columnheader">版本</th><th scope="col" role="columnheader">操作</th></tr></thead><tbody role="rowgroup"><tr role="row" v-for="w in rows" :key="w.type+':'+w.pixiv_id"><td role="cell" data-label="选择"><div class="cell-value"><input type="checkbox" v-model="selected" :value="w.pixiv_id" :disabled="w.type!=='novel'||!w.accessible"></div></td><td role="cell" data-label="作品"><div class="cell-value">{{w.title}} #{{w.pixiv_id}}</div></td><td role="cell" data-label="作者"><div class="cell-value">{{w.author_name}}</div></td><td role="cell" data-label="类型 / 状态"><div class="cell-value">{{w.type}} / {{w.status}}</div></td><td role="cell" data-label="版本"><div class="cell-value">{{w.current_version}}</div></td><td role="cell" data-label="操作"><div class="cell-value"><button @click="run(()=>show(workLink(w,'',{include_content:w.type==='novel'}),w.title))">详情</button><button @click="run(()=>show(workLink(w,'/history'),'历史版本'))">历史</button><button @click="run(()=>show(workLink(w,'/integrity'),'完整性'))">完整性</button><button @click="run(()=>mutate(workLink(w,'/refresh')),'加入远端刷新队列？')">刷新归档</button></div></td></tr></tbody></table></div></template>
<template v-else-if="view==='authors'||view==='series'"><div class="table-wrap"><table class="responsive-table" role="table"><thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">名称</th><th scope="col" role="columnheader">作者 / ID</th><th scope="col" role="columnheader">作品数</th><th scope="col" role="columnheader">操作</th></tr></thead><tbody role="rowgroup"><tr role="row" v-for="a in rows" :key="view+':'+(a.author_id??a.id)+':'+(a.type??'')"><td role="cell" data-label="名称"><div class="cell-value">{{view==='authors'?a.author_name:a.title}}</div></td><td role="cell" data-label="作者 / ID"><div class="cell-value">{{view==='authors'?a.author_id:a.author_name}}</div></td><td role="cell" data-label="作品数"><div class="cell-value">{{view==='authors'?a.works+'（小说 '+a.novels+'）':a.archived_works+' / '+a.published_total}}</div></td><td role="cell" data-label="操作"><div class="cell-value"><button @click="go('library',view==='authors'?{author:String(a.author_id)}:{series:a.id,seriesType:a.type})">{{view==='authors'?'查看作品':'查看章节'}}</button></div></td></tr></tbody></table></div></template>
<template v-else-if="view==='sources'"><div class="table-wrap"><table class="responsive-table" role="table"><thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">ID</th><th scope="col" role="columnheader">类型 / 用户</th><th scope="col" role="columnheader">深度</th><th scope="col" role="columnheader">状态</th><th scope="col" role="columnheader">最近成功 / 下次同步</th><th scope="col" role="columnheader">错误</th><th scope="col" role="columnheader">操作</th></tr></thead><tbody role="rowgroup"><tr role="row" v-for="s in rows" :key="s.id"><td role="cell" data-label="ID"><div class="cell-value">{{s.id}}</div></td><td role="cell" data-label="类型 / 用户"><div class="cell-value">{{s.type}} / {{s.remote_user_id}}</div></td><td role="cell" data-label="深度"><div class="cell-value">{{s.author_graph_depth??'—'}}</div></td><td role="cell" data-label="状态"><div class="cell-value">{{s.enabled?'启用':'暂停'}}</div></td><td role="cell" data-label="最近成功 / 下次同步"><div class="cell-value">{{s.last_success_at??'—'}}<small class="block">{{s.next_run_at??'—'}}</small></div></td><td role="cell" data-label="错误"><div class="cell-value">{{s.last_error}}</div></td><td role="cell" data-label="操作"><div class="cell-value"><button @click="run(()=>mutate('/api/sync/sources/'+s.id,'PATCH',{enabled:!s.enabled}),'修改同步源状态？')">{{s.enabled?'暂停':'启用'}}</button><button @click="run(()=>mutate('/api/sync/sources/'+s.id+'/run'),'手动同步此来源？')">同步</button><button @click="detail('同步源详情',s)">详情</button></div></td></tr></tbody></table></div></template>
<template v-else-if="view==='relations'"><div class="table-wrap"><table class="responsive-table" role="table"><thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">来源作者</th><th scope="col" role="columnheader">目标作者</th><th scope="col" role="columnheader">关系</th><th scope="col" role="columnheader">最近发现</th></tr></thead><tbody role="rowgroup"><tr role="row" v-for="r in rows" :key="r.source_author_id+':'+r.target_author_id+':'+r.relation"><td role="cell" data-label="来源作者"><div class="cell-value">{{r.source_author_id}}</div></td><td role="cell" data-label="目标作者"><div class="cell-value">{{r.target_author_id}}</div></td><td role="cell" data-label="关系"><div class="cell-value">{{r.relation}}</div></td><td role="cell" data-label="最近发现"><div class="cell-value">{{r.last_seen_at}}</div></td></tr></tbody></table></div></template>
<template v-else-if="view==='jobs'||view==='media'"><div class="table-wrap"><table class="responsive-table" role="table"><thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">任务 ID</th><th scope="col" role="columnheader">作品</th><th scope="col" role="columnheader">状态</th><th scope="col" role="columnheader">尝试</th><th scope="col" role="columnheader">错误</th><th scope="col" role="columnheader">操作</th></tr></thead><tbody role="rowgroup"><tr role="row" v-for="j in rows" :key="j.job_id"><td role="cell" data-label="任务 ID"><div class="cell-value">{{j.job_id}}</div></td><td role="cell" data-label="作品"><div class="cell-value">{{j.kind}} #{{j.pixiv_id}}</div></td><td role="cell" data-label="状态"><div class="cell-value">{{j.status}}</div></td><td role="cell" data-label="尝试"><div class="cell-value">{{j.attempts}}</div></td><td role="cell" data-label="错误"><div class="cell-value">{{j.error_type}}</div></td><td role="cell" data-label="操作"><div class="cell-value"><button @click="detail('任务详情',j)">详情</button><button v-if="(view==='jobs'?['succeeded','dead','failed']:['dead','failed']).includes(j.status)&&!['PixivNotFoundError','PixivRestrictedError','ResourceCooldown'].includes(j.error_type)" @click="run(()=>mutate(taskPath(j)),'重新投递原任务，保留原来源？')">重新投递</button></div></td></tr></tbody></table></div></template>
<template v-else-if="view==='ai'"><p class="muted">默认手动。自动模式仅保存意图；LLM、Drama3 和调度器均未接入。</p><div class="toolbar"><label>标注模式<select v-model="annotation"><option value="manual">手动</option><option value="automatic">自动（待接入）</option></select></label><label>音频模式<select v-model="audio"><option value="manual">手动</option><option value="automatic">自动（待接入）</option></select></label><button @click="saveModes">保存模式</button><button @click="go('works',{type:'novel'})">选择小说</button></div><p>执行器：未接入 · 计划探测周期 {{data.settings.health_check_interval_seconds}} 秒</p><div class="table-wrap"><table class="responsive-table" role="table"><thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">小说 ID</th><th scope="col" role="columnheader">版本</th><th scope="col" role="columnheader">动作</th><th scope="col" role="columnheader">状态</th><th scope="col" role="columnheader">登记时间</th><th scope="col" role="columnheader">操作</th></tr></thead><tbody role="rowgroup"><tr role="row" v-for="j in rows" :key="j.request_id"><td role="cell" data-label="小说 ID"><div class="cell-value">{{j.work_id}}</div></td><td role="cell" data-label="版本"><div class="cell-value">{{j.version}}</div></td><td role="cell" data-label="动作"><div class="cell-value">{{j.action==='annotate'?'标注':'音频'}}</div></td><td role="cell" data-label="状态"><div class="cell-value">{{j.status}}</div></td><td role="cell" data-label="登记时间"><div class="cell-value">{{j.created_at}}</div></td><td role="cell" data-label="操作"><div class="cell-value"><button @click="run(()=>mutate('/api/dashboard/ai/requests/'+encodeURIComponent(j.request_id),'DELETE'),'取消此登记？')">取消登记</button></div></td></tr></tbody></table></div></template>
<template v-else-if="view==='logs'"><p class="muted">仅展示白名单字段。</p><div class="table-wrap"><table class="responsive-table" role="table"><thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">时间</th><th scope="col" role="columnheader">级别</th><th scope="col" role="columnheader">事件</th><th scope="col" role="columnheader">上下文</th></tr></thead><tbody role="rowgroup"><tr role="row" v-for="(j,i) in rows" :key="i"><td role="cell" data-label="时间"><div class="cell-value">{{j.ts}}</div></td><td role="cell" data-label="级别"><div class="cell-value">{{j.level}}</div></td><td role="cell" data-label="事件"><div class="cell-value">{{j.message}}</div></td><td role="cell" data-label="上下文"><div class="cell-value">{{JSON.stringify(Object.fromEntries(Object.entries(j).filter(([k])=>!['ts','level','message'].includes(k))))}}</div></td></tr></tbody></table></div></template>
<p v-if="view!=='overview'&&!rows.length" class="muted">暂无记录</p>
<div class="pager" v-if="pagination"><button :disabled="page<=1" @click="turn(-1)">上一页</button><span>第 {{page}} / {{Math.max(1,pagination.pages)}} 页 · {{pagination.total}} 条</span><button :disabled="page>=pagination.pages" @click="turn(1)">下一页</button></div>
</template></template>
</section></template>
</main>
<dialog ref="modal"><button id="close-detail" @click="modal.close()">关闭</button><h2>{{detailTitle}}</h2><pre>{{detailBody}}</pre></dialog>
</template>
