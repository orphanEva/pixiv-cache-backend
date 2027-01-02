<script setup>
import {ref,computed,nextTick,onBeforeUnmount} from 'vue'
import {api,novelBody} from './api'
import {types,label,namespace,workPath,historyPath,bodyPath,listPath,chapterPath,nextPage,prevPage,mediaFile,tagName,tagLabel} from './v10-contract'
import MediaAsset from './MediaAsset.vue'
import NovelReader from './NovelReader.vue'
const props=defineProps({initial:{type:Object,default:()=>({})}})
const kind=ref(props.initial.kind||'novel'),group=ref(props.initial.series?'series':'works'),q=ref(''),tag=ref(''),author=ref(props.initial.author||'')
const result=ref(null),trail=ref([null]),busy=ref(false),error=ref(''),screen=ref('list'),series=ref(null),chapterData=ref(null),chapterTrail=ref([null])
const work=ref(null),body=ref(null),assetIndex=ref(0),readerTheme=ref('night'),font=ref(20),continuous=ref(true),videoRequested=ref(false)
const history=ref(null),historyTrail=ref([null]),historyOpen=ref(false),showFilters=ref(false)
let currentWork=null,generation=0,controller,listScroll=0,chapterScroll=0
const isSeries=computed(()=>group.value==='series')
const canSeries=computed(()=>['novel','manga'].includes(kind.value))
const imageFiles=computed(()=> (work.value?.files||[]).filter(f=>f.file_type==='image'&&/\.(jpg|jpeg|png|gif|webp|avif|bmp)$/i.test(f.filename)))
const videoFile=computed(()=> (work.value?.files||[]).find(f=>/\.(mp4|webm|ogg)$/i.test(f.filename)))
const chapters=computed(()=>chapterData.value?.chapters||[])
const currentChapter=computed(()=>chapters.value.findIndex(c=>String(c.pixiv_id)===String(work.value?.pixiv_id)))
const activeTrail=computed(()=>screen.value==='series'?chapterTrail.value:trail.value)
const nextCursor=computed(()=>screen.value==='series'?chapterData.value?.next_cursor:result.value?.next_cursor)
function invalidate(){generation++;controller?.abort();busy.value=false}
async function guarded(fn){invalidate();const token=generation;controller=new AbortController();busy.value=true;error.value='';try{await fn(token,controller.signal)}catch(e){if(token===generation&&e.name!=='AbortError')error.value=e.message}finally{if(token===generation)busy.value=false}}
function top(){window.scrollTo({top:0,behavior:'auto'})}
function loadList(){screen.value='list';work.value=null;body.value=null;series.value=null;chapterData.value=null;historyOpen.value=false;result.value=null;listScroll=0;return guarded(async(n,signal)=>{const d=await api(listPath({kind:kind.value,series:isSeries.value,q:q.value,author:author.value,tag:tag.value,cursor:trail.value.at(-1)}),'GET',undefined,signal);if(n===generation)result.value=d})}
function search(){trail.value=[null];return loadList()}
function changeType(t){kind.value=t;if(!canSeries.value)group.value='works';search()}
function changeGroup(g){group.value=g;if(g==='series')tag.value='';search()}
function openCard(item){listScroll=window.scrollY;if(isSeries.value){series.value=item;chapterTrail.value=[null];top();return loadChapters()}series.value=null;top();return openWork(item)}
async function loadChapters(){screen.value='series';work.value=null;body.value=null;chapterData.value=null;historyOpen.value=false;chapterScroll=0;return guarded(async(n,signal)=>{const d=await api(chapterPath(series.value,chapterTrail.value.at(-1)),'GET',undefined,signal);if(n===generation)chapterData.value=d})}
async function openWork(item,version){
 if(screen.value==='series')chapterScroll=window.scrollY
 currentWork={...item,kind:item.kind??namespace(series.value?.type??item.type)}
 screen.value='work';assetIndex.value=0;videoRequested.value=false;work.value=null;body.value=null;historyOpen.value=false;history.value=null;historyTrail.value=[null]
 return guarded(async(n,signal)=>{const d=await api(workPath(currentWork,{version}),'GET',undefined,signal);if(n!==generation)return;work.value=d;if(d.accessible&&d.type==='novel'){const text=await novelBody(bodyPath(d,d.version),signal);if(n===generation)body.value=text}})
}
async function returnToList(){invalidate();screen.value='list';work.value=null;body.value=null;series.value=null;chapterData.value=null;historyOpen.value=false;error.value='';if(!result.value)return loadList();await nextTick();window.scrollTo({top:listScroll,behavior:'auto'})}
async function back(){if(!series.value)return returnToList();invalidate();screen.value='series';work.value=null;body.value=null;historyOpen.value=false;error.value='';if(!chapterData.value)return loadChapters();await nextTick();window.scrollTo({top:chapterScroll,behavior:'auto'})}
async function turn(direction){const t=screen.value==='series'?chapterTrail:trail;t.value=direction===1?nextPage(t.value,nextCursor.value):prevPage(t.value);top();return screen.value==='series'?loadChapters():loadList()}
async function nextChapter(direction){
 const i=currentChapter.value+direction
 if(i>=0&&i<chapters.value.length){const c=chapters.value[i];if(c.accessible){top();return openWork(c)}error.value='相邻章节尚不可阅读，请返回目录。';return}
 const t=chapterTrail.value
 if(direction===1&&chapterData.value?.next_cursor==null||direction===-1&&t.length===1){error.value='已经到达合集边界';return}
 chapterTrail.value=direction===1?nextPage(t,chapterData.value.next_cursor):prevPage(t)
 await loadChapters()
 if(!chapterData.value)return
 const c=direction===1?chapters.value[0]:chapters.value.at(-1)
 if(c?.accessible){top();await openWork(c)}
}
function byAuthor(id){author.value=String(id||'');tag.value='';q.value='';group.value='works';search()}
function byTag(t){if(!tagName(t))return;tag.value=tagName(t);author.value='';q.value='';group.value='works';search()}
function resetFilters(){q.value='';tag.value='';author.value='';search()}
function moveAsset(delta){assetIndex.value=Math.max(0,Math.min(imageFiles.value.length-1,assetIndex.value+delta))}
async function loadHistory(){historyOpen.value=true;return guarded(async(n,signal)=>{const d=await api(historyPath(work.value,historyTrail.value.at(-1)),'GET',undefined,signal);if(n===generation)history.value=d})}
function historyTurn(delta){historyTrail.value=delta===1?nextPage(historyTrail.value,history.value?.next_cursor):prevPage(historyTrail.value);loadHistory()}
onBeforeUnmount(invalidate)
loadList()
</script>
<template>
<div class="library-browser" :class="'screen-'+screen">
<p v-if="error" class="error" role="alert">{{error}} <button @click="screen==='list'?loadList():screen==='series'?loadChapters():openWork(currentWork,work?.version)">重试</button></p>
<div v-show="screen==='list'">
<div class="library-heading"><div><h1>我的资料库</h1></div><button :disabled="busy" @click="loadList">刷新</button></div>
<div class="library-tabs"><button v-for="[t,name] in types" :key="t" :class="{active:kind===t}" @click="changeType(t)">{{name}}</button></div>
<div v-if="canSeries" class="toolbar"><button :class="{active:group==='works'}" @click="changeGroup('works')">独立作品</button><button :class="{active:group==='series'}" @click="changeGroup('series')">合集</button></div>
<form class="toolbar library-search" @submit.prevent="search"><input v-model.trim="q" type="search" placeholder="标题、作者或 Pixiv ID" aria-label="搜索资料库"><button class="library-search-submit">搜索</button><button v-if="!isSeries" class="mobile-filter-toggle" type="button" :aria-expanded="showFilters" @click="showFilters=!showFilters">筛选</button><div class="library-filters" :class="{'filters-open':showFilters}"><input v-if="!isSeries" v-model.trim="tag" placeholder="精确标签" aria-label="精确标签"><button type="button" @click="resetFilters">清除筛选</button><button class="mobile-filter-apply" type="button" @click="showFilters=false;search()">应用筛选</button></div></form>
<p v-if="author||tag" class="muted">筛选：{{author?'作者 '+author:''}} {{tag?'标签 '+tag:''}}</p>
<p v-if="busy&&screen==='list'" class="muted">读取本地资料库…</p>
<p v-else-if="!result?.items?.length&&!error" class="muted">暂无作品</p>
<div v-if="result?.items?.length" class="library-grid" :class="{gallery:kind==='illust'}">
<button v-for="item in result.items" :key="group+':'+item.id" class="work-card" @click="openCard(item)">
<div class="artwork" :class="['art-'+item.type,{'series-art':isSeries}]">
<MediaAsset v-if="item.cover_url" :file="mediaFile(item.cover_url)" cover/>
<div v-else class="book-placeholder"><small>{{isSeries?'合集':label(item.type)}}</small><strong>{{item.title}}</strong><span>{{item.author_name}}</span></div>
<span class="art-label">{{isSeries?'合集 · '+(item.published_total??'?')+' 章':item.page_count>1?item.page_count+' 页':label(item.type)}}</span>
</div><strong class="card-title">{{item.title}}</strong><small>{{item.author_name||'未知作者'}}</small><small v-if="isSeries">{{item.is_completed?'已完结':'连载 / 未标记完结'}}</small><small v-else-if="!item.accessible">当前不可访问</small>
</button></div></div>
<template v-if="screen==='series'">
<button @click="returnToList">← 返回资料库</button>
<div class="library-heading"><div><small>{{label(series.type)}}合集</small><h1>{{chapterData?.title??series.title}}</h1><button class="link-button" @click="byAuthor(chapterData?.author_id??series.author_id)">{{chapterData?.author_name??series.author_name}}</button><p class="muted">章节总数 {{chapterData?.published_total??series.published_total??'未知'}} · {{(chapterData?.is_completed??series.is_completed)?'已完结':'未标记完结'}}</p></div></div>
<p v-if="chapterData?.caption" class="work-caption">{{chapterData.caption}}</p>
<p v-if="busy" class="muted">读取章节…</p>
<div v-else class="chapter-list"><div v-for="c in chapters" :key="c.pixiv_id" class="chapter-row"><button class="chapter-title" :disabled="!c.accessible" @click="openWork(c);top()"><small>{{c.order==null?'章节':'第 '+c.order+' 章'}}</small><strong>{{c.title||'#'+c.pixiv_id}}</strong></button><small>{{c.accessible?'可阅读':c.status||'待归档'}}</small></div><p v-if="!chapters.length&&!error">暂无已发现章节</p></div>
</template>
<template v-else-if="screen==='work'">
<div class="toolbar reader-navigation"><button @click="back">← {{series?'章节目录':'资料库'}}</button><button v-if="series" :disabled="busy" @click="nextChapter(-1)">上一章</button><button v-if="series" :disabled="busy" @click="nextChapter(1)">下一章</button></div>
<p v-if="busy" class="muted">读取作品…</p>
<template v-if="work">
<div class="library-heading"><div><small>{{label(work.type)}} · #{{work.pixiv_id}} · 版本 {{work.version}}</small><h1>{{work.title}}</h1><button class="link-button" @click="byAuthor(work.author_id)">{{work.author_name}}</button></div><div class="toolbar"><button v-if="work.version!==work.current_version" :disabled="busy" @click="openWork(work)">当前版本</button><button v-if="work.accessible" :disabled="busy" @click="historyOpen?historyOpen=false:loadHistory()">历史版本</button></div></div>
<div v-if="historyOpen" class="panel"><h3>历史版本</h3><div v-for="v in history?.items||[]" :key="v.version" class="chapter-row"><span>版本 {{v.version}} · {{v.archived_at}} · {{v.title}}</span><button :disabled="busy" @click="openWork(work,v.version)">查看</button></div><div class="pager"><button :disabled="busy||historyTrail.length===1" @click="historyTurn(-1)">上一页</button><button :disabled="busy||history?.next_cursor==null" @click="historyTurn(1)">下一页</button></div></div>
<div class="toolbar"><button class="tag" v-for="(t,i) in work.tags||[]" :key="i" @click="byTag(t)">{{tagLabel(t)}}</button></div>
<p v-if="work.caption" class="work-caption">{{work.caption}}</p><p v-if="!work.accessible" class="error">当前作品不可访问。</p>
<template v-else-if="work.type==='novel'">
<div class="toolbar reader-settings"><label>阅读主题 <select v-model="readerTheme"><option value="night">夜间</option><option value="paper">纸张</option><option value="light">浅色</option></select></label><label>字号 <select v-model.number="font"><option :value="16">小</option><option :value="20">中</option><option :value="24">大</option><option :value="28">特大</option></select></label></div>
<NovelReader v-if="body!==null" :key="work.pixiv_id+':'+work.version" :class="['reader','reader-'+readerTheme,'font-'+font]" :content="body" :files="work.files"/>
<div v-if="series" class="toolbar reader-footer"><button :disabled="busy" @click="nextChapter(-1)">上一章</button><button @click="back">目录</button><button @click="nextChapter(1)">下一章</button></div>
</template>
<template v-else-if="work.type==='ugoira'"><MediaAsset v-if="videoFile&&videoRequested" :file="videoFile" video/><button v-else-if="videoFile" @click="videoRequested=true">加载视频</button><p v-else class="muted">当前版本暂无可播放的 MP4 / WebM 预览。</p></template>
<template v-else><div class="toolbar"><label><input type="checkbox" v-model="continuous">连续阅读</label><button v-if="!continuous" :disabled="assetIndex===0" @click="moveAsset(-1)">上一张</button><span v-if="!continuous">{{imageFiles.length?assetIndex+1:0}} / {{imageFiles.length}}</span><button v-if="!continuous" :disabled="assetIndex>=imageFiles.length-1" @click="moveAsset(1)">下一张</button></div>
<div v-if="continuous" class="image-reader"><MediaAsset v-for="f in imageFiles" :key="f.download_url" :file="f" unload-offscreen zoomable/></div><div v-else class="image-reader"><MediaAsset v-if="imageFiles[assetIndex]" :key="imageFiles[assetIndex].download_url" :file="imageFiles[assetIndex]" zoomable/></div><p v-if="!imageFiles.length" class="muted">暂无本地图片</p></template>
</template></template>
<div v-if="screen!=='work'&&!busy&&(result||chapterData)" class="pager"><button :disabled="activeTrail.length===1" @click="turn(-1)">上一页</button><span>第 {{activeTrail.length}} 页</span><button :disabled="nextCursor==null" @click="turn(1)">下一页</button></div>
</div>
</template>
