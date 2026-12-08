<script setup>
import {ref} from 'vue'
import {api,query} from './api'
const emit=defineEmits(['submitted'])
const id=ref(''),kind=ref('novel'),busy=ref(false),error=ref(''),notice=ref('')
async function submit(){
  const value=id.value.trim()
  if(busy.value||!(/^[1-9][0-9]{0,19}$/.test(value)))return
  busy.value=true;error.value='';notice.value=''
  try{
    const job=await api(query('/api/jobs/archive/'+kind.value+'/'+encodeURIComponent(value),{
      force_refresh:true,expand_series:false,bookmark_if_missing:false}),'POST')
    notice.value=job.deduplicated?'已存在活动任务，沿用原任务和队列位置。':'已提交手动优先归档任务。'
    emit('submitted',String(job.job_id))
  }catch(e){error.value=e.message}finally{busy.value=false}
}
</script>
<template>
  <section class="queue-ops">
    <h3>按作品 ID 归档</h3>
    <form class="toolbar" @submit.prevent="submit">
      <select v-model="kind" :disabled="busy"><option value="novel">小说</option><option value="illust">插画 / 漫画 / 动图</option></select>
      <input v-model.trim="id" type="text" inputmode="numeric" pattern="[1-9][0-9]{0,19}" maxlength="20" required placeholder="Pixiv 作品 ID" :disabled="busy">
      <button :disabled="busy">{{busy?'提交中…':'重新归档 / 下载'}}</button>
    </form>
    <p class="muted">强制远端检查单个作品；不会自动收藏或展开合集。已有活动任务时沿用去重规则，不保证立即插队。</p>
    <p v-if="notice" class="ok" role="status">{{notice}}</p><p v-if="error" class="error" role="alert">{{error}}</p>
  </section>
</template>
