<template>
  <div class="container editions">
    <header>
      <div>
        <h1 class="page-title">双平台图文</h1>
        <p class="page-subtitle">{{ store.topic }}</p>
      </div>
      <div class="actions">
        <button class="btn" @click="$emit('reset')">再来一篇</button>
        <a v-if="copy" class="btn btn-primary" :href="download('dual')">下载两版 · ZIP</a>
      </div>
    </header>
    <p v-if="failure" role="alert">{{ failure }} <button @click="load">重新读取</button></p>
    <p v-else-if="!copy" role="status">正在读取双语图文…</p>
    <template v-else>
      <div class="toolbar">
        <div class="switch" aria-label="切换发布平台">
          <button :aria-pressed="!english" @click="channel = 'xiaohongshu'">小红书 · 中文</button>
          <button :aria-pressed="english" @click="channel = 'instagram'">Instagram · 英文</button>
        </div>
        <a :href="download(channel)">下载本版图片和 Word ↓</a>
      </div>
      <div class="spread">
        <section class="card gallery" aria-label="轮播预览">
          <a :href="photo(index)" target="_blank" rel="noopener">
            <img class="hero" :src="photo(index)" :alt="label(index)">
          </a>
          <div class="legend">
            <strong>{{ label(index) }}</strong>
            <span>1080 × 1440</span>
            <a :href="photo(index)" :download="channel + '-' + label(index) + '.png'">下载单图</a>
          </div>
          <div class="rail">
            <button v-for="i in [6,0,1,2,3,4,5]" :key="i" :aria-pressed="i === index" @click="index = i">
              <img :src="photo(i, true)" :alt="label(i)">
            </button>
          </div>
        </section>
        <section class="card prose">
          <template v-if="copy.titles">
            <h2>标题备选</h2>
            <button class="title-option" v-for="title in copy.titles" :key="title" @click="write(title)">
              {{ title }} <span>{{ copied === title ? '已复制' : '复制' }}</span>
            </button>
          </template>
          <div class="legend">
            <h2>{{ english ? 'Instagram caption' : '小红书正文与标签' }}</h2>
            <button @click="write(copy.post)">{{ copied === copy.post ? '已复制' : '复制发布稿' }}</button>
          </div>
          <p :lang="english ? 'en' : 'zh'">{{ copy.post }}</p>
          <small v-if="!english">{{ Array.from(copy.post).length }} / 900 字符 · 发布时请勾选「含 AI 合成内容」</small>
          <div class="legend">
            <h2>{{ english ? 'First comment' : '评论区引导' }}</h2>
            <button @click="write(copy.comment)">{{ copied === copy.comment ? '已复制' : '复制首评' }}</button>
          </div>
          <p>{{ copy.comment }}</p>
          <details v-if="copy.translation">
            <summary>中文原稿的英文译文 · 仅供核对</summary>
            <p lang="en">{{ copy.translation }}</p>
          </details>
          <span role="status">{{ message }}</span>
        </section>
      </div>
    </template>
  </div>
</template>
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { getHistory, type HistoryDetail } from '../../api'
import { useGeneratorStore } from '../../stores/generator'

defineEmits<{ (e: 'reset'): void }>()
const store = useGeneratorStore()
const channel = ref<'xiaohongshu' | 'instagram'>('xiaohongshu')
const english = computed(() => channel.value === 'instagram')
const record = ref<HistoryDetail>()
const copy = computed(() => record.value?.content?.[channel.value])
const index = ref(6)
const copied = ref('')
const message = ref('')
const failure = ref('')
const label = (i: number) => i === 6 ? '封面' : '正文 ' + (i + 1)
const download = (platform: string) => '/api/history/' + record.value?.id + '/download?platform=' + platform
const photo = (i: number, thumb = false) =>
  '/api/images/' + record.value?.images.task_id + '/' + i + '.png?platform=' + channel.value + '&thumbnail=' + thumb

async function load() {
  failure.value = ''
  const result = store.recordId ? await getHistory(store.recordId) : null
  const data = result?.record
  if (!data?.content?.instagram || !data.content.xiaohongshu || data.status !== 'completed') {
    failure.value = '两版内容尚未就绪，请从历史记录查看进度。'
    return
  }
  record.value = data
}
async function write(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    copied.value = text
    message.value = ''
  } catch {
    message.value = '浏览器未允许复制，请选中文字手动复制。'
  }
}
onMounted(load)
</script>
<style scoped>
.editions {max-width:1160px;margin:auto}
header,.toolbar,.legend,.actions,.switch {display:flex;align-items:center;flex-wrap:wrap;gap:12px}
header,.toolbar,.legend {justify-content:space-between}
.toolbar {margin:26px 0 18px}
a,button {font:inherit;font-size:14px;font-weight:600;color:#074bbc;text-decoration:none;cursor:pointer}
button {border:none;background:transparent;padding:6px 0}
.actions .btn {background:white;padding:12px 18px}
.actions .btn-primary,.switch [aria-pressed=true] {background:#074bbc;color:white}
.switch {gap:2px;padding:4px;background:#e7edf7;border-radius:13px}
.switch button {padding:11px 16px;border-radius:10px;color:#425574}
.spread {display:grid;grid-template-columns:minmax(0,4fr) minmax(0,5fr);gap:22px;align-items:start}
.gallery,.prose {min-width:0;padding:20px}
.hero,.rail img {display:block;width:100%;border-radius:10px;object-fit:contain}
.hero {aspect-ratio:3/4}
.rail {display:grid;grid-template-columns:repeat(7,1fr);gap:5px}
.rail button {border:2px solid transparent;border-radius:8px;padding:2px}
.rail [aria-pressed=true] {border-color:#074bbc}
.rail img {border-radius:4px}
.legend {margin:16px 0;font-size:14px}
.prose {padding:26px;overflow-wrap:anywhere}
.prose h2 {font-size:17px;margin:0}
.prose p {white-space:pre-wrap;line-height:1.8;margin:0 0 14px;color:#24344d}
.prose small,.legend span {color:#586b81}
.prose .legend {border-top:1px solid #e3e8ef;padding-top:16px}
.prose .legend:first-child {border:none;padding-top:0;margin-top:0}
.title-option {display:flex;justify-content:space-between;width:100%;text-align:left;padding:12px;background:#f4f7fc;margin-top:8px;border-radius:8px;color:#24344d}
.title-option span {flex:none;color:#074bbc}
summary {cursor:pointer;color:#074bbc;font-size:14px;margin:16px 0}
@media(max-width:960px){.spread{grid-template-columns:1fr}.gallery,.prose{padding:14px}.switch button{font-size:13px;padding:11px 9px}}
</style>
