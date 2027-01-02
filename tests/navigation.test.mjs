import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync,readdirSync} from 'node:fs'
import {api,setKey,mediaBlob,novelBody,ApiError} from '../src/api.js'
import {workPath,historyPath,bodyPath,listPath,chapterPath,nextPage,prevPage,requeuePath,canContinueRequeue} from '../src/v10-contract.js'
const src=name=>readFileSync(new URL('../src/'+name,import.meta.url),'utf8')
test('authentication checks key only; no browser storage or cross-origin redirect',async()=>{
 const app=src('App.vue'),login=app.slice(app.indexOf('async function login()'),app.indexOf('function logout()'))
 assert.match(login,/api\('\/api\/auth\/check'\)/);assert.match(login,/go\('queues'\)/)
 assert.doesNotMatch(login,/library\/stats/)
 assert.doesNotMatch(app,/localStorage|sessionStorage/)
 const old=globalThis.fetch
 try{
  globalThis.fetch=async(url,options)=>{assert.equal(url,'/api/auth/check');assert.equal(options.headers['X-API-Key'],'x'.repeat(32));assert.equal(options.credentials,'omit');assert.equal(options.redirect,'error');return new Response('{"authenticated":true}')}
  setKey('x'.repeat(32));assert.deepEqual(await api('/api/auth/check'),{authenticated:true})
  await assert.rejects(()=>api('https://example.invalid/api/secret'))
 }finally{setKey('');globalThis.fetch=old}
})
test('uses Pixiv id, media namespace and actual list kind separately',()=>{
 assert.equal(workPath({id:1,pixiv_id:'123',type:'manga'}),'/api/library/works/illust/123')
 assert.equal(workPath({id:2,pixiv_id:'123',type:'novel'},{version:3}),'/api/library/works/novel/123?version=3')
 assert.equal(historyPath({pixiv_id:'123',type:'ugoira'},8),'/api/library/works/illust/123/history?before_version=8&limit=30')
 assert.equal(bodyPath({pixiv_id:'123'},3),'/api/library/novels/123/body?version=3')
 assert.equal(listPath({kind:'manga',q:'42',cursor:7}),'/api/library/works?kind=manga&q=42&before_id=7&limit=30')
 assert.equal(listPath({kind:'novel',series:true,author:'33'}),'/api/library/series?kind=novel&author_id=33&limit=30')
 assert.throws(()=>listPath({kind:'illust',series:true}))
 assert.throws(()=>listPath({kind:''}))
})
test('opaque pagination retains prior cursor; null chapter order omitted',()=>{
 const c={after_order:null,after_work_id:'789'}
 assert.equal(chapterPath({id:1,pixiv_id:'55',type:'manga'},c),'/api/library/series/manga/55?limit=50&after_work_id=789')
 assert.equal(chapterPath({pixiv_id:'55',type:'novel'},{after_order:7,after_work_id:'9'}),'/api/library/series/novel/55?limit=50&after_order=7&after_work_id=9')
 assert.deepEqual(nextPage([null],c),[null,c]);assert.deepEqual(prevPage([null,c]),[null])
 assert.deepEqual(nextPage([null,c],c),[null,c]);assert.deepEqual(nextPage([null],null),[null])
})
test('bulk requeue stops on full/paused/busy and does not invent account selector',()=>{
 const c={kind:'illust',id:'44'}
 assert.equal(requeuePath('local',c),'/api/resources/requeue?limit=100&mode=local&after_kind=illust&after_id=44')
 assert.equal(canContinueRequeue({outcome:'complete',next_cursor:c},null),true)
 for(const outcome of ['paused','busy','full'])assert.equal(canContinueRequeue({outcome,next_cursor:c},null),false)
 assert.equal(canContinueRequeue({outcome:'complete',next_cursor:c},c),false)
 assert.equal(canContinueRequeue({outcome:'complete',next_cursor:null},c),false)
})
test('binary and plain novel reads use authenticated bounded same-origin fetch',async()=>{
 const old=globalThis.fetch
 try{
  let calls=0;setKey('test-key')
  globalThis.fetch=async(url,opts)=>{calls++;assert.equal(opts.headers['X-API-Key'],'test-key');assert.equal(opts.redirect,'error');return url.includes('/body')?new Response('正文',{headers:{'Content-Type':'text/plain; charset=utf-8'}}):new Response(new Uint8Array([1,2]),{headers:{'Content-Type':'image/png'}})}
  assert.equal(await novelBody('/api/library/novels/1/body?version=2'),'正文')
  assert.equal((await mediaBlob({download_url:'/media/illust/1/versions/2/3'},undefined,10)).size,2)
  assert.equal((await mediaBlob({download_url:'/api/library/authors/3/avatar'},undefined,10)).type,'image/png')
  await assert.rejects(()=>mediaBlob({download_url:'/media/manga/1/versions/2/3'},undefined,10))
  await assert.rejects(()=>mediaBlob({download_url:'https://example.invalid/x'},undefined,10))
  await assert.rejects(()=>mediaBlob({download_url:'/media/illust/1/versions/2/3'},undefined,1),/大小限制/)
  assert.equal(calls,4)
  globalThis.fetch=async()=>new Response('{"detail":"冷缓存"}',{status:503,headers:{'Retry-After':'7'}})
  await assert.rejects(()=>api('/api/library/stats'),e=>e instanceof ApiError&&e.status===503&&e.retryAfter===7)
 }finally{setKey('');globalThis.fetch=old}
})
test('retired endpoints absent from all active source; list media lifecycle remains bounded',()=>{
 const files=readdirSync(new URL('../src',import.meta.url)).filter(x=>/\.(js|vue)$/.test(x))
 for(const f of files) assert.doesNotMatch(src(f),/\/api\/(?:library\/browse|sync\/sources|sync\/author-relations|dashboard\/|ops\/|media-jobs|account-migration)/,f)
 const app=src('App.vue'),browse=src('LibraryBrowser.vue'),asset=src('MediaAsset.vue')
 assert.match(app,/<LibraryStatistics v-else-if="view==='statistics'"/)
 assert.match(browse,/v-show="screen==='list'"/)
 assert.match(browse,/novelBody\(bodyPath\(d,d.version\)/)
 assert.match(browse,/videoFile&&videoRequested/)
 assert.match(browse,/unload-offscreen/)
 assert.match(asset,/URL\.revokeObjectURL/)
 assert.match(asset,/controller\?\.abort/)
 assert.match(src('LibraryStatistics.vue'),/e.retryAfter\*1000/)
 assert.match(src('QueueCenter.vue'),/\/api\/sync\//)
 assert.match(src('AuthorCenter.vue'),/restrict_mode,'PATCH'/)
})
