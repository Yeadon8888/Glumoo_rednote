<template>
  <section class="research">
    <div class="heading">
      <h3>画面参考图 <small v-if="glumoo">{{ total }} / 6</small></h3>
      <button v-if="glumoo && (picks.length || skipped.length)" class="link"
        :disabled="disabled || working" type="button" @click="reset">重置匹配</button>
    </div>
    <div class="actions">
      <button v-if="glumoo" type="button" class="primary" :disabled="disabled || working || !canMatch"
        @click="preview()">{{ matchLabel }}</button>
      <button v-if="glumoo || !uploadCount" type="button" :disabled="disabled || working" @click="browse">从参考库选图</button>
      <button v-if="glumoo" type="button" :disabled="disabled || working || total >= 6" @click="$emit('upload')">上传参考图</button>
    </div>
    <p v-if="status" role="status">{{ status }}</p>
    <p v-if="glumoo && !browsing && !working && !status">
      <template v-if="!total">可以先按风格选图，填写主题后会结合宠物和场景匹配。直接生成大纲也会自动选图。</template>
      <template v-else-if="total < 6">已选 {{ total }} 张，生成大纲时自动补 {{ 6 - total }} 张。</template>
      <template v-else-if="!canMatch">六张已固定。解锁或移除一张后可继续匹配。</template>
      <template v-else>换一批只替换未锁定的推荐图，手选和上传的图片会保留。</template>
    </p>
    <div v-if="browsing" class="chooser">
      <div class="heading">
        <strong>已选 {{ draft.length }} / {{ capacity }} 张<span v-if="uploadCount"> · 已上传 {{ uploadCount }} 张</span></strong>
        <button class="link" type="button" :disabled="disabled" @click="draft = []">清空库内选择</button>
      </div>
      <input v-model="query" type="search" aria-label="搜索参考图" placeholder="搜索参考图，例如猫、俯拍、草地">
      <div class="library">
        <button v-for="p in filtered" :key="p.id" type="button" :title="p.reason"
          :aria-pressed="isChosen(p)" :disabled="disabled || (draft.length >= capacity && !isChosen(p))" @click="toggle(p)">
          <img loading="lazy" :src="p.url+'?preview=1'" :alt="p.reason">
          <span v-if="isChosen(p)">✓</span>
        </button>
      </div>
      <p v-if="!filtered.length">没有匹配的参考图，请换个关键词或上传图片。</p>
      <div class="actions">
        <button type="button" class="primary" :disabled="disabled || (!glumoo && draft.length !== 6)" @click="confirmPicks">确认选择</button>
        <button type="button" @click="browsing=false">取消</button>
      </div>
    </div>
    <template v-else-if="picks.length && (glumoo || !uploadCount)">
      <div v-if="glumoo" class="summary">
        <span v-if="uploadCount">上传 {{ uploadCount }}</span>
        <span v-if="fixed.size">已锁定 {{ fixed.size }}</span>
        <span v-for="[label,n] in counts" :key="label">{{ label }} {{ n }}</span>
      </div>
      <div class="picks">
        <figure v-for="(p,i) in picks" :key="p.id" :class="{fixed:fixed.has(p.id)}">
          <a :href="p.url" target="_blank" rel="noopener" :aria-label="'查看大图 · '+ p.reason">
            <img :src="p.url+'?preview=1'" loading="lazy" :alt="p.reason">
            <span class="badge">{{ uploadCount + i + 1 }} · {{ fixed.has(p.id) ? '已锁定' : basis(p) }}</span>
          </a>
          <figcaption>
            <strong v-if="p.different_pet">宠物不同，仅参考拍法</strong>
            <b v-else-if="p.match?.length">{{ p.match.join(' · ') }}</b>
            {{ p.reason }}
          </figcaption>
          <div v-if="glumoo" class="tools">
            <button type="button" :aria-pressed="fixed.has(p.id)" :disabled="disabled || working" @click="pin(p)">
              {{fixed.has(p.id) ? '解锁' : '锁定'}}
            </button>
            <button type="button" :disabled="disabled || working || fixed.has(p.id)" @click="preview(i)">换一张</button>
            <button type="button" :disabled="disabled || working" @click="remove(p)">移除</button>
          </div>
        </figure>
      </div>
    </template>
    <details v-if="examples.length">
      <summary>查看风格示例与 Pinterest 来源</summary>
      <div class="examples">
        <a v-for="ex in examples" :key="ex.url" :href="ex.url" target="_blank" rel="noopener noreferrer">
          <img :src="ex.image" loading="lazy" alt=""><span>{{ex.caption}} ↗</span>
        </a>
      </div>
    </details>
  </section>
</template>
<script setup lang="ts">
import {ref, computed, watch} from 'vue'
import examplesData from '../../styleExamples.json'
import {listReferences, matchReferences, studioError, type Pick} from '../../api/studio'

const props = defineProps<{topic:string; styleId:string; disabled:boolean; uploadCount:number}>()
defineEmits<{(e:'upload'):void}>()
const glumoo = computed(() => props.styleId.startsWith('glumoo'))
const examples = computed(() => examplesData[props.styleId as keyof typeof examplesData] || [])
const picks = ref<Pick[]>([])
const fixed = ref(new Set<string>())
const skipped = ref<string[]>([])
const status = ref('')
const busy = ref(false)
const browsing = ref(false)
const query = ref('')
const library = ref<Pick[]>([])
const draft = ref<Pick[]>([])
const manual = new Set<string>()
const total = computed(() => props.uploadCount + picks.value.length)
const capacity = computed(() => Math.max(0, 6 - props.uploadCount))
const working = computed(() => busy.value || browsing.value)
const canMatch = computed(() => fixed.value.size < capacity.value)
const matchLabel = computed(() => busy.value ? '匹配中…' : total.value === 6
  ? '换一批' : picks.value.length ? '补齐参考图' : '按风格匹配')
const filtered = computed(() => library.value.filter(p =>
  query.value.trim().toLowerCase().split(/\s+/).every(word =>
    [p.reason,p.basis,...(p.match || [])].join(' ').toLowerCase().includes(word))))
const counts = computed(() => {
  const result = new Map<string,number>()
  for (const p of picks.value) {
    if (!fixed.value.has(p.id)) result.set(basis(p), (result.get(basis(p)) || 0) + 1)
  }
  return result
})
function basis(p: Pick) {
  return ({'同风格参考':'同风格', '风格自带示例':'风格示例', '跨风格摄影参考':'跨风格借鉴',
    '审核库参考':'图库推荐'} as Record<string,string>)[p.basis || ''] || p.basis || '参考图'
}
let revision = 0
function invalidate() {
  revision++
  busy.value = browsing.value = false
  status.value = ''
}
function reset() {
  invalidate()
  skipped.value = []
  picks.value = []
  fixed.value.clear()
}
watch(() => [props.topic.trim(), props.styleId], () => {
  invalidate()
  skipped.value = []
  // Keep intentional picks, but don't show matches from the previous brief.
  picks.value = picks.value.filter(p => fixed.value.has(p.id)).map(p =>
    ({id:p.id, url:p.url, reason:p.reason, basis:'自选'}))
})
watch(() => props.uploadCount, invalidate)
function pin(p: Pick) {
  if (fixed.value.has(p.id)) fixed.value.delete(p.id)
  else fixed.value.add(p.id)
  status.value = ''
}
function remove(p: Pick) {
  fixed.value.delete(p.id)
  skipped.value = [...new Set([...skipped.value, p.id])]
  picks.value = picks.value.filter(item => item.id !== p.id)
  status.value = ''
}
async function browse() {
  const current = revision
  busy.value = true
  try {
    const items = await listReferences(props.topic.trim(), props.styleId)
    if (current !== revision) return
    manual.clear()
    draft.value = [...picks.value]
    library.value = [...items].sort((a,b) => Number(isChosen(b)) - Number(isChosen(a)))
    query.value = ''
    browsing.value = true
    status.value = ''
  } catch(e) {
    if (current === revision) status.value = studioError(e)
  } finally {
    if (current === revision) busy.value = false
  }
}
function isChosen(p: Pick) { return draft.value.some(x => x.id === p.id) }
function toggle(p: Pick) {
  if (isChosen(p)) draft.value = draft.value.filter(x => x.id !== p.id)
  else if (draft.value.length < capacity.value) {
    manual.add(p.id)
    draft.value.push(p)
  }
}
function confirmPicks() {
  skipped.value = [...new Set([...skipped.value, ...picks.value.filter(p => !isChosen(p)).map(p => p.id)])].filter(id => !draft.value.some(p => p.id === id))
  fixed.value = new Set(draft.value.filter(p =>
    fixed.value.has(p.id) || manual.has(p.id)).map(p => p.id))
  picks.value = [...draft.value]
  browsing.value = false
  status.value = ''
}
async function preview(index?: number) {
  if (working.value || !canMatch.value) return
  const current = revision
  const before = picks.value
  const keep = before.filter((p,i) => index !== undefined ? i !== index : total.value < 6 || fixed.value.has(p.id))
  const replaced = before.filter(p => !keep.includes(p)).map(p => p.id)
  const excluded = [...new Set([...skipped.value,...replaced])].filter(id => !keep.some(p => p.id === id))
  busy.value = true
  status.value = '正在比较风格、宠物和场景…'
  try {
    const result = await matchReferences(props.topic.trim(), props.styleId, keep.map(p => p.id),
      index === undefined ? capacity.value : before.length, excluded)
    if (current !== revision) return
    const byId = new Map(result.map(p => [p.id,p]))
    if (keep.some(p => !byId.has(p.id))) {
      status.value = '有已选图片无法读取，请移除后重试。'
      return
    }
    const additions = result.filter(p => !keep.some(item => item.id === p.id))
    if (additions.length < replaced.length) {
      status.value = '可用参考图不足，已保留原来的选择。'
      return
    }
    const next = before.map(p => byId.get(p.id) ?? additions.shift()!)
    picks.value = [...next,...additions]
    skipped.value = excluded
    status.value = ''
  } catch(e) {
    if (current === revision) status.value = studioError(e)
  } finally {
    if (current === revision) busy.value = false
  }
}
async function selectedFiles() {
  if (working.value || total.value !== 6) throw Error('请先确认六张参考图')
  return Promise.all(picks.value.map(async p => {
    const r = await fetch(p.url)
    if (!r.ok) throw Error('参考图读取失败，请重试')
    const blob = await r.blob()
    return new File([blob],p.id,{type:blob.type})
  }))
}
defineExpose({picks,selectedFiles,working,total,skipped})
</script>
<style scoped>
.research {text-align:left;margin-top:22px;color:#243655}
.heading,.actions,.summary,.tools,.examples {display:flex;align-items:center;flex-wrap:wrap;gap:8px}
.heading {justify-content:space-between;margin:0 0 10px}
h3 {font-size:16px;margin:0}
h3 small,p,details {color:#526782;font-weight:400;font-size:13px}
p,details,.summary {margin:12px 0;line-height:1.65}
button,input {font:inherit;border:1px solid #d0dced;border-radius:9px;background:white;color:#224779;cursor:pointer;font-size:14px;padding:10px 14px}
button:disabled {opacity:.52;cursor:default}
button:enabled:hover {background:#edf4ff}
.primary,.primary:enabled:hover {background:#074bbc;color:white;border-color:#074bbc}
.link,.tools button {border:0;padding:5px;background:transparent;color:#074bbc}
button:focus-visible,a:focus-visible {outline:3px solid #679df4;outline-offset:1px}
.summary span {font-size:12px;color:#375586;background:#eef4fd;padding:3px 8px;border-radius:6px}
.picks {display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
figure {display:flex;flex-direction:column;margin:0;overflow:hidden;border-radius:12px;border:1px solid #dce4f0;background:white}
figure.fixed {border-color:#3675d8;box-shadow:0 0 0 1px #3675d8}
figure a {position:relative;display:block;background:#f1f4f8}
figure img {width:100%;height:clamp(148px,16vw,205px);object-fit:contain;display:block}
.badge {position:absolute;top:7px;left:7px;font-size:11px;background:#142c4bd9;color:white;border-radius:5px;padding:3px 7px}
.fixed .badge {background:#074bbc}
figcaption {padding:10px 11px;font-size:12px;line-height:1.65;flex:1;color:#50637e}
figcaption b,figcaption strong {display:block;color:#074bbc;margin-bottom:5px}
figcaption strong {color:#99520e}
.tools {border-top:1px solid #e9edf4;padding:4px;justify-content:space-around;gap:0}
.tools button {font-size:13px;min-height:34px;padding:3px 5px}
.chooser {padding:14px;background:#f6f8fc;margin:12px 0;border-radius:12px;font-size:14px}
input {width:100%;cursor:text}
.library {display:grid;grid-template-columns:repeat(auto-fill,minmax(84px,1fr));max-height:350px;overflow:auto;gap:6px;margin:12px 0}
.library img {width:100%;height:112px;object-fit:contain;display:block}
.library button {position:relative;padding:2px;border:2px solid transparent}
.library button[aria-pressed=true] {border-color:#2259de}
.library span {position:absolute;right:4px;top:4px;background:#074bbc;color:white;border-radius:50%;width:20px}
summary {cursor:pointer}
.examples a {margin-top:8px;max-width:150px;font-size:12px}
.examples img {width:140px;height:95px;object-fit:contain;display:block}
@media(max-width:1050px){.picks{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:500px){.picks{gap:7px}.actions button{font-size:13px;padding:9px 8px}.tools button{font-size:12px;padding:3px}figcaption{padding:8px}}
</style>
