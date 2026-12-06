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
