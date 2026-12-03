import type { Device, DeviceStatus, ServiceStatus } from '@/types'

type DeviceStatusSource = Pick<Device, 'status' | 'computed_status' | 'is_online'>
type DeviceServiceStatusSource = DeviceStatusSource & Pick<Device, 'service_status' | 'computed_service_status'>
type DeviceContainerStatusSource = DeviceStatusSource & Pick<Device, 'container_status'>
type DeviceFrpStatusSource = DeviceStatusSource & Pick<Device, 'frp_status' | 'frp_health' | 'frp_enabled'>

export type DisplayContainerStatus = Device['container_status'] | 'unknown'
export type DisplayFrpStatus = NonNullable<Device['frp_health']>['state'] | 'offline'

export const getDeviceDisplayStatus = (device: DeviceStatusSource): DeviceStatus => {
  return device.computed_status ?? device.status
}

export const isDeviceCurrentlyOnline = (device: DeviceStatusSource): boolean => {
  if (typeof device.is_online === 'boolean') {
    return device.is_online
  }
  return getDeviceDisplayStatus(device) !== 'offline'
}

export const getDeviceDisplayServiceStatus = (device: DeviceServiceStatusSource): ServiceStatus => {
  if (!isDeviceCurrentlyOnline(device)) {
    return 'unknown'
  }
  return device.computed_service_status ?? device.service_status ?? 'unknown'
}

export const getDeviceDisplayContainerStatus = (device: DeviceContainerStatusSource): DisplayContainerStatus => {
  if (!isDeviceCurrentlyOnline(device)) {
    return 'unknown'
  }
  return device.container_status
}

export const getDeviceDisplayFrpStatus = (device: DeviceFrpStatusSource, now = Date.now() / 1000): DisplayFrpStatus => {
  if (device.frp_enabled === false || device.frp_health?.state === 'disabled') return 'disabled'
  if (!isDeviceCurrentlyOnline(device)) {
    return 'offline'
  }
  const checked = device.frp_health?.checked_at
  // 旧接口和过期快照不能沿用 Agent 曾经上报的绿色 connected。
  if (typeof checked !== 'number' || now - checked > 90 || checked > now + 1) return 'unknown'
  return device.frp_health?.state ?? 'unknown'
}
