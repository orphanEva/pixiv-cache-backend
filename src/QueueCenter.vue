<script setup>
import {ref,onBeforeUnmount,onMounted} from 'vue'
import {api} from './api'
import RuntimeMonitor from './RuntimeMonitor.vue'
const status=ref(null),error=ref(''),busy=ref(false),mutating=ref(false)
let disposed=false,timer,controller
const reasons={allowed:'条件已满足',secondary_images_not_ready:'未开启或未通过压缩自检',secondary_compression_paused:'压缩队列暂停',secondary_compression_full:'压缩队列已满',secondary_compression_failed:'存在挂起压缩失败',disk_pause_secondary_images:'间接图片磁盘余量不足',disk_pause_images:'图片磁盘余量不足',disk_pause_all:'归档磁盘余量不足',mount_unavailable:'归档挂载不可用',disk_unavailable:'磁盘状态不可用'}
async function load(){if(disposed||busy.value)return;busy.value=true;error.value='';controller=new AbortController();try{const data=await api('/api/sync/status','GET',undefined,controller.signal);if(!disposed)status.value=data}catch(e){if(!disposed&&e.name!=='AbortError')error.value=e.message}finally{if(!disposed)busy.value=false}}
async function toggle(){if(mutating.value||!status.value)return;const paused=status.value.sync_paused;if(!paused&&!window.confirm('暂停自动同步和新归档任务？已开始的任务会按安全边界收尾。'))return;mutating.value=true;error.value='';try{const d=await api('/api/sync/'+(paused?'resume':'pause'),'POST');if(!disposed){status.value={...status.value,sync_paused:d.paused};await load()}}catch(e){if(!disposed)error.value=e.message}finally{if(!disposed)mutating.value=false}}
onMounted(()=>{load();timer=setInterval(()=>{if(!mutating.value)load()},10000)})
onBeforeUnmount(()=>{disposed=true;clearInterval(timer);controller?.abort()})
</script>
<template>
<div><div class="library-heading"><div><h1>同步与队列</h1><p class="muted">同步暂停不影响资料库阅读与独立压缩任务。</p></div><button :disabled="busy||mutating" @click="load">刷新</button></div><p v-if="error" class="error" role="alert">{{error}}</p>
<p v-if="busy&&!status">读取同步状态…</p>
<template v-if="status"><div class="control-card"><div><small>全局同步</small><h2 :class="status.sync_paused?'muted':'ok'">{{status.sync_paused?'已暂停':'运行中'}}</h2><p v-if="!status.sync_rollout_enabled" class="muted">配置未开放同步，不能恢复。</p><p v-if="!status.archive_mounted" class="error">归档挂载不可用。</p></div><button class="primary-action" :disabled="busy||mutating||status.sync_paused&&(!status.sync_rollout_enabled||!status.archive_mounted)" @click="toggle">{{status.sync_paused?'恢复同步':'一键暂停同步'}}</button></div>
<div class="metrics"><div v-for="[name,key] in [['待处理','queued'],['执行中','running'],['延迟重试','delayed']]" :key="key" class="metric"><small>{{name}}</small><strong>{{status.archive_queue?.[key]??'—'}}</strong></div><div class="metric"><small>后台协程</small><strong>{{status.workers_running}}</strong></div></div>
<h3>辅助账号</h3><div class="metrics"><div v-for="[name,key] in [['已配置','configured'],['忙碌','busy'],['认证冷却','auth_cooldown']]" :key="key" class="metric"><small>{{name}}</small><strong>{{status.auxiliary_accounts?.[key]??'—'}}</strong></div></div>
<h3>间接关注图片</h3><div class="control-card"><div><strong :class="status.secondary_images_ready?'ok':'muted'">{{status.secondary_images_ready?'允许下载':'暂缓下载'}}</strong><p>{{reasons[status.secondary_images_reason]??status.secondary_images_reason}}</p></div><small>{{status.secondary_images_enabled?'已授权':'未授权'}}</small></div><RuntimeMonitor mode="archive"/></template></div>
</template>
