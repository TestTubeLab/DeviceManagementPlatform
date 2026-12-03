const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')
const vm = require('node:vm')
const test = require('node:test')

const source = fs.readFileSync(path.join(__dirname, '../src/utils/deviceStatus.ts'), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText
const moduleFixture = { exports: {} }
vm.runInNewContext(compiled, { exports: moduleFixture.exports, Date })
const { getDeviceDisplayFrpStatus } = moduleFixture.exports

test('心跳在线与旧 Agent connected 不能冒充已核验通道', () => {
  assert.equal(getDeviceDisplayFrpStatus({ status: 'online', frp_status: 'connected' }), 'unknown')
})

test('核验结果、过期、停用和离线使用一致的展示规则', () => {
  const device = { status: 'online', is_online: true, frp_enabled: true,
    frp_health: { state: 'connected', checked_at: Date.now() / 1000 } }
  assert.equal(getDeviceDisplayFrpStatus(device), 'connected')
  device.frp_health.state = 'degraded'
  assert.equal(getDeviceDisplayFrpStatus(device), 'degraded')
  device.frp_health.checked_at -= 91
  assert.equal(getDeviceDisplayFrpStatus(device), 'unknown')
  device.is_online = false
  assert.equal(getDeviceDisplayFrpStatus(device), 'offline')
  device.frp_enabled = false
  assert.equal(getDeviceDisplayFrpStatus(device), 'disabled')
})

test('三处界面共用通道组件，组件没有额外轮询或恢复请求', () => {
  for (const file of ['components/DeviceCard.vue', 'views/DeviceDetail.vue', 'views/FrpManage.vue']) {
    const text = fs.readFileSync(path.join(__dirname, '../src', file), 'utf8')
    assert.match(text, /<FrpHealthBadge/)
  }
  const badge = fs.readFileSync(path.join(__dirname, '../src/components/FrpHealthBadge.vue'), 'utf8')
  assert.doesNotMatch(badge, /setInterval|fetch\(|axios|request\./)
  assert.match(badge, /checked \+ 90/)
  assert.match(badge, /onUnmounted\(\(\) => clearTimeout/)
})
