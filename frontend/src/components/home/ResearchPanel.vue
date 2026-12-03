<template>
  <section class="research">
    <div v-if="examples.length" class="examples">
      <a v-for="ex in examples" :key="ex.url" :href="ex.url" target="_blank" rel="noopener noreferrer">
        <img :src="ex.image" loading="lazy" alt=""><span>{{ex.caption}} · Pinterest ↗</span>
      </a>
    </div>
    <h3>画面参考图 <small v-if="glumoo">{{ total }} / 6</small></h3>
    <div class="actions">
      <button v-if="glumoo" type="button" class="reference-action" :disabled="disabled || working || !topic.trim() || total >= 6" @click="preview">按风格匹配</button>
      <button v-if="glumoo || !uploadCount" type="button" class="reference-action" :disabled="disabled || working" @click="browse">从参考库选图</button>
      <button v-if="glumoo" type="button" class="reference-action" :disabled="disabled || working || total >= 6" @click="$emit('upload')">上传参考图</button>
    </div>
    <p v-if="status" role="status">{{ status }}</p>
    <p v-if="glumoo && !browsing" class="reference-count">参考库 {{ picks.length }} 张 · 已上传 {{ uploadCount }} 张<span v-if="total < 6"> · 还差 {{ 6 - total }} 张</span></p>
    <div v-if="browsing">
      <p>库内已选 {{ draft.length }} 张<span v-if="uploadCount">，另有 {{ uploadCount }} 张上传图</span></p>
      <div class="actions">
        <button type="button" class="reference-action" :disabled="disabled || (!glumoo && draft.length !== 6)" @click="confirmPicks">确认选择</button>
        <button type="button" class="reference-action" @click="browsing=false">取消</button>
      </div>
      <p v-if="!library.length">参考库暂无可选图片，可以取消后上传自己的参考图。</p>
      <div class="library"><button type="button" v-for="p in library" :key="p.id" :aria-pressed="draft.some(x=>x.id===p.id)" :disabled="disabled || (draft.length >= capacity && !draft.some(x=>x.id===p.id))" @click="toggle(p)"><img loading="lazy" :src="p.url+'?preview=1'" alt="选择参考图"></button></div>
    </div>
    <div v-if="glumoo || !uploadCount" class="picks"><figure v-for="p in picks" :key="p.id"><img :src="p.url+'?preview=1'" loading="lazy" alt=""><figcaption>{{p.basis ? p.basis + ' · ' : ''}}{{p.reason}}</figcaption></figure></div>
  </section>
</template>
<script setup lang="ts">
import {ref,computed,watch} from 'vue'
import examplesData from '../../styleExamples.json'
import {listReferences,matchReferences,studioError,type Pick} from '../../api/studio'
const props=defineProps<{topic:string;styleId:string;disabled:boolean;uploadCount:number}>()
defineEmits<{(e:'upload'):void}>()
const glumoo=computed(()=>props.styleId.startsWith('glumoo'))
const examples=computed(()=>examplesData[props.styleId as keyof typeof examplesData]||[])
const picks=ref<Pick[]>([]),status=ref(''),busy=ref(false)
const browsing=ref(false),library=ref<Pick[]>([]),draft=ref<Pick[]>([])
const total = computed(() => props.uploadCount + picks.value.length)
const capacity = computed(() => Math.max(0, 6 - props.uploadCount))
const working = computed(() => busy.value || browsing.value)
let revision = 0
async function browse() {
  const current = revision
  busy.value = true
  try {
    if (!library.value.length) library.value = await listReferences()
    if (current !== revision) return
    draft.value = [...picks.value]
    browsing.value = true
    status.value = ''
  } catch(e) { status.value = studioError(e) } finally { busy.value = false }
}
function toggle(p: Pick) {
  if (draft.value.some(x => x.id === p.id)) draft.value = draft.value.filter(x => x.id !== p.id)
  else if (draft.value.length < capacity.value) draft.value.push({...p,reason:'手动选入本次参考',basis:'自选'})
}
function confirmPicks() {
  picks.value = [...draft.value]
  browsing.value = false
  status.value = ''
}
watch(() => [props.topic.trim(), props.styleId], () => {
  revision++
  picks.value = picks.value.filter(p => p.basis === '自选')
  browsing.value = false
  status.value = ''
})
watch(() => props.uploadCount, () => { status.value = ''; browsing.value = false })
async function preview() {
  const current = revision
  busy.value = true
  status.value = '正在比较主题和风格…'
  try {
    const result = await matchReferences(props.topic.trim(), props.styleId)
    if (current !== revision) return
    const ids = new Set(picks.value.map(p => p.id))
    const added: Pick[] = []
    for (const p of result) {
      if (ids.size >= capacity.value) break
      if (!ids.has(p.id)) {
        added.push(p)
        ids.add(p.id)
      }
    }
    picks.value = [...picks.value, ...added]
    status.value = total.value === 6 ? '参考图已选齐。' :
      (added.length ? '已保留匹配的参考图。' : '本次没有更多符合风格的参考图。') + '可从参考库自选或上传补齐。'
  } catch(e) {
    if (current === revision) status.value = studioError(e) + '。也可以从参考库选图或上传。'
  } finally { busy.value = false }
}
async function selectedFiles() {
  if (working.value || total.value !== 6) throw Error('请先确认六张参考图')
  return Promise.all(picks.value.map(async p=>{const r=await fetch(p.url);if(!r.ok)throw Error('参考图读取失败，请重试')
    const blob=await r.blob();return new File([blob],p.id,{type:blob.type})}))
}
defineExpose({picks,selectedFiles,working,total})
</script>
<style scoped>.research{margin-top:12px}.actions,.examples,.picks{display:flex;gap:9px;flex-wrap:wrap}.examples a,.picks figure{margin:0;max-width:155px;font-size:12px}.examples img,.picks img{width:140px;height:95px;object-fit:contain;display:block}.research ol{max-height:200px;overflow:auto;padding-left:22px}.research p{font-size:13px}.library{display:grid;grid-template-columns:repeat(auto-fill,minmax(70px,1fr));max-height:280px;overflow:auto;gap:5px}.library img{width:100%;height:85px;object-fit:cover}.library button{padding:2px;border:2px solid transparent}.library button[aria-pressed=true]{border-color:#2259de}
.research {text-align:left;margin-top:20px}
.research h3 {font-size:15px;margin:0 0 8px}
.reference-action {display:inline-flex;align-items:center;justify-content:center;width:auto;min-height:44px;padding:9px 15px;border:1px solid #c9d4e9;border-radius:9px;background:#f6f8fc;color:#25436f;line-height:1.35;font-family:inherit;font-size:14px;font-weight:600;white-space:nowrap;cursor:pointer}
.reference-action:hover:enabled {background:#eaf0fe;border-color:#849fd5}
.reference-action:disabled {color:#636d7d;background:#f6f7f9;cursor:default}
.reference-action:focus-visible {outline:3px solid #4d77ce;outline-offset:2px}
.research h3 small, .reference-count {font-size:13px;color:#536478;font-weight:500}
.library button:disabled {opacity:.6}
</style>
