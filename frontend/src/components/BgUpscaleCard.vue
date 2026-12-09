<template>
  <div v-if="skin && skin.type === 'spine' && skin.asset" class="bg-upscale-card">
    <div v-if="title" class="panel-title">{{ title }}</div>
    <div v-if="status.supported" class="bg-upscale-box">
      <n-select
        v-model:value="algorithm"
        size="small"
        :options="algoOptions"
        :disabled="busy"
      />
      <div class="bg-upscale-row">
        <n-select
          v-model:value="scale"
          size="small"
          style="width: 116px"
          :options="[
            { label: '2x（4x→2x）', value: 2 },
            { label: '4x（极清）', value: 4 },
          ]"
          :disabled="busy"
        />
        <n-button
          size="small"
          type="primary"
          secondary
          style="flex: 1"
          :loading="busy"
          @click="doUpscale"
        >
          {{ busy ? '处理中…' : '超分背景' }}
        </n-button>
      </div>
      <div v-if="status.applied || status.has_backup" class="bg-upscale-meta">
        <span v-if="status.applied" class="bg-upscale-tag">
          已应用：{{ status.applied.algorithm }} {{ status.applied.scale }}x（{{ status.applied.bg_regions }}块）
        </span>
        <n-button
          v-if="status.has_backup"
          size="tiny"
          quaternary
          :disabled="busy"
          @click="doRestore"
        >
          还原原图
        </n-button>
      </div>
      <div v-if="msg" class="bg-upscale-msg" :class="{ err: isErr }">
        {{ msg }}
      </div>
    </div>
    <div v-else class="bg-upscale-empty">
      {{ status.reason || '当前装束无独立背景层' }}
    </div>
  </div>
</template>

<script setup>
import { ref, watch } from 'vue'
import { NButton, NSelect } from 'naive-ui'
import { bridge } from '../bridge'

const props = defineProps({
  skin: { type: Object, default: null },
  title: { type: String, default: '背景单独超分' },
})
const emit = defineEmits(['reloaded'])

const algorithm = ref('ultrasharp')
const scale = ref(2)
const busy = ref(false)
const msg = ref('')
const isErr = ref(false)
const status = ref({ supported: false, bg_regions: 0, applied: null, has_backup: false, reason: '' })
const algoOptions = ref([
  { label: '4x-UltraSharp（写实/厚涂首选）', value: 'ultrasharp' },
  { label: 'Real-ESRGAN x4plus-anime（动漫锐化）', value: 'realesr' },
])

let reqSeq = 0
async function refreshStatus() {
  const sk = props.skin
  msg.value = ''
  isErr.value = false
  if (!sk || sk.type !== 'spine' || !sk.asset) {
    status.value = { supported: false, bg_regions: 0, applied: null, has_backup: false, reason: '' }
    return
  }
  const seq = ++reqSeq
  const res = await bridge.bgUpscaleStatus(sk.character, sk.bundle, sk.name)
  if (seq !== reqSeq) return
  if (res && res.ok) {
    status.value = res
    if (Array.isArray(res.algorithms) && res.algorithms.length) algoOptions.value = res.algorithms
    if (res.applied && res.applied.algorithm) algorithm.value = res.applied.algorithm
    if (res.applied && res.applied.scale) scale.value = res.applied.scale
  } else {
    status.value = { supported: false, reason: (res && res.error) || '状态检测失败' }
  }
}

watch(() => props.skin, () => refreshStatus(), { immediate: true })

async function doUpscale() {
  const sk = props.skin
  if (!sk || busy.value) return
  busy.value = true
  msg.value = ''
  isErr.value = false
  try {
    const res = await bridge.upscaleSkinBg(sk.character, sk.bundle, sk.name, algorithm.value, scale.value)
    if (res && res.ok) {
      emit('reloaded')
      await refreshStatus()
      msg.value = `已完成 ${res.algorithm} ${res.scale}x（${res.bg_regions} 个背景块）`
    } else {
      isErr.value = true
      msg.value = (res && res.error) || '超分失败'
    }
  } catch (e) {
    isErr.value = true
    msg.value = e.message || '超分失败'
  } finally {
    busy.value = false
  }
}

async function doRestore() {
  const sk = props.skin
  if (!sk || busy.value) return
  busy.value = true
  msg.value = ''
  isErr.value = false
  try {
    const res = await bridge.restoreSkinBg(sk.character, sk.bundle, sk.name)
    if (res && res.ok) {
      emit('reloaded')
      await refreshStatus()
      msg.value = '已还原原始背景'
    } else {
      isErr.value = true
      msg.value = (res && res.error) || '还原失败'
    }
  } catch (e) {
    isErr.value = true
    msg.value = e.message || '还原失败'
  } finally {
    busy.value = false
  }
}
</script>

<style scoped>
.bg-upscale-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.panel-title {
  color: var(--muted);
  font-size: 12px;
}

.bg-upscale-box {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.bg-upscale-row {
  display: flex;
  gap: 8px;
  align-items: center;
}

.bg-upscale-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.bg-upscale-tag {
  font-size: 11px;
  color: #3f7c58;
}

.bg-upscale-msg {
  font-size: 11px;
  color: #3f7c58;
}

.bg-upscale-msg.err {
  color: #c24136;
}

.bg-upscale-empty {
  font-size: 12px;
  color: var(--muted);
}
</style>
