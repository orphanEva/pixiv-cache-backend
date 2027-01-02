<script setup>
import {computed,ref,onBeforeUnmount,onMounted} from 'vue'
import {api} from './api'
import RuntimeMonitor from './RuntimeMonitor.vue'
import {syncLabel,remoteBlocked,canResumeSync,canAcknowledge} from './runtime-state'
const status=ref(null),error=ref(''),busy=ref(false),mutating=ref(false)
const remote=computed(()=>status.value?.remote_requests)
const summary=computed(()=>syncLabel(status.value))
let disposed=false,timer,controller
const reasons={allowed:'条件已满足',secondary_images_not_ready:'未开启或未通过压缩自检',secondary_compression_paused:'压缩队列暂停',secondary_compression_full:'压缩队列已满',secondary_compression_failed:'存在挂起压缩失败',disk_pause_secondary_images:'间接图片磁盘余量不足',disk_pause_images:'图片磁盘余量不足',disk_pause_all:'归档磁盘余量不足',mount_unavailable:'归档挂载不可用',disk_unavailable:'磁盘状态不可用'}
async function load(){
  if(disposed||busy.value)return
  busy.value=true;controller=new AbortController()
  try{const data=await api('/api/sync/status','GET',undefined,controller.signal);if(!disposed)status.value=data}
  catch(e){if(!disposed&&e.name!=='AbortError')error.value=e.message}
  finally{if(!disposed)busy.value=false}
}
async function toggle(){
  if(mutating.value||!status.value)return
  const paused=status.value.sync_paused
  if(paused&&!canResumeSync(status.value))return
  if(!paused&&!window.confirm('暂停自动同步和新归档任务？已开始的任务会按安全边界收尾。'))return
  mutating.value=true;error.value=''
  try{const d=await api('/api/sync/'+(paused?'resume':'pause'),'POST');if(!disposed){status.value={...status.value,sync_paused:d.paused};await load()}}
  catch(e){if(!disposed){error.value=e.message;await load()}}
  finally{if(!disposed)mutating.value=false}
}
async function acknowledge(){
  if(mutating.value||!canAcknowledge(status.value))return
  const reason=remote.value.reason
  const message=reason==='challenge'
    ?'仅当你已通过 Pixiv 官方方式完成验证、确认远端限制解除后才继续。此操作仅清除本地保护标记，不会绕过远端验证、清除冷却或自动恢复同步。确认已处理？'
    :'确认主动暂停的原因已经处理，可以撤销本地暂停标记？限流冷却与同步暂停不会被清除。'
  if(!window.confirm(message))return
  mutating.value=true;error.value=''
  try{await api('/api/sync/remote/acknowledge','POST',{reason,reviewed:true});await load()}
  catch(e){if(!disposed){error.value=e.message;await load()}}
  finally{if(!disposed)mutating.value=false}
}
onMounted(()=>{load();timer=setInterval(()=>{if(!mutating.value)load()},10000)})
onBeforeUnmount(()=>{disposed=true;clearInterval(timer);controller?.abort()})
</script>
<template>
  <div>
    <div class="library-heading"><div><h1>同步与队列</h1><p class="muted">同步暂停不影响资料库阅读与独立压缩任务。</p></div><button :disabled="busy||mutating" @click="error='';load()">刷新</button></div>
    <p v-if="error" class="error" role="alert">{{error}}</p>
    <p v-if="busy&&!status">读取同步状态…</p>
    <template v-if="status">
      <div class="control-card">
        <div>
          <small>全局同步</small><h2 :class="summary[1]">{{summary[0]}}</h2>
          <p v-if="!status.sync_rollout_enabled" class="muted">配置未开放同步，不能恢复。</p>
          <p v-if="!status.archive_mounted" class="error">归档挂载不可用。</p>
          <p v-if="status.sync_state==='auth_failed'" class="error">主账号凭证或身份异常。请先核对账号配置，再恢复同步。</p>
          <p v-if="status.primary_auth_cooldown>0" class="muted">主账号认证冷却剩余 {{Math.ceil(status.primary_auth_cooldown)}} 秒；公开任务可独立处理。</p>
          <p v-if="status.sync_state==='rate_limited'" class="muted">远端冷却结束后自动继续，无需重复恢复。</p>
        </div>
        <button class="primary-action" :disabled="busy||mutating||status.sync_paused&&!canResumeSync(status)" @click="toggle">{{status.sync_paused?'恢复同步':'一键暂停同步'}}</button>
      </div>
      <div v-if="remoteBlocked(remote)" class="control-card" role="status">
        <div>
          <strong class="error">{{remote.reason==='challenge'?'Pixiv 远端验证挑战':remote.state==='unavailable'?'远端请求状态不可用':'远端请求已暂停'}}</strong>
          <p v-if="remote.reason==='challenge'">请通过 Pixiv 官方方式完成验证并确认远端限制已解除。此保护不会自动过期。</p>
          <p v-else-if="remote.state==='unavailable'">无法确认请求安全状态，系统停止新远端任务。</p>
          <p v-else>请确认暂停原因已经处理。</p>
          <small v-if="remote.state==='manual_pause'" class="muted">{{!status.sync_paused?'请先暂停同步。':!canAcknowledge(status)?'等待任务结束或挂载恢复。':'人工确认后仅解除本地保护，需另行恢复同步。'}}</small>
        </div>
        <button v-if="remote.state==='manual_pause'&&['challenge','operator_pause'].includes(remote.reason)" :disabled="busy||mutating||!canAcknowledge(status)" @click="acknowledge">确认已处理远端暂停</button>
      </div>
      <div v-else-if="remote?.shared_cooldown_ms>0" class="control-card"><div><strong>远端限流冷却</strong><p class="muted">剩余 {{Math.ceil(remote.shared_cooldown_ms/1000)}} 秒</p></div></div>
      <div class="metrics"><div v-for="[name,key] in [['待处理','queued'],['执行中','running'],['延迟重试','delayed']]" :key="key" class="metric"><small>{{name}}</small><strong>{{status.archive_queue?.[key]??'—'}}</strong></div><div class="metric"><small>后台协程</small><strong>{{status.workers_running}}</strong></div></div>
      <h3>辅助账号</h3><div class="metrics"><div v-for="[name,key] in [['已配置','configured'],['忙碌','busy'],['认证冷却','auth_cooldown']]" :key="key" class="metric"><small>{{name}}</small><strong>{{status.auxiliary_accounts?.[key]??'—'}}</strong></div></div>
      <h3>间接关注图片</h3><div class="control-card"><div><strong :class="status.secondary_images_ready?'ok':'muted'">{{status.secondary_images_ready?'允许下载':'暂缓下载'}}</strong><p>{{reasons[status.secondary_images_reason]??status.secondary_images_reason}}</p></div><small>{{status.secondary_images_enabled?'已授权':'未授权'}}</small></div><RuntimeMonitor mode="archive"/>
    </template>
  </div>
</template>
