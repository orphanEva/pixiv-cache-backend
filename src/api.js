let key = ''
export function setKey(value) { key = value }
export function query(path, params = {}) {
  const q = new URLSearchParams()
  for (const [k,v] of Object.entries(params)) if(v !== '' && v !== null && v !== undefined) q.set(k, String(v))
  return q.size ? path + '?' + q : path
}
export class ApiError extends Error {
  constructor(response, detail) {
    super('HTTP '+response.status+': '+detail)
    this.status=response.status
    this.retryAfter=Math.max(1,Math.min(120,Number(response.headers.get('Retry-After'))||5))
  }
}
function localPath(path) {
  if(typeof path!=='string'||!/^\/(api|media)\//.test(path)||path.includes('\\')||path.split('?')[0].split('/').some(p=>p==='..'||p==='.')) throw new Error('接口地址不可用')
  return path
}
async function request(path, method='GET', body, signal) {
  const headers={'X-API-Key':key}
  if(body!==undefined)headers['Content-Type']='application/json'
  const r=await fetch(localPath(path),{method,headers,body:body===undefined?undefined:JSON.stringify(body),signal,cache:'no-store',credentials:'omit',redirect:'error'})
  if(!r.ok){const data=await r.json().catch(()=>null);throw new ApiError(r,typeof data?.detail==='string'?data.detail:JSON.stringify(data?.detail??'请求失败'))}
  return r
}
export async function api(path, method='GET', body, signal) {
  return (await request(path,method,body,signal)).json()
}
export async function novelBody(path, signal) {
  if(!/^\/api\/library\/novels\/[1-9]\d*\/body(?:\?version=[1-9]\d*)?$/.test(path))throw new Error('正文地址不可用')
  const r=await request(path,'GET',undefined,signal)
  if(!(r.headers.get('Content-Type')||'').startsWith('text/plain'))throw new Error('正文格式不正确')
  return new TextDecoder().decode(await (await boundedBlob(r,32*1024*1024,'text/plain')).arrayBuffer())
}
async function boundedBlob(r,limit,mime) {
  if(Number(r.headers.get('Content-Length'))>limit)throw new Error('文件超过本次浏览大小限制')
  const reader=r.body?.getReader()
  if(!reader)throw new Error('无法读取媒体流')
  const chunks=[];let bytes=0
  try {
    for(;;){const {done,value}=await reader.read();if(done)break;bytes+=value.byteLength;if(bytes>limit)throw new Error('文件超过本次浏览大小限制');chunks.push(value)}
    return new Blob(chunks,{type:mime})
  } finally {await reader.cancel().catch(()=>{});reader.releaseLock()}
}
export async function mediaBlob(file,signal,limit) {
  if(!file?.download_url||!/^\/(?:media\/(?:novel|illust)\/[1-9]\d*\/versions\/[1-9]\d*\/[1-9]\d*|api\/library\/authors\/[1-9]\d*\/avatar)$/.test(file.download_url))throw new Error('媒体地址不可用')
  if(Number(file.size_bytes)>limit)throw new Error('文件超过本次浏览大小限制')
  const r=await request(file.download_url,'GET',undefined,signal)
  const mime=(r.headers.get('Content-Type')||'').split(';')[0]
  if(!/^image\/(jpeg|png|gif|webp|avif|bmp)$|^video\/(mp4|webm|ogg)$/.test(mime))throw new Error('不支持的媒体格式')
  return boundedBlob(r,limit,mime)
}
