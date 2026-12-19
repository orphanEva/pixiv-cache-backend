import test from 'node:test'
import assert from 'node:assert/strict'
import {parseNovel,localImageMap} from '../src/novel-format.js'
test('novel formatting preserves text and supports documented tags',()=>{
  const pages=parseNovel('a[chapter:目录][uploadedimage:12][pixivimage:42-2][newpage][jump:1][b:粗][i:斜][[rb:字 > zi]][[emphasismark:强调 > ・]][[jumpuri:链接 > https://example.org]][unknown]<script>')
  assert.equal(pages.length,2)
  assert.deepEqual(pages[0].map(t=>t.type),['text','chapter','image','image'])
  assert.equal(pages[0][3].key,'novel-pixivimage-42-2')
  assert.deepEqual(pages[1].map(t=>t.type),['jump','b','i','rb','emphasismark','link','text'])
  assert.equal(pages[1].at(-1).text,'[unknown]<script>')
})
test('invalid links and malformed tags remain literal',()=>{
  for(const text of ['[[jumpuri:x > javascript:alert(1)]]','[[jumpuri:x > https://user:pass@example.org]]','[jump:0]','[[rb:invalid]]','[uploadedimage:../x]'])
    assert.ok(parseNovel(text).flat().every(t=>t.type==='text'))
})
test('local file map matches only registered inline image names',()=>{
  const file={filename:'novel-uploadedimage-12.png',download_url:'/media/novel/123/versions/2/novel-uploadedimage-12.png',file_type:'image'}
  assert.equal(localImageMap([file,{...file,filename:'0.png'},{...file,filename:'novel-pixivimage-42.png',download_url:null}]).get('novel-uploadedimage-12'),file)
  assert.equal(localImageMap([file,{...file,file_type:'novel_txt'}]).size,1)
})
