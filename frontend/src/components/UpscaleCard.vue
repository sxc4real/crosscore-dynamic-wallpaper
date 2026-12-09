<template>
  <div class="panel-card">
    <div class="panel-title">AI 超分</div>
    <template v-if="skin && skin.asset">
      <div class="panel-field">
        <label>预览版本 <span class="bar-dim">{{ info?.base_resolution || '' }}</span></label>
        <n-select
          :value="modelValue"
          :options="versionOptions"
          size="small"
          style="width: 100%"
          @update:value="emit('update:modelValue', $event)"
        />
      </div>
      <div class="panel-field">
        <label>引擎</label>
        <n-select v-model:value="algo" :options="algoOptions" size="small" style="width: 100%" />
      </div>
      <div class="panel-field">
        <label>放大倍率</label>
        <n-select v-model:value="scale" :options="scaleOptions" size="small" style="width: 100%" />
      </div>
      <div class="panel-field">
        <button
          class="wc-btn preset-import-btn"
          :class="{ active: showAdv }"
          @click="showAdv = !showAdv"
        >
          ⚙️ 高级参数
        </button>
      </div>
      <div v-if="showAdv">
        <div v-if="algo === 'waifu2x' || algo === 'realcugan'" class="panel-field">
          <label>降噪等级</label>
          <n-select v-model:value="denoise" :options="denoiseOptions" size="small" style="width: 100%" />
        </div>
        <div class="panel-field upscale-switch-row">
          <span>TTA 增强（更干净，更慢）</span>
          <n-switch v-model:value="tta" size="small" />
        </div>
        <div v-if="scale === 2 && algo !== 'ultrasharp'" class="panel-field upscale-switch-row">
          <span>4x→2x 超采样（更锐利）</span>
          <n-switch v-model:value="downsample" size="small" />
        </div>
        <p v-if="algo === 'ultrasharp' && scale === 2" class="panel-tip">
          4x-UltraSharp 模型固定 4x 推理后下采样至 2x。
        </p>
      </div>
      <div class="export-actions">
        <button class="wc-btn gradient block" :disabled="upscaling" @click="doUpscale">
          {{ upscaling ? '正在深度计算…' : '⚡ 生成超分版本' }}
        </button>
        <button
          v-if="modelValue !== 'none'"
          class="wc-btn danger-soft block"
          :disabled="upscaling"
          @click="onDeleteVersion"
        >
          🗑 删除当前超分版本
        </button>
      </div>
      <p class="panel-tip">超分只生成独立副本，不改动官方原图；导出壁纸 / 图片会自动带上当前选中的版本。</p>
    </template>
    <p v-else class="panel-tip">请先下载该装束，再使用 AI 超分</p>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { NSelect, NSwitch } from 'naive-ui'
import { bridge } from '../bridge'

const props = defineProps({
  skin: { type: Object, default: null },
  modelValue: { type: String, default: 'none' },
})
const emit = defineEmits(['update:modelValue', 'update:info', 'message'])

const info = ref(null)
const algo = ref('waifu2x')
const scale = ref(2)
const denoise = ref(0)
const tta = ref(false)
const downsample = ref(false)
const showAdv = ref(false)
const upscaling = ref(false)

const algoOptions = [
  { label: 'Waifu2x（推荐，极佳兼容）', value: 'waifu2x' },
  { label: 'Real-CUGAN（二次元专属）', value: 'realcugan' },
  { label: 'Real-ESRGAN（精细动漫渲染）', value: 'realesr' },
  { label: '4x-UltraSharp（写实/厚涂纹理）', value: 'ultrasharp' },
]
const scaleOptions = [
  { label: '2x 放大', value: 2 },
  { label: '4x 超清', value: 4 },
]
const denoiseOptions = [
  { label: '无降噪（最锐利）', value: 0 },
  { label: '轻度降噪', value: 1 },
  { label: '中度降噪', value: 2 },
  { label: '强力去噪', value: 3 },
]

const versionOptions = computed(() => {
  const base = info.value?.base_resolution || ''
  return [
    { label: base ? `原画质（官方 ${base}）` : '原画质（官方）', value: 'none' },
    ...(info.value?.versions || []).map((v) => ({ label: v.label, value: v.id })),
  ]
})

function setInfo(next) {
  info.value = next
  emit('update:info', next)
}

let reqSeq = 0
async function refreshVersions() {
  const sk = props.skin
  const seq = ++reqSeq
  if (!sk || !sk.asset) {
    setInfo(null)
    if (props.modelValue !== 'none') emit('update:modelValue', 'none')
    return
  }
  try {
    const res = await bridge.getUpscaleVersions(sk.character, sk.bundle, sk.name)
    if (seq !== reqSeq) return
    if (res && res.ok) {
      setInfo(res)
      if (props.modelValue !== 'none' && !((res.versions || []).some((v) => v.id === props.modelValue))) {
        emit('update:modelValue', 'none')
      }
    } else if (!info.value) {
      setInfo(null)
    }
  } catch (e) {
    if (seq === reqSeq) setInfo(null)
  }
}

watch(() => props.skin?.key, (nextKey, prevKey) => {
  if (nextKey !== prevKey) emit('update:modelValue', 'none')
  refreshVersions()
}, { immediate: true })

watch(() => props.skin?.asset?.dir, () => {
  refreshVersions()
})

async function doUpscale() {
  const sk = props.skin
  if (!sk || !sk.asset || upscaling.value) return
  upscaling.value = true
  try {
    const supportsDenoise = algo.value === 'waifu2x' || algo.value === 'realcugan'
    const res = await bridge.upscaleSkin(sk.character, sk.bundle, sk.name, {
      algorithm: algo.value,
      scale: scale.value,
      denoise: supportsDenoise ? denoise.value : 0,
      tta: tta.value,
      downsample: (algo.value === 'ultrasharp' || downsample.value) && scale.value === 2,
    })
    if (res && res.ok) {
      emit('message', `✓ ${res.message || '超分完成'}`)
      const verId = res.version || 'none'
      // 必须先把新版本并入版本表，再切换 modelValue，避免父级计算文件名落空回退原图
      if (verId !== 'none') {
        const versions = (info.value?.versions || []).filter((v) => v.id !== verId)
        versions.push({
          id: verId,
          label: res.label || verId,
          atlas: res.atlas || '',
          image: res.image || '',
          resolution: res.resolution || '',
        })
        setInfo({ ...(info.value || { ok: true }), versions })
      }
      emit('update:modelValue', verId)
      await refreshVersions()
    } else {
      emit('message', `✗ 超分失败：${(res && res.error) || '未知错误'}`)
    }
  } catch (e) {
    emit('message', `✗ 超分异常：${e.message}`)
  } finally {
    upscaling.value = false
  }
}

async function onDeleteVersion() {
  const sk = props.skin
  if (!sk || props.modelValue === 'none') return
  const ver = props.modelValue
  const res = await bridge.deleteUpscaleVersion(sk.character, sk.bundle, sk.name, ver)
  if (res && res.ok) {
    emit('update:modelValue', 'none')
    await refreshVersions()
    emit('message', '已删除该超分版本')
  } else {
    emit('message', `✗ 删除失败：${(res && res.error) || '未知错误'}`)
  }
}
</script>

<style scoped>
.preset-import-btn {
  width: 100%;
  justify-content: center;
  font-size: 13px;
  padding: 7px 12px;
  border-style: dashed;
}
.preset-import-btn.active {
  border-style: solid;
  color: var(--accent, #7aa2f7);
}
.upscale-switch-row {
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  color: var(--muted);
}
.export-actions .wc-btn + .wc-btn {
  margin-top: 10px;
}
</style>
