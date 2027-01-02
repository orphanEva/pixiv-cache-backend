<script setup>
import {ref, watch, onMounted, onBeforeUnmount} from 'vue'
import {mediaBlob} from './api'
const props=defineProps({file:Object,video:Boolean,cover:Boolean,unloadOffscreen:Boolean,zoomable:Boolean})
const dialog=ref(null)
const root=ref(null),src=ref(''),error=ref(''),loading=ref(false),visible=ref(false),retainedHeight=ref(0)
let observer, controller, generation=0
function clear(){dialog.value?.close();generation++;controller?.abort();if(src.value)URL.revokeObjectURL(src.value);src.value='';loading.value=false}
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
  observer=new IntersectionObserver(entries=>{
    const near=entries.some(e=>e.isIntersecting)
    if(near&&!visible.value){visible.value=true;if(!props.unloadOffscreen)observer.disconnect();load()}
    else if(!near&&visible.value&&props.unloadOffscreen&&!dialog.value?.open){
      if(src.value)retainedHeight.value=root.value.getBoundingClientRect().height
      visible.value=false;clear()
    }
  },{rootMargin:props.unloadOffscreen?'600px':'120px'})
  observer.observe(root.value)
})
watch(()=>props.file?.download_url,()=>{retainedHeight.value=0;load()})
onBeforeUnmount(()=>{observer?.disconnect();clear()})
</script>
<template>
<div ref="root" :class="['asset',{cover}]" :style="unloadOffscreen&&!src?{minHeight:retainedHeight?retainedHeight+'px':'360px'}:undefined">
  <video v-if="src&&video" :src="src" controls playsinline loop preload="metadata"></video>
  <button v-else-if="src&&zoomable" class="novel-image-zoom" aria-label="放大插图" @click="dialog.showModal()"><img :src="src" :alt="file?.filename||'归档插图'" decoding="async"></button>
  <img v-else-if="src" :src="src" :alt="file?.filename||'归档图片'" loading="lazy" decoding="async">
  <span v-else class="asset-placeholder">{{loading?'加载中…':cover?'◇':error||'媒体暂不可用'}}</span>
  <dialog v-if="zoomable" ref="dialog" class="novel-image-dialog"><button @click="dialog.close()">关闭</button><img v-if="src" :src="src" alt="放大插图"></dialog>
  <button v-if="error&&!cover" @click="load">重试</button>
</div>
</template>
