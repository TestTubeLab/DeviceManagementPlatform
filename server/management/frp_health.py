"""FRP 实际通道核验与受控重下发，不修改 Agent 或宿主机配置。

心跳调用 ``check_frp_health``，返回 True 时复用原有配置下发；序列化只调用
``display_health`` 读取快照，不能因查看页面而重启隧道。计时与恢复记录存入设备
config，使用条件更新领取探测权，网络操作始终在数据库事务之外执行。
"""

import json
import logging
import re
import subprocess
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

from .models import (
    DeploymentTask, Device, DeviceSshManagement, DeviceSshTask, FrpServerConfig, ProjectDeployment, UpdateTask,
)

logger = logging.getLogger(__name__)
RUNTIME_KEY = 'frp_health_runtime'
RECOVERY_KEY = 'frp_auto_recovery_enabled'
CHECK_INTERVAL = 30
MAX_AGE = 90

# 在已存在的 FRPS 容器内检查回环端口，绕过“禁止公网直连”的防火墙策略。
# 数据仅通过 argv 传入，不拼接 Shell；不下载工具、不启动辅助容器。
PROBE_SCRIPT = r'''
import concurrent.futures, json, socket, sys, time, urllib.request, urllib.error
p = json.loads(sys.argv[1])
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
def ssh():
    start = time.monotonic()
    try:
        with socket.create_connection(('127.0.0.1', p['ssh_port']), timeout=2) as stream:
            stream.settimeout(max(0.01, 2 - (time.monotonic() - start)))
            return stream.recv(255).startswith(b'SSH-')
    except OSError:
        return False
def web():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open('http://127.0.0.1:%d%s' % (p['web_port'], p['path']), timeout=2) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False
with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
    a, b = executor.submit(ssh), executor.submit(web)
    print(json.dumps({'ssh_reachable': a.result(), 'web_reachable': b.result()}))
'''


def display_health(device: Device, active: bool | None = None, now: float | None = None) -> dict[str, Any]:
    """返回不含租约、配置或令牌的只读快照；无证据或过期时不能沿用绿色状态。

    Args:
        device: 已加载的设备记录，不在此函数发起网络请求。
        active: 平台 FRP 总开关；序列化器提供实际值。
        now: 测试可注入的 Unix 时间，缺省使用当前时间。
    """
    now = time.time() if now is None else now
    if active is None:
        active = bool(FrpServerConfig.objects.order_by('id').values_list('is_active', flat=True).first())
    runtime = (device.config or {}).get(RUNTIME_KEY, {})
    if not isinstance(runtime, dict):
        runtime = {}
    result = {key: runtime.get(key) for key in ('checked_at', 'ssh_reachable', 'web_reachable')}
    result.update(state='unknown', error='尚未核验远程通道')
    if not active or not device.frp_enabled:
        result.update(state='disabled', error='FRP 已停用')
    elif not device.is_online:
        result.update(error='设备离线，通道状态未知')
    elif not isinstance(result['checked_at'], (int, float)) or not 0 <= now - result['checked_at'] <= MAX_AGE:
        result.update(error='通道状态过期' if result['checked_at'] is not None else '尚未核验远程通道')
    else:
        result.update(state=runtime.get('state', 'unknown'), error=runtime.get('error', ''))
        if runtime.get('binding') != [device.frp_ssh_port, device.frp_web_port, device.health_check_url]:
            result.update(state='unknown', error='映射或健康检查路径已变化，等待重新核验')
    if result['state'] in {'unknown', 'disabled'}:
        result.update(ssh_reachable=None, web_reachable=None)
    return result


def probe_tunnels(device: Device) -> dict[str, Any]:
    """通过现有 Docker 入口核验通道；工具故障为未知，不当成设备断线。

    只使用合法映射和健康 URL 的路径部分；不遵循重定向，不访问 URL 中的主机。
    Docker/容器/Python 不可用时返回明确原因，不安装依赖或重启服务。
    """
    from .views import get_frp_runtime_settings, run_docker_command

    path = urlsplit(device.health_check_url or '').path or '/'
    if len(path) > 256 or not re.fullmatch(r'/[A-Za-z0-9/_.~%\-]*', path):
        return {'state': 'unknown', 'error': '健康检查路径无效'}
    payload = json.dumps({'ssh_port': device.frp_ssh_port, 'web_port': device.frp_web_port, 'path': path})
    try:
        command = run_docker_command(
            ['exec', get_frp_runtime_settings()['container_name'], 'python3', '-c', PROBE_SCRIPT, payload],
            timeout=5, check=False,
        )
        if command.returncode != 0:
            return {'state': 'unknown', 'error': 'FRPS 容器探测工具不可用，请检查容器及 Python'}
        result = json.loads(command.stdout)
        if not isinstance(result, dict) or any(type(result.get(key)) is not bool for key in ('ssh_reachable', 'web_reachable')):
            raise ValueError('探测输出格式无效')
    except (OSError, subprocess.SubprocessError, ValueError):
        return {'state': 'unknown', 'error': '通道探测失败或超时，请检查平台探测工具'}
    ssh, web = result['ssh_reachable'], result['web_reachable']
    result['state'] = 'connected' if ssh and web else ('disconnected' if not ssh and not web else 'degraded')
    result['error'] = '' if ssh and web else (
        '网页服务异常，SSH 通道正常' if ssh else ('SSH 通道异常，网页正常' if web else 'SSH 和网页通道均不可达')
    )
    return result


def recovery_blocked(device: Device) -> bool:
    """设备部署、更新、Agent 升级或 SSH 切换时，不让自动恢复抢占通道。"""
    return (
        device.status in {'deploying', 'updating'}
        or bool((device.config or {}).get('pending_agent_update'))
        or DeploymentTask.objects.filter(device=device).exclude(status__in=['completed', 'failed']).exists()
        or UpdateTask.objects.filter(device=device).exclude(status__in=['success', 'failed', 'rolled_back']).exists()
        or ProjectDeployment.objects.filter(device=device).exclude(status__in=['completed', 'failed']).exists()
        or DeviceSshTask.objects.filter(device=device, status__in=['pending', 'processing']).exists()
        or any(row.reported_state.get('mode') == 'pending' or row.reported_state.get('pending')
               for row in DeviceSshManagement.objects.filter(device=device))
    )


def check_frp_health(device: Device, frp_config: Any, allow_recovery: bool = True) -> bool:
    """心跳核验并领取最多一次重下发，失败时保留正常心跳和更新流程。

    连续三次双通道失败且本机健康才恢复；60/120/300 秒退避，15 分钟最多三次。
    使用 config 精确条件更新，多个进程不能领取同一轮探测或重复发恢复指令。
    返回 True 仅表示可复用既有配置重下发，不修改端口或全局配置版本。
    """
    from .views import get_frps_service_snapshot, is_valid_frp_port_pair

    now = time.time()
    token = uuid.uuid4().hex
    for _ in range(3):
        device.refresh_from_db()
        config = dict(device.config or {})
        runtime = dict(config.get(RUNTIME_KEY) or {})
        if not frp_config.is_active or not device.frp_enabled or not device.is_online:
            return False
        if not is_valid_frp_port_pair(device, frp_config):
            return False
        if now < runtime.get('next_check_at', 0):
            return False
        claimed = {**runtime, 'next_check_at': now + CHECK_INTERVAL, 'lease': token}
        changed = {**config, RUNTIME_KEY: claimed}
        if Device.objects.filter(pk=device.pk, config=config).update(config=changed):
            break
    else:
        return False

    # 配置绑定变化时丢弃旧探测，避免重分配端口或修改 URL 后复用旧结果。
    binding = (device.frp_ssh_port, device.frp_web_port, device.health_check_url, frp_config.config_version)
    try:
        server_running = get_frps_service_snapshot(timeout=2)['running']
        result = probe_tunnels(device) if server_running else {'state': 'unknown', 'error': '平台 FRPS 未运行'}
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        result = {'state': 'unknown', 'error': '无法检查平台 FRPS 状态'}

    for _ in range(3):
        device.refresh_from_db()
        frp_config.refresh_from_db()
        config = dict(device.config or {})
        runtime = dict(config.get(RUNTIME_KEY) or {})
        if runtime.get('lease') != token:
            return False
        if not frp_config.is_active or not device.frp_enabled or binding != (
            device.frp_ssh_port, device.frp_web_port, device.health_check_url, frp_config.config_version
        ):
            # 停用/改配置优先，释放租约并清掉旧失败次数。
            changed = {**config, RUNTIME_KEY: {}}
            if Device.objects.filter(pk=device.pk, config=config).update(config=changed):
                return False
            continue
        checked_at = time.time()
        recent = 0 <= checked_at - runtime.get('checked_at', 0) <= MAX_AGE
        failures = ((runtime.get('failures', 0) if recent else 0) + 1) if result['state'] == 'disconnected' else 0
        attempts = [stamp for stamp in runtime.get('attempts', []) if 0 <= checked_at - stamp < 900]
        due = (
            allow_recovery and config.get(RECOVERY_KEY) is True and failures >= 3
            and device.is_online and device.service_status == 'healthy' and device.container_status == 'running'
            and checked_at >= runtime.get('next_recovery_at', 0) and len(attempts) < 3
            and not recovery_blocked(device)
        )
        if result['state'] == 'connected':
            attempts = []
        next_recovery = 0 if result['state'] == 'connected' else runtime.get('next_recovery_at', 0)
        if due:
            attempts.append(checked_at)
            next_recovery = checked_at + (60, 120, 300)[len(attempts) - 1]
        changed = {**config, RUNTIME_KEY: {
            **result, 'checked_at': checked_at, 'next_check_at': now + CHECK_INTERVAL,
            'failures': failures, 'attempts': attempts, 'next_recovery_at': next_recovery,
            'binding': [device.frp_ssh_port, device.frp_web_port, device.health_check_url],
        }}
        if Device.objects.filter(pk=device.pk, config=config, frp_enabled=True).update(config=changed):
            device.config = changed
            if due:
                logger.warning('设备 %s 双通道连续失效，复用现有 FRP 配置请求恢复；窗口内第 %s 次', device.device_id, len(attempts))
            return due
    return False
