<script setup>
import {ref, watch, onMounted, onBeforeUnmount} from 'vue'
import {mediaBlob} from './api'
const props=defineProps({file:Object,video:Boolean,cover:Boolean})
const root=ref(null),src=ref(''),error=ref(''),loading=ref(false),visible=ref(false)
let observer, controller, generation=0
function clear(){generation++;controller?.abort();if(src.value)URL.revokeObjectURL(src.value);src.value='';loading.value=false}
async function load(){
  clear();error.value=''
  if(!visible.value||!props.file?.download_url)return
  const n=generation;controller=new AbortController();loading.value=true
  try{const blob=await mediaBlob(props.file,controller.signal,props.cover?8*1024*1024:props.video?128*1024*1024:32*1024*1024)
    if(n===generation)src.value=URL.createObjectURL(blob)
  }catch(e){if(n===generation)error.value=e.message}finally{if(n===generation)loading.value=false}
}
onMounted(()=>{
  if(!('IntersectionObserver' in window)){visible.value=true;load();return}
  observer=new IntersectionObserver(entries=>{if(entries.some(e=>e.isIntersecting)){visible.value=true;observer.disconnect();load()}},{rootMargin:'120px'})
  observer.observe(root.value)
})
watch(()=>props.file,load)
onBeforeUnmount(()=>{observer?.disconnect();clear()})
</script>
<template>
<div ref="root" :class="['asset',{cover}]">
  <video v-if="src&&video" :src="src" controls playsinline loop preload="metadata"></video>
  <img v-else-if="src" :src="src" :alt="file?.filename||'归档图片'" loading="lazy" decoding="async">
  <span v-else class="asset-placeholder">{{loading?'加载中…':cover?'◇':error||'媒体暂不可用'}}</span>
  <button v-if="error&&!cover" @click="load">重试</button>
</div>
</template>
