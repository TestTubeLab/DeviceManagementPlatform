<template>
  <el-tooltip :content="device.frp_health?.error || text" placement="top">
    <el-tag :type="status === 'connected' ? 'success' : status === 'degraded' ? 'warning' : status === 'disconnected' ? 'danger' : 'info'" size="small">
      {{ text }}
    </el-tag>
  </el-tooltip>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import type { Device } from '@/types'
import { getDeviceDisplayFrpStatus } from '@/utils/deviceStatus'

/** 只展示核验快照，不从组件发起探测、轮询或恢复请求。 */
const props = defineProps<{ device: Device }>()
const now = ref(Date.now() / 1000)
let expiry: ReturnType<typeof setTimeout> | undefined
// 只在快照到期时刷新本地文字，不请求 API，也不增加网络轮询。
watch(() => props.device.frp_health?.checked_at, checked => {
  clearTimeout(expiry)
  now.value = Date.now() / 1000
  if (typeof checked === 'number' && checked + 90 >= now.value) {
    expiry = setTimeout(() => { now.value = Date.now() / 1000 }, (checked + 90 - now.value) * 1000 + 20)
  }
}, { immediate: true })
onUnmounted(() => clearTimeout(expiry))
const status = computed(() => getDeviceDisplayFrpStatus(props.device, now.value))
const text = computed(() => ({
  connected: '通道正常', disconnected: '通道不可达', degraded: '部分异常',
  unknown: '未知／状态过期', disabled: '已停用', offline: '设备离线',
}[status.value]))
</script>
