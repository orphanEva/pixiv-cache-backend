// Only recognize documented Pixiv syntax. Everything else remains literal text.
const pattern = /\[\[(rb|jumpuri|emphasismark):([^\[\]\n]*?)\]\]|\[(uploadedimage|pixivimage):([0-9]{1,20}(?:-[0-9]{1,6})?)\]|\[(chapter|jump|b|i):([^\[\]\n]*)\]|\[newpage\]/g

function safeURL(value) {
  try {
    const url = new URL(value)
    if (['https:', 'http:'].includes(url.protocol) && !url.username && !url.password) return url.href
  } catch {}
  return null
}

export function parseNovel(text) {
  const pages = [[]]
  let cursor = 0
  const append = token => pages.at(-1).push(token)
  text = String(text ?? '')
  for (const match of text.matchAll(pattern)) {
    if (match.index > cursor) append({type:'text', text:text.slice(cursor,match.index)})
    cursor = match.index + match[0].length
    const [,doubleKind,doubleBody,imageKind,id,kind,body] = match
    if (imageKind) append({type:'image', key:`novel-${imageKind}-${id}`, id, raw:match[0]})
    else if (match[0] === '[newpage]') pages.push([])
    else if (doubleKind) {
      const split = doubleBody.indexOf('>')
      const label = doubleBody.slice(0,split).trim(), value = doubleBody.slice(split+1).trim()
      if (split < 0 || !label || !value) append({type:'text',text:match[0]})
      else if(doubleKind === 'jumpuri') {
        const url = safeURL(value)
        append(url ? {type:'link',text:label,url} : {type:'text',text:match[0]})
      } else if(doubleKind === 'emphasismark' && [...value].length !== 1) append({type:'text',text:match[0]})
      else append({type:doubleKind,text:label,value})
    } else if (kind === 'jump') {
      const page = Number(body)
      append(/^[1-9][0-9]*$/.test(body)&&Number.isSafeInteger(page) ? {type:'jump',page,raw:match[0]} : {type:'text',text:match[0]})
    } else append({type:kind,text:body})
  }
  if (cursor < text.length) append({type:'text',text:text.slice(cursor)})
  return pages
}

export function localImageMap(files) {
  const map = new Map()
  for (const file of files || []) {
    const match = /^(novel-(?:uploadedimage|pixivimage)-[0-9]{1,20}(?:-[0-9]{1,6})?)\.(?:jpg|jpeg|png|gif|webp)$/i.exec(file.filename || '')
    if (file.file_type === 'image' && match && file.download_url) map.set(match[1],file)
  }
  return map
}
