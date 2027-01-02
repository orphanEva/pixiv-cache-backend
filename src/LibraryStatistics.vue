<script setup>
import {ref,onBeforeUnmount} from 'vue'
import {api} from './api'
import {label} from './v10-contract'
const tab=ref('overview'),overview=ref(null),storage=ref(null),error=ref(''),busy=ref(false),pending=ref(false)
let generation=0,controller,timer
const bytes=n=>Number.isFinite(n)?(n/1073741824).toFixed(2)+' GiB':'—'
async function load(){
 const n=++generation,t=tab.value;clearTimeout(timer);controller?.abort();controller=new AbortController();busy.value=true;error.value='';pending.value=false
 try{const d=await api('/api/library/stats'+(t==='storage'?'/storage':''),'GET',undefined,controller.signal);if(n===generation)(t==='storage'?storage:overview).value=d}
 catch(e){if(n!==generation||e.name==='AbortError')return;if(e.status===503){pending.value=true;timer=setTimeout(load,e.retryAfter*1000)}else error.value=e.message}
 finally{if(n===generation)busy.value=false}
}
function change(t){tab.value=t;load()}
onBeforeUnmount(()=>{generation++;clearTimeout(timer);controller?.abort()})
load()
</script>
<template>
<div><div class="library-heading"><h1>资源统计</h1><button :disabled="busy" @click="load">读取快照</button></div><div class="toolbar"><button :class="{active:tab==='overview'}" @click="change('overview')">资料库概览</button><button :class="{active:tab==='storage'}" @click="change('storage')">文件登记统计</button></div><p v-if="error" class="error" role="alert">{{error}}</p><p v-if="pending" class="muted" role="status">后端正在准备统计快照，稍后自动重试。</p><p v-else-if="busy">读取快照…</p>
<template v-if="tab==='overview'&&overview"><p class="muted">{{overview.measured_at}} · {{overview.stale?'旧快照，后台更新中':'当前快照'}}</p><div class="metrics"><div v-for="[name,k] in [['作品总数','works_total'],['作者','authors'],['合集','series'],['标签','tags'],['版本','versions']]" :key="k" class="metric"><small>{{name}}</small><strong>{{overview[k]}}</strong></div></div><h3>作品分类</h3><div class="table-wrap"><table class="responsive-table"><thead><tr><th>类型</th><th>全部</th><th>独立作品</th><th>合集成员</th></tr></thead><tbody><tr v-for="(n,k) in overview.works_by_type" :key="k"><td data-label="类型">{{label(k)}}</td><td data-label="全部">{{n}}</td><td data-label="独立作品">{{overview.standalone_by_type[k]}}</td><td data-label="合集成员">{{overview.chapters_by_type[k]}}</td></tr></tbody></table></div><h3>归档状态</h3><div class="metrics"><div v-for="(n,k) in overview.works_by_status" :key="k" class="metric"><small>{{k}}</small><strong>{{n}}</strong></div></div></template>
<template v-if="tab==='storage'&&storage"><p class="muted">{{storage.measured_at}} · {{storage.stale?'旧快照，后台更新中':'当前快照'}}</p><p class="muted">以下为登记的原始文件逻辑字节，非真实磁盘占用或压缩后大小。</p><div class="metrics"><div v-for="[name,prefix] in [['全部','registered'],['当前版本','current'],['历史版本','historical']]" :key="prefix" class="metric"><small>{{name}}</small><strong>{{bytes(storage[prefix+'_original_bytes'])}}</strong><small>{{storage[prefix+'_files']}} 个文件</small></div></div></template></div>
</template>
