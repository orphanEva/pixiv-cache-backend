// Presentation only: server's limiter and queue guards remain authoritative.
const states = {
  running: ['运行中','ok'],
  user_paused: ['已暂停','muted'],
  disabled: ['未开放同步','muted'],
  challenge_paused: ['远端验证暂停','error'],
  remote_paused: ['远端请求暂停','error'],
  remote_unavailable: ['请求限流器不可用','error'],
  rate_limited: ['远端限流等待','muted'],
  auth_cooldown: ['主账号认证冷却','error'],
  auth_failed: ['主账号认证异常','error']
}
export function syncLabel(status){
  return states[status?.sync_state]??states[status?.sync_paused?'user_paused':'running']
}
export function remoteBlocked(remote){
  return ['manual_pause','unavailable'].includes(remote?.state)
}
export function canResumeSync(status){
  return Boolean(status?.sync_rollout_enabled&&status?.archive_mounted&&!remoteBlocked(status?.remote_requests))
}
export function canAcknowledge(status){
  const remote=status?.remote_requests
  return Boolean(status?.sync_rollout_enabled&&status?.archive_mounted&&status?.sync_paused&&
    remote?.state==='manual_pause'&&['challenge','operator_pause'].includes(remote.reason)&&
    status?.archive_queue?.running===0&&(status?.public_queue?.running??0)===0)
}
export function accountState(account, remote, syncState){
  if(remote?.state==='manual_pause')return [remote.reason==='challenge'?'远端验证暂停':'远端请求暂停','error']
  if(remote?.state==='unavailable')return ['请求限流器不可用','error']
  if(remote?.shared_cooldown_ms>0)return ['远端限流等待','muted']
  if(account.role==='primary'&&syncState==='auth_failed')return ['认证异常','error']
  if(account.auth_cooldown>0)return ['认证冷却','error']
  if(account.tasks?.length)return ['处理中','ok']
  if(account.auth_cooldown==null)return ['认证状态未知','muted']
  return ['空闲','muted']
}
