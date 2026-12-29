import test from 'node:test'
import assert from 'node:assert/strict'
import {submitRecheckPages} from '../src/resource-requeue.js'

test('bulk resource submission preserves account selection, advances cursor and accumulates counts',async()=>{
  const bodies=[],progress=[]
  const totals=await submitRecheckPages(async(path,method,body)=>{
    assert.equal(path,'/api/dashboard/resources/recheck/bulk')
    assert.equal(method,'POST')
    bodies.push(body)
    return bodies.length===1?{counts:{queued:2,resources:3,merged:1},next_cursor:['illust','50']}:
      {counts:{queued:1,resources:2,skipped_account_ineligible:1},next_cursor:null}
  },{account_user_id:'99',priority:'normal'},x=>progress.push(x))
  assert.deepEqual(bodies.map(b=>b.cursor),[null,['illust','50']])
  assert.ok(bodies.every(b=>b.account_user_id==='99'&&b.priority==='normal'))
  assert.deepEqual(totals,{queued:3,resources:5,merged:1,skipped_account_ineligible:1})
  assert.equal(progress[0].queued,2)
})
test('stop leaves previously submitted batch intact',async()=>{
  let calls=0
  const totals=await submitRecheckPages(async()=>{calls++;return {counts:{queued:2},next_cursor:['novel','7']}},{},()=>{},()=>calls>0)
  assert.equal(calls,1)
  assert.deepEqual(totals,{queued:2})
})
