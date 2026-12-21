import type { ComputedRef } from 'vue'
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { useGeneratorStore } from '../stores/generator'
import { generateImagesPost } from '../api'
import { formatErrorMessage, normalizeApiError, type AppError } from '../utils/errors'
import { useGenerationRestore } from './useGenerationRestore'

export function useGenerationRunner(
  hasFailedImages: ComputedRef<boolean>,
  setError: (error: AppError | null) => void
) {
  const router = useRouter()
  const store = useGeneratorStore()
  const { ensureRecord, restoreFromHistory } = useGenerationRestore()
  const redirectTimer = ref<number | null>(null)
  let isUnmounted = false

  async function startGenerationFlow() {
    if (store.outline.pages.length === 0) {
      router.push('/')
      return
    }

    const recordId = store.recordId
    if (await restoreFromHistory()) {
      if (isUnmounted) return
      if (store.platform === 'dual' && store.progress.status === 'generating') {
        redirectTimer.value = window.setTimeout(startGenerationFlow, 5000)
      }
      if (store.platform === 'dual' && store.stage === 'result') router.replace('/result')
      return
    }

    if (isUnmounted || recordId !== store.recordId) return
    if (store.platform === 'dual' && (!store.productImages.length || store.taskId)) {
      store.progress.status = 'error'
      setError(normalizeApiError('请从历史记录查看进度。未提交的草稿需要回到创作中心重选产品。', '无法恢复素材'))
      return
    }
    await ensureRecord()
    if (isUnmounted) return
    const active = () => !isUnmounted && (!recordId || store.recordId === recordId)

    store.startGeneration()

    generateImagesPost(
      store.outline.pages,
      null,
      store.outline.raw,
      (event) => {
        console.log('Progress:', event)
      },
      (event) => {
        if (!active()) return
        console.log('Complete:', event)
        if (event.image_url) {
          store.updateProgress(event.index, 'done', event.image_url)
        }
      },
      (event) => {
        if (!active()) return
        console.error('Error:', event)
        store.updateProgress(
          event.index,
          'error',
          undefined,
          formatErrorMessage(event.error || event.message || '图片生成失败', '图片生成失败')
        )
      },
      (event) => {
        if (!active()) return
        console.log('Finish:', event)
        store.finishGeneration(event.task_id)

        if (!hasFailedImages.value) {
          redirectTimer.value = window.setTimeout(() => {
            if (!isUnmounted) {
              router.replace('/result')
            }
          }, 1000)
        }
      },
      (err) => {
        if (!active()) return
        console.error('Stream Error:', err)
        store.progress.status = 'error'
        store.images = store.images.filter(img => img.status === 'done')
        setError(normalizeApiError(err, '生成失败'))
      },
      store.userImages.length > 0 ? store.userImages : undefined,
      store.topic,
      store.recordId,
      false,
      store.layoutMimicMode,
      store.platform,
      store.contentStyle,
      store.productImages.length > 0 ? store.productImages : undefined
    )
  }

  function cleanupGenerationRunner() {
    isUnmounted = true
    if (redirectTimer.value !== null) {
      clearTimeout(redirectTimer.value)
      redirectTimer.value = null
    }
  }

  return {
    cleanupGenerationRunner,
    startGenerationFlow
  }
}
