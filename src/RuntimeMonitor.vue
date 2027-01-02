<script setup>
import {computed,onMounted,onBeforeUnmount,ref} from 'vue'
import {api} from './api'
import {accountState} from './runtime-state'
const props=defineProps({mode:{type:String,default:'archive'}})
const snapshot=ref(null), error=ref(''), busy=ref(false), lane=ref('running')
let timer, controller, disposed=false
const archive=computed(()=>props.mode==='archive')
const lanes=computed(()=>archive.value?[['running','执行中'],['queued','待处理'],['delayed','延迟重试']]:[['running','执行中'],['normal','新增待处理'],['backfill','历史待处理'],['delayed','延迟重试']])
const active=computed(()=>(snapshot.value?.active??[]).filter(t=>archive.value?!t.worker.startsWith('compression'):t.worker.startsWith('compression')))
const recent=computed(()=>(snapshot.value?.recent??[]).filter(t=>archive.value?!t.worker.startsWith('compression'):t.worker.startsWith('compression')).slice(0,30))
const queued=computed(()=>snapshot.value?.[props.mode]?.[lane.value]??[])
const phases={local_check:'检查本地归档',remote_detail:'获取远端详情',materializing:'归档文件',registering:'提交归档记录',downloading:'下载图片',novel_body:'写入小说正文',novel_images:'下载内嵌图片',ugoira_zip:'下载动图 ZIP',ugoira_frames:'处理动图帧',sync:'读取订阅',profile:'同步作者资料',following:'同步主账号关注',related_following:'发现间接作者',own_novel:'扫描作者小说',own_illust:'扫描作者图片',bookmark_novel:'扫描收藏小说',bookmark_illust:'扫描收藏图片',novel_series:'同步小说合集',manga_series:'同步漫画合集',followed_series:'同步追更',watchlist:'同步追更',compression_lookup:'查询文件',compressing:'编码及验证',compression_error:'压缩异常'}
const outcomes={archived:'新归档',already_archived:'复用已有文件',updated:'新增版本',unchanged:'无更新',repaired:'已修复',deferred:'暂缓',recorded_failure:'记录异常',retry_exhausted:'重试耗尽',compressed:'压缩成功',already_compressed:'已压缩',reclaimed:'原图已回收',insufficient_saving:'收益不足',held_failure:'挂起失败',error:'执行异常',page:'扫描一页',complete:'完成',cooldown:'冷却中',lease_lost:'租约失效'}
const reasons={secondary_images_not_ready:'间接作者图片未开放',secondary_compression_paused:'压缩队列暂停',secondary_compression_full:'压缩队列满',secondary_compression_failed:'存在挂起压缩失败',disk_pause_secondary_images:'磁盘余量不足（间接图片）',disk_pause_images:'磁盘余量不足（图片）',disk_pause_all:'磁盘余量不足（全部）',paused:'同步暂停',mount_unavailable:'挂载不可用',authentication_unavailable:'主账号认证暂时不可用',authentication_failed:'主账号认证失败',remote_requests_paused:'远端请求暂停',auxiliary_authentication_unavailable:'辅助账号认证异常',account_mismatch:'账号不匹配',reclaim_deferred:'暂缓原图回收'}
const kinds={illust:'插画',manga:'漫画',novel:'小说',ugoira:'动图'}
const phase=t=>phases[t.phase]??t.phase??'准备中'
const result=t=>outcomes[t.outcome]??t.outcome??'—'
const reason=t=>reasons[t.reason]??t.reason??'未记录'
const duration=t=>Math.round(t.elapsed_seconds??0)+' 秒'
const fmtTime=n=>n?new Date(n*1000).toLocaleString():'—'
const fmtBytes=n=>n==null?'—':(n/1048576).toFixed(2)+' MiB'
const saving=t=>t.bytes_original>0&&t.bytes_compressed!=null?((1-t.bytes_compressed/t.bytes_original)*100).toFixed(1)+'%':'—'
const accountBadge=a=>accountState(a,snapshot.value?.remote_requests,snapshot.value?.sync_state)
const accountName=id=>{const a=snapshot.value?.accounts?.find(x=>x.account_id===id);return !id?'未分配 / 本地处理':a?.role==='primary'?'主账号 '+id:'辅助账号 '+id}
const target=t=>t.title|| (t.pixiv_id?'作品 '+t.pixiv_id:t.author_id?'作者 '+t.author_id:t.subscription_id?'订阅 #'+t.subscription_id:t.file_id?'文件 #'+t.file_id:t.worker)
function liveFor(t){return active.value.find(a=>archive.value?a.pixiv_id===String(t.pixiv_id)&&a.work_type===t.work_type:a.file_id===t.file_id)}
async function load(){
  if(disposed||busy.value)return
  busy.value=true;controller=new AbortController()
  try{const data=await api('/api/monitor?limit=30','GET',undefined,controller.signal);if(!disposed){snapshot.value=data;error.value=''}}
  catch(e){if(!disposed&&e.name!=='AbortError')error.value=e.message}
  finally{if(!disposed)busy.value=false}
}
onMounted(()=>{load();timer=setInterval(load,5000)})
onBeforeUnmount(()=>{disposed=true;clearInterval(timer);controller?.abort()})
</script>

<template>
<section class="runtime-monitor">
  <div class="library-heading"><div><h3>{{archive?'实时运行监控':'实时压缩监控'}}</h3><p class="muted">{{snapshot?'更新于 '+fmtTime(snapshot.observed_at):'每 5 秒刷新一次'}}</p></div><button :disabled="busy" @click="load">刷新明细</button></div>
  <p v-if="error" class="error" role="alert">监控读取失败：{{error}}。已有数据可能过期。</p>
  <p v-if="!snapshot&&!error" class="muted">正在读取实时状态…</p>
  <template v-if="snapshot">
    <h3 v-if="archive">账号运行状态</h3>
    <div v-if="archive" class="monitor-accounts">
      <div v-for="(a,i) in snapshot.accounts" :key="a.account_id" class="panel monitor-account">
        <div class="monitor-line"><strong>{{a.role==='primary'?'主账号':'辅助账号 '+i}}</strong><span :class="accountBadge(a)[1]">{{accountBadge(a)[0]}}</span></div>
        <small class="muted">{{a.account_id}}</small>
        <p v-if="a.auth_cooldown" class="muted">账号认证冷却剩余 {{Math.ceil(a.auth_cooldown)}} 秒</p>
        <div v-for="t in a.tasks" :key="t.worker" class="monitor-account-task"><strong>{{target(t)}}</strong><small class="block">{{phase(t)}} · {{duration(t)}}</small></div>
      </div>
    </div>
    <h3>正在执行</h3>
    <div v-if="!active.length" class="panel muted">当前没有记录到活动任务。</div>
    <div v-else class="monitor-jobs">
      <article v-for="t in active" :key="t.worker" class="panel monitor-job">
        <div class="monitor-line"><strong>{{target(t)}}</strong><span class="ok">{{phase(t)}}</span></div>
        <small class="block muted">{{t.worker}} · {{archive?accountName(t.account_id):'本地压缩'}} · {{duration(t)}}</small>
        <small v-if="t.pixiv_id||t.file_id" class="block muted">{{kinds[t.work_type]??t.work_type}} · {{t.pixiv_id?'作品 '+t.pixiv_id:'文件 #'+t.file_id}}</small>
        <template v-if="t.page_total>0&&['downloading','novel_images','registering'].includes(t.phase)">
          <progress :value="t.page_done??0" :max="t.page_total" :aria-label="'图片下载进度 '+(t.page_done??0)+'/'+t.page_total"></progress><small>{{t.page_done??0}} / {{t.page_total}} 页已完成</small>
        </template>
        <small v-if="t.filename" class="block">{{t.filename}}</small>
        <small v-if="t.bytes_original!=null" class="block">原始：{{fmtBytes(t.bytes_original)}}</small>
      </article>
    </div>
    <h3>队列明细</h3>
    <div class="monitor-tabs"><button v-for="[key,label] in lanes" :key="key" :class="lane===key?'primary-action':''" :aria-pressed="lane===key" @click="lane=key">{{label}}</button></div>
    <p class="muted">各状态最多显示前 30 条；租约中尚未记录实际执行账号的任务不会被误标为主账号。</p>
    <div class="panel">
      <div v-for="t in queued" :key="t.key??t.file_id" class="chapter-row">
        <div><strong>{{t.pixiv_id?(kinds[t.work_type]??t.work_type)+' '+t.pixiv_id:'文件 #'+t.file_id}}</strong><small class="block muted">尝试次数 {{t.attempts}}<template v-if="lane==='running'"> · {{liveFor(t)?phase(liveFor(t)):'等待执行状态更新'}}<template v-if="archive&&liveFor(t)"> · {{accountName(liveFor(t).account_id)}}</template></template></small><small v-if="lane==='delayed'" class="block">{{reason(t)}} · {{fmtTime(t.retry_at)}}</small></div>
      </div>
      <p v-if="!queued.length" class="muted">暂无任务</p>
    </div>
    <h3>近期任务与异常</h3>
    <div class="panel">
      <div v-for="t in recent" :key="t.event_id" class="chapter-row">
        <div class="monitor-history"><strong>{{target(t)}} · {{result(t)}}</strong><small class="block muted">{{fmtTime(t.finished_at)}} · {{t.worker}} · {{duration(t)}}<template v-if="t.account_id"> · {{accountName(t.account_id)}}</template></small><small v-if="t.reason" class="block">{{reason(t)}}</small><small v-if="t.error_type" class="block error">{{t.error_type}} {{t.error_code??''}} · {{t.location}} <template v-if="t.suppressed">（合并 {{t.suppressed}} 条）</template></small><small v-if="t.bytes_compressed!=null" class="block">{{fmtBytes(t.bytes_original)}} → {{fmtBytes(t.bytes_compressed)}} · 节省 {{saving(t)}}</small></div>
      </div>
      <p v-if="!recent.length" class="muted">暂无近期记录</p>
    </div>
  </template>
</section>
</template>

<style scoped>
.runtime-monitor{margin-block:1.5rem}.monitor-accounts,.monitor-jobs{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,245px),1fr));gap:.75rem}.monitor-account,.monitor-job{min-width:0;overflow-wrap:anywhere}.monitor-line{display:flex;justify-content:space-between;gap:.75rem;align-items:baseline}.monitor-line span{flex-shrink:0}.monitor-account-task{padding-top:.6rem;margin-top:.5rem;border-top:1px solid #8884;overflow-wrap:anywhere}.monitor-tabs{display:flex;flex-wrap:wrap;gap:.5rem;margin-bottom:.5rem}.monitor-history{min-width:0;overflow-wrap:anywhere}progress{display:block;width:100%;height:.6rem;margin:.8rem 0 .3rem;accent-color:#67c395}
</style>
