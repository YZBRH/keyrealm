<script setup>
/**
 * 「TLS 版本」+「证书校验」—— 凭据 / 作用域预设 / 系统设置三处共用。
 *
 * 版本值写进保留键 `_tls_version`：空串 = 跟随上层；`auto` = 先标准协商、握手失败回退 1.2；
 * `1.0`~`1.3` = 锁死版本。选项列表由后端下发（`tls_versions`）。
 *
 * 证书校验值写进保留键 `_tls_verify`（可选，父组件不传 `v-model:verify` 就不渲染这一项）：
 * 空串 = 跟随上层（默认不校验）；`on` = 开启标准证书校验。默认**不校验**——验证目标常是
 * 自签证书的自建站，默认校验会一律 CERTIFICATE_VERIFY_FAILED。
 */
const props = defineProps({
  modelValue: { type: String, default: '' },
  disabled: { type: Boolean, default: false },
  // 「跟随」那一项怎么写。凭据里写「跟随上层设置」，作用域预设里写「不在此层指定」。
  followLabel: { type: String, default: '跟随上层设置' },
  // 括注：跟随之后实际会用哪个版本（由后端按「插件预设 > 类别预设 > 全局」解析好）
  inheritHint: { type: String, default: '' },
  versions: { type: Array, default: () => ['auto', '1.0', '1.1', '1.2', '1.3'] },
  // 证书校验（可选）：传入 `v-model:verify` 才渲染；空 = 跟随上层（默认不校验）/ on = 校验
  verify: { type: String, default: undefined },
  verifyInheritHint: { type: String, default: '' },
})

const emit = defineEmits(['update:modelValue', 'update:verify'])

const LABELS = {
  auto: 'auto（自动：先 TLS 1.3，握手失败回退 1.2）',
  '1.0': '固定 TLS 1.0',
  '1.1': '固定 TLS 1.1',
  '1.2': '固定 TLS 1.2',
  '1.3': '固定 TLS 1.3',
}

const VERIFY_LABELS = {
  on: '开启校验（标准证书校验）',
  off: '不校验证书',
}

const labelOf = (value) => LABELS[value] || String(value)
const verifyLabelOf = (value) => VERIFY_LABELS[value] || String(value)
</script>

<template>
  <div class="tls-select-group">
    <el-select
      :model-value="modelValue"
      :disabled="disabled"
      class="full-width"
      :placeholder="followLabel"
      @update:model-value="emit('update:modelValue', $event)"
    >
      <el-option value="" :label="`${followLabel}（${inheritHint || '全局默认'}）`" />
      <el-option v-for="v in versions" :key="v" :value="v" :label="labelOf(v)" />
    </el-select>
    <el-select
      v-if="verify !== undefined"
      :model-value="verify"
      :disabled="disabled"
      class="full-width tls-verify-select"
      :placeholder="`${followLabel}（默认不校验）`"
      @update:model-value="emit('update:verify', $event)"
    >
      <el-option value="" :label="`${followLabel}（${verifyInheritHint || '默认不校验'}）`" />
      <el-option value="on" :label="verifyLabelOf('on')" />
      <el-option value="off" :label="verifyLabelOf('off')" />
    </el-select>
  </div>
</template>

<style scoped>
.tls-select-group {
  width: 100%;
}

.tls-verify-select {
  margin-top: 8px;
}
</style>
