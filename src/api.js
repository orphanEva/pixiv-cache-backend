let key = ''
export function setKey(value) { key = value }
export function query(path, params = {}) {
  const q = new URLSearchParams()
  for (const [k,v] of Object.entries(params)) if(v !== '' && v !== null && v !== undefined) q.set(k, String(v))
  return q.size ? path + '?' + q : path
}
export async function api(path, method = 'GET', body) {
  const headers = {'X-API-Key': key}
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const r = await fetch(path,{method,headers,body:body===undefined?undefined:JSON.stringify(body),cache:'no-store',credentials:'omit'})
  const data = await r.json().catch(()=>null)
  if (!r.ok) throw new Error('HTTP '+r.status+': '+(typeof data?.detail==='string'?data.detail:JSON.stringify(data?.detail??'请求失败')))
  return data
}

export async function mediaBlob(file, signal, limit) {
  if (!file?.download_url || !/^\/media\/[a-z]+\/\d+\/versions\/\d+\/[^/?#]+$/.test(file.download_url)) throw new Error('媒体地址不可用')
  if (Number(file.size_bytes)>limit) throw new Error('文件超过本次浏览大小限制')
  const r=await fetch(file.download_url,{headers:{'X-API-Key':key},signal,credentials:'omit',cache:'no-store',redirect:'error'})
  if(!r.ok) throw new Error('媒体 HTTP '+r.status)
  const mime=(r.headers.get('Content-Type')||'').split(';')[0]
  if(!/^image\/(jpeg|png|gif|webp|avif|bmp)$|^video\/(mp4|webm|ogg)$/.test(mime)) throw new Error('不支持的媒体格式')
  const reader=r.body?.getReader()
  if(!reader) throw new Error('无法读取媒体流')
  const chunks=[];let bytes=0
  try {
    for(;;){const {done,value}=await reader.read();if(done)break;bytes+=value.byteLength;if(bytes>limit)throw new Error('文件超过本次浏览大小限制');chunks.push(value)}
    return new Blob(chunks,{type:mime})
  } finally {await reader.cancel().catch(()=>{});reader.releaseLock()}
}
