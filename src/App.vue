<script setup>
import {ref,computed,onBeforeUnmount} from 'vue'
import {api,setKey} from './api'
import QueueCenter from './QueueCenter.vue'
import ResourceCenter from './ResourceCenter.vue'
import LibraryBrowser from './LibraryBrowser.vue'
import LibraryStatistics from './LibraryStatistics.vue'
import AuthorCenter from './AuthorCenter.vue'
import CompressionCenter from './CompressionCenter.vue'
const nav={library:'资料库',authors:'作者',queues:'同步与队列',resources:'失效资源',compression:'压缩管理',statistics:'资源统计'}
const mobilePrimary=[['library','资料库','▤'],['authors','作者','♙'],['queues','同步','≡']]
const mobileExtra=Object.entries(nav).filter(([k])=>!mobilePrimary.some(([id])=>id===k))
const mobileMore=ref(false),view=ref('queues'),browserKey=ref(0),filters=ref({})
const isExtraView=computed(()=>mobileExtra.some(([k])=>k===view.value))
const password=ref(''),logged=ref(false),error=ref(''),busy=ref(false)
let authGeneration=0
function go(v,initial={}){mobileMore.value=false;filters.value=initial;view.value=v;if(v==='library')browserKey.value++;window.scrollTo({top:0,behavior:'auto'})}
async function login(){const token=++authGeneration;setKey(password.value);password.value='';error.value='';busy.value=true;try{const result=await api('/api/auth/check');if(!result?.authenticated)throw new Error('认证响应不正确');if(token===authGeneration){logged.value=true;go('queues')}}catch(e){if(token===authGeneration){setKey('');error.value=e.message}}finally{if(token===authGeneration)busy.value=false}}
function logout(){authGeneration++;setKey('');logged.value=false;password.value='';error.value='';busy.value=false;mobileMore.value=false;filters.value={}}
onBeforeUnmount(logout)
</script>
<template>
<header><div><strong>Amore Library</strong><small>私人多媒体资料库</small></div><span id="connection">{{logged?'已连接':'未登录'}}</span><button v-if="logged" @click="logout">退出</button></header>
<main :class="{'app-shell':logged}">
<section v-if="!logged" id="login" class="panel"><h1>连接私人资料库</h1><p>API Key 仅保存在当前页面内存，不写入浏览器存储。</p><form @submit.prevent="login"><label>API Key <input v-model="password" type="password" required minlength="32" autocomplete="off"></label><button :disabled="busy">登录</button></form><p class="muted">请通过可信内网或 HTTPS 使用。</p><p v-if="error" class="error" role="alert">{{error}}</p></section>
<template v-else>
<nav class="app-nav" aria-label="桌面资料库导航"><button v-for="(name,k) in nav" :key="k" :class="{active:view===k}" :aria-current="view===k?'page':undefined" @click="go(k)">{{name}}</button></nav>
<div class="mobile-navigation" @keydown.esc="mobileMore=false">
<div v-if="mobileMore" id="mobile-more-menu" class="mobile-more-menu"><div class="mobile-more-heading"><strong>更多功能</strong><button @click="mobileMore=false">关闭</button></div><div class="mobile-more-grid"><button v-for="[k,name] in mobileExtra" :key="k" :class="{active:view===k}" @click="go(k)">{{name}}</button></div></div>
<nav class="mobile-tabbar" aria-label="移动端主导航"><button v-for="[k,name,mark] in mobilePrimary" :key="k" :class="{active:view===k&&!mobileMore}" :aria-current="view===k?'page':undefined" @click="go(k)"><span class="mobile-nav-icon" aria-hidden="true">{{mark}}</span><span>{{name}}</span></button><button :class="{active:mobileMore||isExtraView}" :aria-expanded="mobileMore" @click="mobileMore=!mobileMore"><span class="mobile-nav-icon" aria-hidden="true">···</span><span>更多</span></button></nav>
</div>
<section class="panel app-content" :class="{'library-content':view==='library'}">
<LibraryBrowser v-if="view==='library'" :key="browserKey" :initial="filters"/>
<AuthorCenter v-else-if="view==='authors'" @browse="go('library',$event)"/>
<QueueCenter v-else-if="view==='queues'"/>
<ResourceCenter v-else-if="view==='resources'"/>
<CompressionCenter v-else-if="view==='compression'"/>
<LibraryStatistics v-else-if="view==='statistics'"/>
</section>
</template>
</main>
</template>
