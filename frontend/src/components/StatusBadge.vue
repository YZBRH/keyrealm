<script setup>
import { computed } from 'vue'
import { statusTagType, statusText } from '@/utils/format'

const props = defineProps({
  status: { type: String, default: 'unknown' },
  detail: { type: Object, default: () => ({}) },
  size: { type: String, default: 'default' },
})

const tagType = computed(() => statusTagType(props.status))
const text = computed(() => statusText(props.status))
const hint = computed(() => (props.detail && props.detail.message ? String(props.detail.message) : ''))

// 所有状态标签统一成同一种「浅色底 + 彩色文字 + 同色描边」的胶囊样式：
// 颜色只表达状态语义，形状/透明度一致。受限使用独立主题色（--v-restricted），
// 不再借用品牌色（默认黑曜主题下品牌色是青柠绿，会和「有效」撞色）。
const STATUS_COLORS = {
  valid: 'var(--v-success)',
  restricted: 'var(--v-restricted)',
  invalid: 'var(--v-danger)',
  error: 'var(--v-warning)',
  plugin_disabled: 'var(--v-info)',
  unknown: 'var(--v-info)',
}
const statusColor = computed(() => STATUS_COLORS[props.status] || 'var(--v-info)')
const tagStyle = computed(() => ({
  // 直接覆写 el-tag 的内部变量：内联样式优先级高于类型 class，不受 effect 影响
  '--el-tag-bg-color': `color-mix(in srgb, ${statusColor.value} 12%, transparent)`,
  '--el-tag-border-color': `color-mix(in srgb, ${statusColor.value} 26%, transparent)`,
  '--el-tag-text-color': statusColor.value,
  '--el-tag-hover-color': `color-mix(in srgb, ${statusColor.value} 30%, transparent)`,
}))
</script>

<template>
  <el-tooltip :content="hint" :disabled="!hint" placement="top">
    <el-tag :type="tagType" :size="size" effect="dark" round class="status-badge" :style="tagStyle">{{ text }}</el-tag>
  </el-tooltip>
</template>

<style scoped>
.status-badge {
  font-weight: 600;
  letter-spacing: 0.02em;
}
</style>