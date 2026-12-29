// Keep batch results incrementally so an interrupted request never hides already published jobs.
export async function submitRecheckPages(api,payload,onProgress,shouldStop=()=>false){
  let cursor=null
  const totals={}
  do{
    if(shouldStop())break
    const result=await api('/api/dashboard/resources/recheck/bulk','POST',{...payload,cursor})
    for(const [k,v] of Object.entries(result.counts||{}))totals[k]=(totals[k]||0)+v
    onProgress({...totals})
    const next=result.next_cursor
    if(next&&JSON.stringify(next)===JSON.stringify(cursor))throw new Error('批次游标未推进')
    cursor=next
  }while(cursor)
  return {...totals}
}
