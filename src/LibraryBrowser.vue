<script setup>
import {ref,computed,nextTick,onBeforeUnmount} from 'vue'
import {api,query} from './api'
import MediaAsset from './MediaAsset.vue'
import NovelReader from './NovelReader.vue'
const props=defineProps({initialAuthor:String,initialType:String,initialSeries:String,initialSeriesType:String})
const types=[['','全部'],['novel','小说'],['illust','插画'],['manga','漫画'],['ugoira','动图 / 视频']]
const type=ref(props.initialType||''),grouping=ref('all'),q=ref(''),tag=ref(''),author=ref(props.initialAuthor||''),searchText=ref(false)
const page=ref(1),result=ref(null),busy=ref(false),error=ref(''),notice=ref('')
const screen=ref('list'),series=ref(null),chapterData=ref(null),chapterPage=ref(1),work=ref(null),assetIndex=ref(0),readerTheme=ref('night'),font=ref(20),continuous=ref(true)
let generation=0,listScroll=0,chapterScroll=0
const videoRequested=ref(false)
const label=t=>({novel:'小说',manga:'漫画',illust:'插画',ugoira:'动图'}[t]||t)
const kind=t=>t==='novel'?'novel':'illust'
const pathFor=(w,suffix='',extra={})=>query('/api/library/works/'+encodeURIComponent(w.pixiv_id)+suffix,{kind:kind(w.type),...extra})
const imageFiles=computed(()=> (work.value?.current_files||[]).filter(f=>f.download_url&&/\.(jpg|jpeg|png|gif|webp|avif|bmp)$/i.test(f.filename)))
const videoFile=computed(()=> (work.value?.current_files||[]).find(f=>f.download_url&&/\.(mp4|webm|ogg)$/i.test(f.filename)))
const chapters=computed(()=>chapterData.value?.items||[])
const currentChapter=computed(()=>chapters.value.findIndex(c=>String(c.pixiv_id)===String(work.value?.pixiv_id)))
const currentPagination=computed(()=>screen.value==='series'?chapterData.value?.pagination:result.value?.pagination)
const selectable=ref([])
const showFilters=ref(false)
const activeFilters=computed(()=>!!tag.value||!!author.value||grouping.value!=='all'||searchText.value)
async function guarded(fn){const token=++generation;busy.value=true;error.value='';notice.value='';try{await fn(token)}catch(e){if(token===generation)error.value=e.message}finally{if(token===generation)busy.value=false}}
function loadList(){listScroll=0;screen.value='list';work.value=null;series.value=null;chapterData.value=null;selectable.value=[];return guarded(async n=>{const d=await api(query('/api/library/browse',{page:page.value,page_size:30,type:type.value,grouping:grouping.value,q:q.value,tag:tag.value,author_id:author.value,search_text:searchText.value}));if(n===generation)result.value=d})}
function search(){page.value=1;return loadList()}
function changeType(t){type.value=t;grouping.value='all';search()}
function openCard(item){listScroll=window.scrollY;if(item.entity==='series'){series.value=item;chapterPage.value=1;return loadChapters()}series.value=null;return openWork(item)}
async function loadChapters(){chapterScroll=0;screen.value='series';work.value=null;selectable.value=[];const s=series.value;return guarded(async n=>{const d=await api(query('/api/library/series/'+s.type+'/'+encodeURIComponent(s.id)+'/chapters',{page:chapterPage.value,page_size:50}));if(n===generation)chapterData.value=d})}
async function openWork(item){if(screen.value==='series')chapterScroll=window.scrollY;screen.value='work';assetIndex.value=0;videoRequested.value=false;work.value=null;return guarded(async n=>{const d=await api(pathFor(item,'',{include_content:item.type==='novel'}));if(n===generation)work.value=d})}
async function returnToList(){
  if(!result.value)return loadList()
  generation++;busy.value=false;error.value='';notice.value='';screen.value='list';work.value=null;series.value=null;chapterData.value=null;selectable.value=[]
  await nextTick();window.scrollTo({top:listScroll,behavior:'auto'})
}
async function back(){
  if(!series.value)return returnToList()
  if(!chapterData.value)return loadChapters()
  generation++;busy.value=false;error.value='';notice.value='';screen.value='series';work.value=null
  await nextTick();window.scrollTo({top:chapterScroll,behavior:'auto'})
}
async function turn(n){if(screen.value==='series'){chapterPage.value+=n;return loadChapters()}page.value+=n;return loadList()}
async function nextChapter(direction){
  const i=currentChapter.value+direction
  if(i>=0&&i<chapters.value.length){const c=chapters.value[i];if(c.accessible)await openWork(c);else error.value='相邻章节尚不可阅读，请返回目录查看归档状态。';return}
  const p=chapterPage.value+direction
  if(!series.value||!chapterData.value||p<1||p>chapterData.value.pagination.pages){notice.value='已经到达合集边界';return}
  await loadChaptersAt(p,direction)
}
async function loadChaptersAt(p,direction){
  const s=series.value
  await guarded(async n=>{const d=await api(query('/api/library/series/'+s.type+'/'+encodeURIComponent(s.id)+'/chapters',{page:p,page_size:50}));if(n!==generation)return;chapterData.value=d;chapterPage.value=p;screen.value='series';work.value=null;selectable.value=[];const c=direction===1?d.items[0]:d.items.at(-1);if(c?.accessible)await openWork(c)})
}
async function action(fn,confirmText){if(confirmText&&!window.confirm(confirmText))return;error.value='';notice.value='';try{await fn();notice.value='已提交，请在任务队列或 AI 处理页面查看。'}catch(e){error.value=e.message}}
function refresh(w){return action(()=>api(pathFor(w,'/refresh'),'POST'),'将此作品加入远端刷新队列？')}
function stage(actionName,ids){if(!ids.length){error.value='请先选择可用章节';return}return action(()=>api('/api/dashboard/ai/requests','POST',{action:actionName,work_ids:ids.map(Number)}),'仅登记 AI 请求，暂不执行模型。继续？')}
function syncSeries(){const s=series.value;return action(()=>api('/api/sync/sources/series/'+s.type+'/'+encodeURIComponent(s.id)+'?run_now=true','POST'),'订阅或更新此合集同步来源并立即排队？')}
function byAuthor(id){author.value=String(id||'');tag.value='';q.value='';type.value='';grouping.value='all';search()}
function byTag(t){tag.value=t;author.value='';q.value='';type.value='';grouping.value='all';search()}
function top(){window.scrollTo({top:0,behavior:'auto'})}
function moveAsset(delta){assetIndex.value=Math.max(0,Math.min(imageFiles.value.length-1,assetIndex.value+delta))}
function resetFilters(){q.value='';tag.value='';author.value='';grouping.value='all';searchText.value=false;search()}
onBeforeUnmount(()=>{generation++})
async function initialize(){if(!props.initialSeries)return loadList();await guarded(async n=>{const s=await api('/api/library/series/'+props.initialSeriesType+'/'+encodeURIComponent(props.initialSeries));if(n!==generation)return;series.value={...s,entity:'series'};await loadChapters()})}
initialize()
</script>
<template>
<div class="library-browser" :class="'screen-'+screen">
  <p v-if="error" class="error" role="alert">{{error}} <button @click="screen==='list'?loadList():screen==='series'?loadChapters():back()">返回或重试</button></p>
  <p v-if="notice" class="ok" role="status">{{notice}}</p>
  <div v-show="screen==='list'">
    <div class="library-heading"><div><small>AMORE · LOCAL COLLECTION</small><h1>我的资料库</h1><p class="muted">小说、插画、漫画与动图 · 本地归档</p></div><button @click="loadList">刷新</button></div>
    <div class="library-tabs"><button v-for="[t,name] in types" :key="t" :class="{active:type===t}" @click="changeType(t)">{{name}}</button></div>
    <form class="toolbar library-search" @submit.prevent="search"><input v-model.trim="q" type="search" placeholder="搜索作品、合集、章节、作者" aria-label="搜索资料库"><button class="library-search-submit">搜索</button><button class="mobile-filter-toggle" type="button" :aria-expanded="showFilters" aria-controls="library-filters" @click="showFilters=!showFilters">筛选{{activeFilters?' · 已启用':''}}</button><div id="library-filters" class="library-filters" :class="{'filters-open':showFilters}"><input v-model.trim="tag" placeholder="精确标签" aria-label="精确标签"><select v-model="grouping" @change="search" aria-label="作品分组"><option value="all">全部</option><option value="series">仅合集</option><option value="standalone">独立作品</option></select><label v-if="!type||type==='novel'"><input type="checkbox" v-model="searchText">正文</label><button type="button" @click="resetFilters">清除</button><button class="mobile-filter-apply" type="button" @click="showFilters=false;search()">应用筛选</button></div></form>
    <p v-if="author" class="muted">作者筛选：{{author}}</p>
    <p v-if="busy&&screen==='list'" class="muted">读取本地资料库…</p>
    <p v-else-if="!result?.items?.length" class="muted">暂无作品</p>
    <div v-else class="library-grid" :class="{gallery:type==='illust'}">
      <button v-for="item in result.items" :key="item.entity+':'+item.namespace+':'+item.id" class="work-card" @click="openCard(item);top()">
        <div class="artwork" :class="['art-'+item.type,{'series-art':item.entity==='series'}]">
          <MediaAsset v-if="item.cover" :file="item.cover" cover/>
          <div v-else class="book-placeholder"><small>{{item.entity==='series'?'SERIES':label(item.type)}}</small><strong>{{item.title}}</strong><span>{{item.author_name}}</span></div>
          <span class="art-label">{{item.entity==='series'?'合集 · '+item.archived_works+'/'+(item.published_total||'?'):item.type==='ugoira'?'动图':item.page_count>1?item.page_count+' 页':label(item.type)}}</span>
        </div>
        <strong class="card-title">{{item.title}}</strong><small>{{item.author_name||'未知作者'}}</small><small v-if="item.entity==='series'">{{item.is_completed?'已完结':'连载 / 未标记完结'}}</small><small v-else-if="!item.accessible">当前不可访问</small>
      </button>
    </div>
  </div>
  <template v-if="screen==='series'">
    <button @click="returnToList">← 返回资料库</button>
    <div class="library-heading"><div><small>{{label(series.type)}}合集</small><h1>{{series.title}}</h1><button class="link-button" @click="byAuthor(series.author_id)">{{series.author_name}}</button><p class="muted">归档 {{series.archived_works}} / {{series.published_total||'未知'}} · {{series.is_completed?'已完结':'连载 / 未标记完结'}}</p></div><button @click="syncSeries">订阅并同步合集</button></div>
    <div v-if="series.type==='novel'" class="toolbar"><button @click="selectable=chapters.filter(c=>c.accessible).map(c=>c.pixiv_id)">选择本页可读章节</button><button @click="stage('annotate',selectable)">登记打标</button><button @click="stage('audio',selectable)">登记音频</button><small>选中 {{selectable.length}} · 执行器未接入</small></div>
    <p v-if="busy" class="muted">读取章节…</p>
    <div v-else class="chapter-list"><div v-for="c in chapters" :key="c.pixiv_id" class="chapter-row">
      <input v-if="series.type==='novel'" type="checkbox" v-model="selectable" :value="c.pixiv_id" :disabled="!c.accessible" aria-label="选择章节">
      <button class="chapter-title" :disabled="!c.accessible" @click="openWork(c);top()"><small>{{c.series_order==null?'章节': '第 '+c.series_order+' 章'}}</small><strong>{{c.title}}</strong></button><small>{{c.accessible?'可阅读':c.archived?'不可访问':c.status==='failed'?'归档失败':'待归档'}}</small>
    </div><p v-if="!chapters.length">暂无已发现章节</p></div>
  </template>
  <template v-else-if="screen==='work'">
    <div class="toolbar reader-navigation"><button @click="back">← {{series?'章节目录':'资料库'}}</button><button v-if="series" :disabled="busy" @click="nextChapter(-1);top()">上一章</button><button v-if="series" :disabled="busy" @click="nextChapter(1);top()">下一章</button></div>
    <p v-if="busy" class="muted">读取作品…</p>
    <template v-if="work&&!busy">
      <div class="library-heading"><div><small>{{label(work.type)}} · #{{work.pixiv_id}}</small><h1>{{work.title}}</h1><button class="link-button" @click="byAuthor(work.author_id)">{{work.author_name}}</button></div><button @click="refresh(work)">刷新归档</button></div>
      <div class="toolbar"><button class="tag" v-for="t in work.tags" :key="t.name" @click="byTag(t.name)">{{t.translated_name||t.name}}</button></div>
      <p v-if="work.caption" class="work-caption">{{work.caption}}</p>
      <p v-if="!work.accessible" class="error">当前作品不可访问。</p>
      <template v-else-if="work.type==='novel'">
        <div class="toolbar reader-settings"><label>阅读主题 <select v-model="readerTheme"><option value="night">夜间</option><option value="paper">纸张</option><option value="light">浅色</option></select></label><label>字号 <select v-model.number="font"><option :value="16">小</option><option :value="20">中</option><option :value="24">大</option><option :value="28">特大</option></select></label><button @click="stage('annotate',[work.pixiv_id])">登记打标</button><button @click="stage('audio',[work.pixiv_id])">登记音频</button></div>
        <NovelReader :key="work.pixiv_id" :class="['reader','reader-'+readerTheme,'font-'+font]" :content="work.novel_content" :files="work.current_files"/>
        <div v-if="series" class="toolbar reader-footer"><button @click="nextChapter(-1);top()">上一章</button><button @click="back">目录</button><button @click="nextChapter(1);top()">下一章</button></div>
      </template>
      <template v-else-if="work.type==='ugoira'">
        <MediaAsset v-if="videoFile&&videoRequested" :file="videoFile" video/>
        <button v-else-if="videoFile" @click="videoRequested=true">加载视频</button>
        <p v-else class="muted">当前版本暂无可播放的 MP4 / WebM 预览，请检查媒体任务。</p>
      </template>
      <template v-else>
        <div class="toolbar"><label><input type="checkbox" v-model="continuous">连续阅读</label><button :disabled="assetIndex===0" @click="moveAsset(-1)">上一张</button><span>{{assetIndex+1}} / {{imageFiles.length}}</span><button :disabled="assetIndex>=imageFiles.length-1" @click="moveAsset(1)">下一张</button></div>
        <div v-if="continuous" class="image-reader"><MediaAsset v-for="f in imageFiles" :key="f.download_url" :file="f" unload-offscreen/></div>
        <div v-else class="image-reader"><MediaAsset v-if="imageFiles[assetIndex]" :key="imageFiles[assetIndex].download_url" :file="imageFiles[assetIndex]"/></div>
        <p v-if="!imageFiles.length" class="muted">暂无本地图片</p>
      </template>
    </template>
  </template>
  <div v-if="screen!=='work'&&currentPagination&&!busy" class="pager"><button :disabled="currentPagination.page<=1" @click="turn(-1);top()">上一页</button><span>{{currentPagination.page}} / {{Math.max(1,currentPagination.pages)}} · {{currentPagination.total}} 项</span><button :disabled="currentPagination.page>=currentPagination.pages" @click="turn(1);top()">下一页</button></div>
</div>
</template>
