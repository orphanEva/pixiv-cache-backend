<script setup>
import {computed,ref} from 'vue'
import {parseNovel,localImageMap} from './novel-format'
import MediaAsset from './MediaAsset.vue'
const props=defineProps({content:String,files:Array})
const pages=computed(()=>parseNovel(props.content??'暂无本地正文'))
const images=computed(()=>localImageMap(props.files))
const root=ref(null)
const chapters=computed(()=>pages.value.flatMap((tokens,p)=>tokens.flatMap((t,i)=>t.type==='chapter'?[{text:t.text,anchor:`chapter-${p}-${i}`}]:[])))
function jump(anchor){root.value?.querySelector('[data-novel-anchor="'+anchor+'"]')?.scrollIntoView({block:'start'})}
</script>
<template>
<article ref="root">
  <details v-if="chapters.length" class="novel-toc"><summary>正文目录</summary><button v-for="c in chapters" :key="c.anchor" @click="jump(c.anchor)">{{c.text}}</button></details>
  <section v-for="(tokens,p) in pages" :key="p" class="novel-page" :data-novel-anchor="'page-'+(p+1)">
    <div v-if="pages.length>1" class="novel-page-label">第 {{p+1}} 页</div>
    <template v-for="(t,i) in tokens" :key="i">
      <span v-if="t.type==='text'">{{t.text}}</span>
      <h2 v-else-if="t.type==='chapter'" :data-novel-anchor="'chapter-'+p+'-'+i">{{t.text}}</h2>
      <strong v-else-if="t.type==='b'">{{t.text}}</strong>
      <em v-else-if="t.type==='i'">{{t.text}}</em>
      <ruby v-else-if="t.type==='rb'">{{t.text}}<rp>（</rp><rt>{{t.value}}</rt><rp>）</rp></ruby>
      <span v-else-if="t.type==='emphasismark'" :style="{textEmphasisStyle:JSON.stringify(t.value)}">{{t.text}}</span>
      <a v-else-if="t.type==='link'" :href="t.url" target="_blank" rel="noopener noreferrer">{{t.text}}</a>
      <button v-else-if="t.type==='jump'&&t.page<=pages.length" class="novel-jump" @click="jump('page-'+t.page)">跳至第 {{t.page}} 页</button>
      <span v-else-if="t.type==='jump'">{{t.raw}}</span>
      <figure v-else-if="t.type==='image'" class="novel-inline-image">
        <MediaAsset v-if="images.has(t.key)" :file="images.get(t.key)" unload-offscreen zoomable/>
        <figcaption v-else>插图 {{t.id}} 暂未归档或不可用</figcaption>
      </figure>
    </template>
  </section>
</article>
</template>
