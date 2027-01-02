<script setup>
import {ref,onBeforeUnmount} from 'vue'
import {api,query} from './api'
import {types,label,mediaFile,nextPage,prevPage} from './v10-contract'
import MediaAsset from './MediaAsset.vue'
const emit=defineEmits(['browse'])
const q=ref(''),result=ref(null),trail=ref([null]),busy=ref(false),error=ref(''),author=ref(null),settings=ref(null),saving=ref(false)
let generation=0,controller
const sourceLabel=t=>({direct_follow:'主动关注',direct_bookmark:'主动收藏',related_follow:'间接关注',related_bookmark:'关注作者的收藏',legacy_unknown:'历史来源未知'})[t]??t
function invalidate(){generation++;controller?.abort();busy.value=false;saving.value=false}
async function load(){invalidate();const n=generation;controller=new AbortController();busy.value=true;error.value='';author.value=null;result.value=null;try{const d=await api(query('/api/library/authors',{q:q.value,before_id:trail.value.at(-1),limit:30}),'GET',undefined,controller.signal);if(n===generation)result.value=d}catch(e){if(n===generation)error.value=e.message}finally{if(n===generation)busy.value=false}}
function search(){trail.value=[null];load()}
function turn(delta){trail.value=delta===1?nextPage(trail.value,result.value?.next_cursor):prevPage(trail.value);load()}
async function select(a){invalidate();const n=generation;controller=new AbortController();author.value=a;settings.value=null;busy.value=true;error.value='';try{const [detail,prefs]=await Promise.all([api('/api/library/authors/'+a.id,'GET',undefined,controller.signal),/^[1-9][0-9]{0,31}$/.test(a.id)?api('/api/sync/authors/'+a.id,'GET',undefined,controller.signal):Promise.resolve(null)]);if(n===generation){author.value=detail;settings.value=prefs}}catch(e){if(n===generation)error.value=e.message}finally{if(n===generation)busy.value=false}}
function back(){invalidate();author.value=null;settings.value=null;error.value=''}
async function save(row,field,value){if(saving.value)return;const n=generation;const aid=author.value.id;saving.value=true;error.value='';try{const updated=await api('/api/sync/authors/'+aid+'/'+row.restrict_mode,'PATCH',{[field]:value});if(n===generation){const rows=settings.value.subscriptions.filter(r=>r.restrict_mode!==updated.restrict_mode);settings.value={...settings.value,subscriptions:[...rows,updated]}}}catch(e){if(n===generation)error.value=e.message}finally{if(n===generation)saving.value=false}}
function browse(kind,series=false){emit('browse',{author:author.value.id,kind,series})}
onBeforeUnmount(invalidate)
load()
</script>
<template>
<div>
<div class="library-heading"><h1>作者</h1><button v-if="!author" :disabled="busy" @click="load">刷新</button></div>
<p v-if="error" class="error" role="alert">{{error}} <button :disabled="busy||saving" @click="author?select(author):load()">重试读取</button></p>
<template v-if="!author">
<form class="toolbar" @submit.prevent="search"><input type="search" v-model.trim="q" placeholder="作者名称、账号或 ID" aria-label="搜索作者"><button>搜索</button></form>
<p v-if="busy">读取作者…</p>
<div class="author-list"><button class="author-card" v-for="a in result?.items||[]" :key="a.id" @click="select(a)"><div class="author-avatar"><MediaAsset v-if="a.avatar_url" :file="mediaFile(a.avatar_url)" cover/><span v-else>{{a.name?.slice(0,1)||'?'}}</span></div><div class="author-card-text"><strong>{{a.name||a.id}}</strong><small>{{sourceLabel(a.discovery_type)}} · #{{a.id}}</small><small>小说 {{a.counts?.novel??0}} · 插画 {{a.counts?.illust??0}} · 漫画 {{a.counts?.manga??0}}</small></div></button></div>
<p v-if="result&&!result.items.length">暂无作者</p>
<div v-if="result" class="pager"><button :disabled="busy||trail.length===1" @click="turn(-1)">上一页</button><span>第 {{trail.length}} 页</span><button :disabled="busy||result.next_cursor==null" @click="turn(1)">下一页</button></div>
</template>
<template v-else>
<button @click="back">← 返回作者列表</button><div class="author-detail-head"><div class="author-avatar large"><MediaAsset v-if="author.avatar_url" :file="mediaFile(author.avatar_url)" cover/><span v-else>{{author.name?.slice(0,1)||'?'}}</span></div><div><h2>{{author.name||author.id}}</h2><p class="muted">{{sourceLabel(author.discovery_type)}} · #{{author.id}} {{author.account?'· '+author.account:''}}</p></div></div>
<p v-if="author.description" class="work-caption">{{author.description}}</p>
<h3>本地作品与合集</h3><div class="metrics"><button v-for="[k,name] in types" :key="k" class="metric" @click="browse(k)"><small>{{name}}作品</small><strong>{{author.counts?.[k]??0}}</strong></button><button v-for="k in ['novel','manga']" :key="k" class="metric" @click="browse(k,true)"><small>{{label(k)}}合集</small><strong>{{author.counts?.[k+'_series']??0}}</strong></button></div>
<h3>同步设置</h3><p class="muted">仅修改本地订阅，不会在 Pixiv 关注此作者，也不撤销已入队任务。</p>
<p v-if="busy">读取订阅…</p>
<template v-if="settings">
<div v-for="row in settings.subscriptions" :key="row.restrict_mode" class="panel preference-panel"><strong>{{row.restrict_mode==='public'?'公开订阅':'历史私密订阅'}}</strong><p v-if="!row.editable" class="muted">此记录属于另一账号，不可编辑。</p><label v-for="[field,name] in [['enabled','启用自动同步'],['include_novel','同步小说'],['include_illust','同步插画、漫画及动图']]" :key="field" class="preference-row"><span>{{name}}</span><input type="checkbox" :checked="row[field]" :disabled="saving||!row.editable" @change="save(row,field,$event.target.checked);$event.target.checked=row[field]"></label></div>
<button v-if="!settings.subscriptions.some(r=>r.restrict_mode==='public')" :disabled="saving" @click="save({restrict_mode:'public'},'enabled',true)">建立本地小说同步订阅</button>
<p v-if="saving" role="status">保存中…</p></template>
</template>
</div>
</template>
