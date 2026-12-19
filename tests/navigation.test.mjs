import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {api, setKey} from '../src/api.js'

test('authentication uses only the lightweight key check, with no credentials in browser storage', async()=>{
  const app=readFileSync(new URL('../src/App.vue',import.meta.url),'utf8')
  const login=app.slice(app.indexOf('async function login()'),app.indexOf('function logout()'))
  assert.match(login,/api\('\/api\/auth\/check'\)/)
  assert.match(login,/go\('queues'\)/)
  assert.doesNotMatch(login,/library\/stats/)
  const previous=globalThis.fetch
  let seen
  try{
    globalThis.fetch=async(url,options)=>{seen={url,options};return new Response(JSON.stringify({authenticated:true}))}
    setKey('x'.repeat(32))
    assert.deepEqual(await api('/api/auth/check'),{authenticated:true})
    assert.equal(seen.options.headers['X-API-Key'],'x'.repeat(32))
    assert.equal(seen.options.credentials,'omit')
  }finally{setKey('');globalThis.fetch=previous}
})

test('statistics are mounted only on their own route and queue reads one page',()=>{
  const app=readFileSync(new URL('../src/App.vue',import.meta.url),'utf8')
  const queue=readFileSync(new URL('../src/QueueCenter.vue',import.meta.url),'utf8')
  const stats=readFileSync(new URL('../src/LibraryStatistics.vue',import.meta.url),'utf8')
  assert.match(app,/<LibraryStatistics v-else-if="view==='statistics'"/)
  assert.doesNotMatch(app,/api\('\/api\/library\/stats/)
  assert.match(queue,/page_size:20/)
  assert.match(stats,/api\('\/api\/library\/stats\/refresh','POST'\)/)
  assert.match(stats,/snapshot\.updated_at/)
})
