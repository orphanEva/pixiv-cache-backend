import test from 'node:test'
import assert from 'node:assert/strict'
import {syncLabel,remoteBlocked,canResumeSync,canAcknowledge,accountState} from '../src/runtime-state.js'

const base={sync_paused:true,sync_rollout_enabled:true,archive_mounted:true,archive_queue:{running:0},public_queue:{running:0}}
const challenge={state:'manual_pause',reason:'challenge',shared_cooldown_ms:0}

test('challenge blocks normal sync resume and explicit acknowledgment requires drained paused sync',()=>{
  const s={...base,remote_requests:challenge,sync_state:'challenge_paused'}
  assert.equal(syncLabel(s)[0],'远端验证暂停')
  assert.equal(canResumeSync(s),false)
  assert.equal(canAcknowledge(s),true)
  assert.equal(canAcknowledge({...s,sync_paused:false}),false)
  assert.equal(canAcknowledge({...s,archive_queue:{running:1}}),false)
  assert.equal(canAcknowledge({...s,public_queue:{running:1}}),false)
  assert.equal(canAcknowledge({...s,remote_requests:{state:'manual_pause',reason:null}}),false)
})

test('account labels prioritize shared gate and show unknown primary auth accurately',()=>{
  const a={role:'primary',auth_cooldown:null,tasks:[]}
  assert.equal(accountState(a,challenge,'challenge_paused')[0],'远端验证暂停')
  assert.equal(accountState(a,{state:'ready'},'running')[0],'认证状态未知')
  assert.equal(accountState({...a,auth_cooldown:40},{state:'ready'},'auth_cooldown')[0],'认证冷却')
  assert.equal(accountState({...a,auth_cooldown:0},{state:'ready'},'auth_failed')[0],'认证异常')
  assert.equal(accountState({...a,auth_cooldown:0},{state:'cooldown',shared_cooldown_ms:100},'rate_limited')[0],'远端限流等待')
  assert.equal(remoteBlocked({state:'cooldown'}),false)
  assert.equal(canResumeSync({...base,remote_requests:{state:'cooldown'}}),true)
})
