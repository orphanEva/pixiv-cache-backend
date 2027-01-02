// V10 exposes actual types in list filters, namespaces in detail paths.
import {query} from './api.js'
export const types=[['novel','小说'],['illust','插画'],['manga','漫画'],['ugoira','动图']]
export const label=t=>Object.fromEntries(types)[t]??t
export const namespace=t=>t==='novel'?'novel':'illust'
const id=value=>{const s=String(value);if(!/^[1-9]\d{0,31}$/.test(s))throw new Error('无效 ID');return s}
export const workPath=(work,extra={})=>query('/api/library/works/'+namespace(work.kind??work.type)+'/'+id(work.pixiv_id),extra)
export const historyPath=(work,cursor)=>query('/api/library/works/'+namespace(work.kind??work.type)+'/'+id(work.pixiv_id)+'/history',{before_version:cursor,limit:30})
export const bodyPath=(work,version)=>query('/api/library/novels/'+id(work.pixiv_id)+'/body',{version})
export function listPath({kind,series=false,q='',author='',tag='',cursor=null}){
  if(!types.some(([k])=>k===kind)||series&&!['novel','manga'].includes(kind))throw new Error('无效分类')
  return query('/api/library/'+(series?'series':'works'),{kind,q,author_id:author,before_id:cursor,limit:30,...(!series&&tag?{tag}:{})})
}
export function chapterPath(series,cursor){
  return query('/api/library/series/'+series.type+'/'+id(series.pixiv_id),{limit:50,after_order:cursor?.after_order,after_work_id:cursor?.after_work_id})
}
// Never interpret an opaque cursor as a numeric page number.
export function nextPage(trail,cursor){if(cursor==null||JSON.stringify(cursor)===JSON.stringify(trail.at(-1)))return trail;return [...trail,cursor]}
export const prevPage=trail=>trail.length>1?trail.slice(0,-1):trail
export const mediaFile=url=>url?{download_url:url}:null
export const tagName=t=>typeof t==='string'?t:t?.name
export const tagLabel=t=>typeof t==='string'?t:t?.translated_name||t?.name
export const resultLabel=value=>({queued:'已入队',duplicate:'已在队列',paused:'同步已暂停',busy:'系统忙，请稍后重试',full:'队列已满',complete:'本批处理完成'})[value]??String(value??'未知')
export function requeuePath(mode,cursor){return query('/api/resources/requeue',{limit:100,mode,after_kind:cursor?.kind,after_id:cursor?.id})}
export function canContinueRequeue(result,previous){return result?.outcome==='complete'&&result.next_cursor!=null&&JSON.stringify(result.next_cursor)!==JSON.stringify(previous)}
