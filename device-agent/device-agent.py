#!/usr/bin/env python3
"""
Device Agent - 设备监控和部署代理
运行在边缘设备上，负责：
1. 定时心跳上报（状态、性能指标）
2. 轮询并执行部署任务（拉取镜像、启动容器）
3. 执行更新任务
4. 收集并上传日志
"""

import os
import sys
import time
import json
import socket
import hashlib
import subprocess
import requests
import psutil
from pathlib import Path
from typing import List, Tuple
import logging
import re
import selectors
import stat
from zipimport import zipimporter
from collections import deque
from datetime import datetime, timezone

# ==================== 日志配置 ====================
logger = logging.getLogger(__name__)

# ==================== 配置 ====================
BUNDLED_AGENT = isinstance(__loader__, zipimporter)
AGENT_VERSION = "1.7.5"
CLOUD_SERVER = os.getenv("CLOUD_SERVER", "http://your-server.com/api")
DEVICE_ID_FILE = os.getenv("DEVICE_ID_FILE", "/etc/device-id")
VERSION_FILE = os.getenv("VERSION_FILE", "/work/.version")
AGENT_SCRIPT_PATH = "/opt/device-agent/agent.py"  # Agent 脚本路径
HEARTBEAT_INTERVAL = int(os.getenv("HEARTBEAT_INTERVAL", "5"))  # 心跳间隔（秒）- 影响状态实时性
TASK_POLL_INTERVAL = int(os.getenv("TASK_POLL_INTERVAL", "5"))   # 任务轮询间隔（秒）
LOG_UPLOAD_INTERVAL = int(os.getenv("LOG_UPLOAD_INTERVAL", "30")) # 日志上传间隔（秒）- 减少无用请求
UPDATE_CHECK_INTERVAL = int(os.getenv("UPDATE_CHECK_INTERVAL", "3600")) # 更新检查间隔（1小时）
CONFIG_CHECK_INTERVAL = int(os.getenv("CONFIG_CHECK_INTERVAL", "3")) # 配置检查间隔（秒）- 提升配置应用速度
LOG_TASK_POLL_INTERVAL = int(os.getenv("LOG_TASK_POLL_INTERVAL", "5"))  # 日志任务轮询间隔（秒）
MIDDLEWARE_LOG_DIR = os.getenv("MIDDLEWARE_LOG_DIR", "/opt/project-code/MiddlewareServer/localstore/logs")  # MiddlewareServer日志目录

# FRP 配置
FRP_CONFIG_FILE = "/etc/frp/frpc.ini"  # frpc 配置文件路径
FRP_BINARY_PATH = "/usr/local/bin/frpc"  # frpc 二进制文件路径
FRP_SERVICE_NAME = "frpc"  # systemd 服务名称
SSH_MANAGEMENT_ROOT = "/etc/device-agent/ssh-management"
FRP_LOCAL_CONFIG_VERSION = 0  # 本地配置版本（运行时更新）
VIRTUAL_INTERFACE_PREFIXES = ('lo', 'docker', 'br-', 'veth', 'virbr', 'flannel', 'cni', 'tunl', 'dummy')


def read_text_file(path):
    """读取文本文件并去除空字符。"""
    try:
        with open(path, 'rb') as file_obj:
            return file_obj.read().decode('utf-8', errors='ignore').replace('\x00', '').strip()
    except OSError:
        return ""


def run_command(args, timeout=5):
    """执行命令并返回标准输出。"""
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""

    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def normalize_mac_address(value):
    """标准化 MAC 地址。"""
    mac = str(value or "").strip().lower()
    parts = mac.split(':')
    if len(parts) != 6 or any(len(part) != 2 for part in parts):
        return ""

    try:
        if all(int(part, 16) == 0 for part in parts):
            return ""
    except ValueError:
        return ""

    return ':'.join(parts)


def is_virtual_interface(interface_name):
    """判断是否为虚拟网卡。"""
    if not interface_name or interface_name.startswith(VIRTUAL_INTERFACE_PREFIXES):
        return True

    interface_path = f"/sys/class/net/{interface_name}"
    real_path = os.path.realpath(interface_path)
    return '/virtual/' in real_path.replace('\\', '/')


def list_physical_interfaces():
    """列出物理网卡。"""
    try:
        interface_names = os.listdir('/sys/class/net')
    except OSError:
        return []

    physical_interfaces = []
    for interface_name in sorted(interface_names):
        if is_virtual_interface(interface_name):
            continue

        mac = normalize_mac_address(read_text_file(f"/sys/class/net/{interface_name}/address"))
        if mac:
            physical_interfaces.append(interface_name)

    return physical_interfaces


def get_default_route_interface():
    """获取默认路由对应的网卡。"""
    outputs = [
        run_command(["ip", "route", "show", "default"]),
        run_command(["ip", "-4", "route", "get", "8.8.8.8"]),
    ]

    for output in outputs:
        if not output:
            continue

        for line in output.splitlines():
            parts = line.split()
            if 'dev' in parts:
                index = parts.index('dev')
                if index + 1 < len(parts):
                    return parts[index + 1]
    return ""


def get_interface_ipv4(interface_name):
    """获取指定网卡的 IPv4 地址。"""
    output = run_command(["ip", "-4", "-o", "addr", "show", "dev", interface_name, "scope", "global"])
    if not output:
        return ""

    for line in output.splitlines():
        parts = line.split()
        if 'inet' in parts:
            index = parts.index('inet')
            if index + 1 < len(parts):
                return parts[index + 1].split('/')[0]
    return ""


def get_network_identity():
    """获取当前网络身份信息。"""
    interfaces = list_physical_interfaces()
    default_interface = get_default_route_interface()
    if default_interface and default_interface in interfaces:
        interfaces.remove(default_interface)
        interfaces.insert(0, default_interface)

    mac_addresses = []
    primary_mac = ""
    ip_address = ""

    for interface_name in interfaces:
        mac = normalize_mac_address(read_text_file(f"/sys/class/net/{interface_name}/address"))
        if mac and mac not in mac_addresses:
            mac_addresses.append(mac)

        interface_ip = get_interface_ipv4(interface_name)
        if interface_ip and not ip_address:
            ip_address = interface_ip
            if mac:
                primary_mac = mac

        if mac and not primary_mac:
            primary_mac = mac

    if not ip_address:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect(("8.8.8.8", 80))
            ip_address = sock.getsockname()[0]
            sock.close()
        except OSError:
            ip_address = ""

    if not primary_mac and mac_addresses:
        primary_mac = mac_addresses[0]

    return {
        "ip_address": ip_address,
        "mac_address": primary_mac,
        "mac_addresses": mac_addresses,
    }


def get_hardware_fingerprint(network_identity=None):
    """获取稳定的硬件指纹。"""
    serial_candidates = [
        ("jetson_serial", "/proc/device-tree/serial-number"),
        ("tegra_chip_uid", "/sys/module/tegra_fuse/parameters/tegra_chip_uid"),
        ("soc_serial", "/sys/devices/soc0/serial_number"),
        ("product_uuid", "/sys/class/dmi/id/product_uuid"),
        ("product_serial", "/sys/class/dmi/id/product_serial"),
        ("board_serial", "/sys/class/dmi/id/board_serial"),
    ]

    for source, path in serial_candidates:
        value = read_text_file(path).lower()
        if value:
            return source, f"{source}:{value}"

    network_identity = network_identity or get_network_identity()
    mac_addresses = sorted(network_identity.get("mac_addresses") or [])
    if mac_addresses:
        return "mac_addresses", f"mac_addresses:{','.join(mac_addresses)}"

    primary_mac = network_identity.get("mac_address", "")
    if primary_mac:
        return "mac_address", f"mac_address:{primary_mac}"

    machine_id = read_text_file("/etc/machine-id").lower()
    if machine_id:
        return "machine_id", f"machine_id:{machine_id}"

    hostname = socket.gethostname().strip().lower()
    return "hostname", f"hostname:{hostname}"


def build_device_id(hardware_fingerprint):
    """根据硬件指纹生成稳定的设备 ID。"""
    digest = hashlib.md5(hardware_fingerprint.encode('utf-8')).hexdigest()[:8]
    return f"DEV-{digest}"

# ==================== 设备注册 ====================
def register_device():
    """注册设备到云端服务器"""
    try:
        logger.info("正在注册设备...")

        network_identity = get_network_identity()
        identity_source, hardware_fingerprint = get_hardware_fingerprint(network_identity)
        device_id = build_device_id(hardware_fingerprint)

        # 获取主机名
        hostname = socket.gethostname()
        
        # 注册到服务器
        data = {
            "device_id": device_id,
            "hardware_fingerprint": hardware_fingerprint,
            "hardware_fingerprint_source": identity_source,
            "mac_address": network_identity["mac_address"],
            "mac_addresses": network_identity["mac_addresses"],
            "ip_address": network_identity["ip_address"],
            "hostname": hostname,
        }
        
        resp = requests.post(
            f"{CLOUD_SERVER}/devices/register/",
            json=data,
            timeout=10
        )
        
        if resp.status_code == 200:
            result = resp.json()
            registered_device_id = result.get('device_id', device_id)
            
            # 保存设备ID到文件
            Path(DEVICE_ID_FILE).parent.mkdir(parents=True, exist_ok=True)
            Path(DEVICE_ID_FILE).write_text(registered_device_id)
            
            logger.info(f"设备注册成功: {registered_device_id}")
            
            # 🔥 处理 FRP 配置（如果服务端返回了）
            frp_config = result.get('frp_config')
            if frp_config:
                logger.info("收到 FRP 配置，开始应用...")
                success, error = apply_frp_config(frp_config)
                if success:
                    logger.info("FRP 配置应用成功")
                    report_frp_status("connected")
                else:
                    logger.error(f"FRP 配置应用失败: {error}")
                    report_frp_status("error", error)
            elif result.get('frp_disable_required'):
                logger.info("服务端要求停用 FRP，开始关闭本地 frpc...")
                success, error = disable_frp()
                if success:
                    report_frp_status("disconnected")
                else:
                    report_frp_status("error", error)
            
            return registered_device_id
        else:
            logger.error(f"设备注册失败: HTTP {resp.status_code}")
            logger.error(f"响应内容: {resp.text}")
            sys.exit(1)
            
    except Exception as e:
        logger.error(f"设备注册异常: {e}")
        sys.exit(1)

# ==================== 读取设备ID ====================
def get_device_id():
    """读取设备ID，如果不存在则自动注册"""
    if Path(DEVICE_ID_FILE).exists():
        return Path(DEVICE_ID_FILE).read_text().strip()
    else:
        logger.warning("设备ID文件不存在，正在自动注册...")
        return register_device()

def get_current_version():
    """读取当前版本号"""
    if Path(VERSION_FILE).exists():
        return Path(VERSION_FILE).read_text().strip()
    return "unknown"

def save_version(version):
    """保存版本号"""
    try:
        Path(VERSION_FILE).parent.mkdir(parents=True, exist_ok=True)
        Path(VERSION_FILE).write_text(version)
        logger.info(f"版本号已更新: {version}")
    except Exception as e:
        logger.error(f"保存版本号失败: {e}")

# ==================== 系统监控 ====================
def collect_metrics():
    """收集系统指标"""
    cpu_usage = psutil.cpu_percent(interval=1)
    memory = psutil.virtual_memory()
    disk = psutil.disk_usage('/')
    
    return {
        "cpu_usage": round(cpu_usage, 2),
        "memory_usage": round(memory.percent, 2),
        "disk_usage": round(disk.percent, 2),
    }

# ==================== 容器和服务状态监控 ====================
def collect_container_status(container_name="middleware"):
    """收集容器状态"""
    try:
        # 检查容器是否存在和运行
        result = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.Status}}|{{.State.StartedAt}}", container_name],
            capture_output=True,
            text=True,
            timeout=10
        )
        
        if result.returncode != 0:
            return {
                "container_status": "not_found",
                "container_name": container_name,
                "container_uptime": ""
            }
        
        output = result.stdout.strip()
        parts = output.split("|")
        status = parts[0] if parts else "unknown"
        started_at = parts[1] if len(parts) > 1 else ""
        
        # 计算运行时长
        uptime = ""
        if status == "running" and started_at:
            try:
                from datetime import datetime
                # 解析 Docker 时间格式
                started = datetime.fromisoformat(started_at.replace("Z", "+00:00").split(".")[0])
                now = datetime.now(started.tzinfo) if started.tzinfo else datetime.now()
                delta = now - started.replace(tzinfo=None)
                
                days = delta.days
                hours, remainder = divmod(delta.seconds, 3600)
                minutes, _ = divmod(remainder, 60)
                
                if days > 0:
                    uptime = f"{days}d {hours}h"
                elif hours > 0:
                    uptime = f"{hours}h {minutes}m"
                else:
                    uptime = f"{minutes}m"
            except Exception as e:
                logger.debug(f"计算运行时长失败: {e}")
                uptime = "运行中"
        
        return {
            "container_status": "running" if status == "running" else "stopped",
            "container_name": container_name,
            "container_uptime": uptime
        }
    except subprocess.TimeoutExpired:
        return {
            "container_status": "error",
            "container_name": container_name,
            "container_uptime": ""
        }
    except Exception as e:
        logger.error(f"获取容器状态失败: {e}")
        return {
            "container_status": "error",
            "container_name": container_name,
            "container_uptime": ""
        }

def check_service_health(health_url="http://localhost:8088/api/"):
    """检查服务健康状态"""
    import time
    
    try:
        start_time = time.time()
        resp = requests.get(health_url, timeout=5)
        response_time = int((time.time() - start_time) * 1000)  # 转为毫秒
        
        if resp.status_code < 500:  # 2xx, 3xx, 4xx 都认为服务是活着的
            return {
                "service_status": "healthy",
                "service_response_time": response_time
            }
        else:
            return {
                "service_status": "unhealthy",
                "service_response_time": response_time
            }
    except requests.exceptions.Timeout:
        return {
            "service_status": "unhealthy",
            "service_response_time": 5000
        }
    except requests.exceptions.ConnectionError:
        return {
            "service_status": "unhealthy",
            "service_response_time": 0
        }
    except Exception as e:
        logger.debug(f"健康检查失败: {e}")
        return {
            "service_status": "unknown",
            "service_response_time": 0
        }

# ==================== 心跳上报 ====================
def send_heartbeat():
    """发送心跳，并获取待执行的命令"""
    device_id = get_device_id()
    version = get_current_version()
    metrics = collect_metrics()
    network_identity = get_network_identity()
    _, hardware_fingerprint = get_hardware_fingerprint(network_identity)
    
    # 收集容器状态
    container_info = collect_container_status("middleware")
    
    # 检查服务健康（只有容器运行时才检查）
    if container_info["container_status"] == "running":
        health_info = check_service_health("http://localhost:8088/api/metrics")
    else:
        health_info = {
            "service_status": "unknown",
            "service_response_time": 0
        }
    
    data = {
        "version": version,
        "agent_version": AGENT_VERSION,  # 上报 Agent 版本
        "frp_config_version": get_local_frp_config_version(),  # 上报 FRP 配置版本
        "ip_address": network_identity["ip_address"],
        "mac_address": network_identity["mac_address"],
        "hardware_fingerprint": hardware_fingerprint,
        **metrics,
        **container_info,
        **health_info
    }
    if BUNDLED_AGENT:
        data["agent_release_bundle"] = True
    
    # 确保所有字符串都是正确的UTF-8编码
    def ensure_utf8(d):
        if isinstance(d, str):
            return d.encode('utf-8', errors='replace').decode('utf-8')
        elif isinstance(d, dict):
            return {k: ensure_utf8(v) for k, v in d.items()}
        elif isinstance(d, list):
            return [ensure_utf8(item) for item in d]
        return d
    
    data = ensure_utf8(data)
    
    try:
        resp = requests.post(
            f"{CLOUD_SERVER}/devices/{device_id}/heartbeat/",
            json=data,
            headers={'Content-Type': 'application/json; charset=utf-8'},
            timeout=10
        )
        
        if resp.status_code == 200:
            return resp.json()
        elif resp.status_code == 404:
            # 设备在服务器上不存在，可能已被删除，强制重新注册
            logger.warning(f"设备不存在(404)，正在重新注册...")
            if os.path.exists(DEVICE_ID_FILE):
                os.remove(DEVICE_ID_FILE)
            # 重新注册
            new_device_id = register_device()
            logger.info(f"重新注册成功: {new_device_id}")
            return {"command": "none"}
        else:
            logger.warning(f"心跳失败: {resp.status_code}")
            return {"command": "none"}
    except Exception as e:
        logger.error(f"心跳失败: {e}")
        return {"command": "none"}

# ==================== FRP 内网穿透管理 ====================
def get_local_frp_config_version():
    """向平台上报本地版本，必要时用 0 请求重下发已授权配置。"""
    version_file = "/etc/frp/.version"
    try:
        with open(version_file, 'r') as f:
            version = int(f.read().strip())
    except (OSError, ValueError):
        return 0
    if version <= 0:
        return 0

    # 仅在 systemd 明确给出故障或停用状态时请求恢复，避免干扰 systemd 自身重试。
    try:
        result = subprocess.run(
            ["systemctl", "show", "-p", "ActiveState", "-p", "UnitFileState", FRP_SERVICE_NAME],
            capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("无法读取 frpc 状态: %s", exc)
        return version
    if result.returncode == 0:
        states = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if states.get("ActiveState") in {"inactive", "failed"} or states.get("UnitFileState") == "disabled":
            return 0
    return version


def save_local_frp_config_version(version):
    """保存本地 FRP 配置版本"""
    version_file = "/etc/frp/.version"
    try:
        os.makedirs(os.path.dirname(version_file), exist_ok=True)
        with open(version_file, 'w') as f:
            f.write(str(version))
    except Exception as e:
        logger.warning(f"保存 FRP 配置版本失败: {e}")


def render_frpc_ini(frp_config):
    """
    根据云端配置生成 frpc.ini 内容
    frp_config: {
        'server_addr': 'frp9.mmszxc.xin',
        'server_port': 39981,
        'token': '198631',
        'config_version': 1,
        'tunnels': {
            'ssh': {'type': 'tcp', 'local_port': 22, 'remote_port': 39983},
            'web': {'type': 'tcp', 'local_port': 8088, 'remote_port': 39984}
        }
    }
    """
    device_id = get_device_id()
    
    lines = [
        "# FRP Client Configuration - Auto Generated by Device Agent",
        "# DO NOT EDIT MANUALLY",
        "",
        "[common]",
        f"server_addr = {frp_config['server_addr']}",
        f"server_port = {frp_config['server_port']}",
        f"token = {frp_config['token']}",
        "",
    ]
    
    # 添加隧道配置
    tunnels = frp_config.get('tunnels', {})
    for tunnel_name, tunnel_cfg in tunnels.items():
        lines.append(f"[{device_id}_{tunnel_name}]")
        lines.append(f"type = {tunnel_cfg.get('type', 'tcp')}")
        lines.append(f"local_ip = 127.0.0.1")
        lines.append(f"local_port = {tunnel_cfg['local_port']}")
        lines.append(f"remote_port = {tunnel_cfg['remote_port']}")
        lines.append("")
    
    return "\n".join(lines)


def ensure_frpc_binary():
    """确保 frpc 二进制文件存在（从云端服务器下载）"""
    if os.path.exists(FRP_BINARY_PATH):
        return True
    
    logger.info("frpc 不存在，尝试从云端下载...")
    
    # 检测架构
    import platform
    arch = platform.machine()
    if arch in ('aarch64', 'arm64'):
        frp_arch = "arm64"
    elif arch in ('x86_64', 'amd64'):
        frp_arch = "amd64"
    else:
        logger.error(f"不支持的架构: {arch}")
        return False
    
    # 🔥 从云端服务器下载（不走 GitHub）
    download_url = f"{CLOUD_SERVER.replace('/api', '')}/static/frpc-{frp_arch}"
    
    try:
        logger.info(f"下载 frpc: {download_url}")
        resp = requests.get(download_url, timeout=120, stream=True)
        resp.raise_for_status()
        
        # 确保目录存在
        os.makedirs(os.path.dirname(FRP_BINARY_PATH), exist_ok=True)
        
        # 直接写入目标路径
        with open(FRP_BINARY_PATH, 'wb') as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)
        
        os.chmod(FRP_BINARY_PATH, 0o755)
        logger.info(f"frpc 已安装到: {FRP_BINARY_PATH}")
        return True
        
    except Exception as e:
        logger.error(f"下载 frpc 失败: {e}")
        return False


def ensure_frpc_service():
    """确保 frpc 服务存在，并在重新启用 FRP 时恢复开机自启。"""
    service_file = f"/etc/systemd/system/{FRP_SERVICE_NAME}.service"

    service_content = f"""[Unit]
Description=FRP Client Service
After=network.target

[Service]
Type=simple
ExecStart={FRP_BINARY_PATH} -c {FRP_CONFIG_FILE}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""
    
    try:
        if not os.path.exists(service_file):
            with open(service_file, 'w') as f:
                f.write(service_content)
            subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=30)
            logger.info(f"frpc 服务已创建: {service_file}")
        subprocess.run(["systemctl", "enable", FRP_SERVICE_NAME], check=True, timeout=30)
        return True

    except (OSError, subprocess.SubprocessError) as e:
        logger.error(f"准备 frpc 服务失败: {e}")
        return False


def has_managed_ssh_config():
    """纳管目录中仅有锁文件时，不改变旧设备行为。"""
    return any(os.path.lexists(os.path.join(SSH_MANAGEMENT_ROOT, name)) for name in ('enrollment.json', 'state.json'))


def apply_frp_config(frp_config):
    """受管设备在同一把锁下进行 FRP 同步；未纳管设备保持原路径。"""
    if not has_managed_ssh_config():
        return _apply_frp_config(frp_config)
    try:
        from ssh_management import SshManagement

        manager = SshManagement(get_device_id(), load_enrollment=False)
        with manager.lock():
            result = _apply_frp_config(frp_config, render_guard=manager.render_cloud_config)
            if result[0]:
                manager.note_frp_enabled(True)
            return result
    except (ImportError, OSError, ValueError) as exc:
        logger.warning("受管 SSH 的 FRP 配置未写入 (%s)", type(exc).__name__)
        return False, "受管 SSH 保护不可用；拒绝覆盖本机 FRP 配置"


def _apply_frp_config(frp_config, render_guard=None):
    """
    应用 FRP 配置：生成配置文件，启动/重启服务
    返回: (success, error_message)
    """
    try:
        # 1. 确保 frpc 二进制存在
        if not ensure_frpc_binary():
            return False, "frpc 二进制不存在且下载失败"
        
        # 2. 生成配置文件
        config_dir = os.path.dirname(FRP_CONFIG_FILE)
        os.makedirs(config_dir, exist_ok=True)
        
        ini_content = render_frpc_ini(frp_config)
        if render_guard is None:
            with open(FRP_CONFIG_FILE, 'w') as f:
                f.write(ini_content)
        else:
            from ssh_management import atomic_write

            atomic_write(Path(FRP_CONFIG_FILE), render_guard(ini_content))
        logger.info(f"FRP 配置已写入: {FRP_CONFIG_FILE}")
        
        # 3. 确保 systemd 服务存在
        if not ensure_frpc_service():
            return False, "创建 frpc 服务失败"
        
        # 4. 重启服务
        subprocess.run(["systemctl", "restart", FRP_SERVICE_NAME], check=True, timeout=30)
        logger.info("frpc 服务已重启")
        
        # 5. 等待并检查状态
        time.sleep(3)
        result = subprocess.run(
            ["systemctl", "is-active", FRP_SERVICE_NAME],
            capture_output=True, text=True
        )
        
        if result.stdout.strip() == "active":
            # 保存配置版本
            config_version = frp_config.get('config_version', 1)
            save_local_frp_config_version(config_version)
            logger.info(f"FRP 配置应用成功，版本: {config_version}")
            return True, ""
        else:
            return False, f"frpc 服务未能正常启动: {result.stdout.strip()}"
        
    except subprocess.TimeoutExpired:
        return False, "操作超时"
    except Exception as e:
        return False, str(e)


def disable_frp():
    """平台要求停用时，不允许试登超时重新启动 FRP。"""
    if not has_managed_ssh_config():
        return _disable_frp()
    try:
        from ssh_management import SshManagement

        manager = SshManagement(get_device_id(), load_enrollment=False)
        with manager.lock():
            manager.note_frp_enabled(False)
            return _disable_frp()
    except (ImportError, OSError, ValueError) as exc:
        # 即使纳管模块损坏，停用请求也应尽力关闭 FRP，而不是留下暴露入口。
        logger.warning("无法记录受管 SSH 的 FRP 停用状态 (%s)", type(exc).__name__)
        return _disable_frp()


def _disable_frp():
    """
    停用本地 FRP：停止并禁用 systemd 服务。
    返回: (success, error_message)
    """
    try:
        subprocess.run(["systemctl", "stop", FRP_SERVICE_NAME], check=False, timeout=30)
        subprocess.run(["systemctl", "disable", FRP_SERVICE_NAME], check=False, timeout=30)
        save_local_frp_config_version(0)
        logger.info("frpc 服务已停止并禁用")
        return True, ""
    except subprocess.TimeoutExpired:
        return False, "停用 FRP 超时"
    except Exception as e:
        return False, str(e)


def report_frp_status(status, error_message=""):
    """上报 FRP 状态到云端"""
    device_id = get_device_id()
    try:
        requests.post(
            f"{CLOUD_SERVER}/devices/{device_id}/report_frp_status/",
            json={"status": status, "error_message": error_message},
            timeout=10
        )
    except Exception as e:
        logger.debug(f"上报 FRP 状态失败: {e}")

# ==================== 容器日志收集与上传 ====================
def get_container_log_path(container_name):
    """获取容器日志文件路径"""
    try:
        result = subprocess.run(
            ["docker", "inspect", container_name, "--format", "{{.LogPath}}"],
            capture_output=True,
            text=True,
            timeout=10
        )
        if result.returncode == 0:
            return result.stdout.strip()
        return None
    except Exception as e:
        logger.error(f"获取容器日志路径失败: {e}")
        return None

def collect_container_logs(container_name="middleware", lines=100):
    """
    收集容器日志 - 直接读取日志文件，避免 docker logs 命令卡住
    """
    try:
        # 方式1：直接读取日志文件（更稳定）
        log_path = get_container_log_path(container_name)
        if log_path and os.path.exists(log_path):
            try:
                # 使用 tail 命令读取最后 N 行（更快）
                result = subprocess.run(
                    ["tail", "-n", str(lines), log_path],
                    capture_output=True,
                    text=True,
                    timeout=5
                )
                if result.returncode == 0 and result.stdout:
                    # 解析 JSON 格式的 Docker 日志
                    log_lines = []
                    for line in result.stdout.strip().split('\n'):
                        try:
                            import json
                            log_entry = json.loads(line)
                            log_content = log_entry.get('log', '').rstrip('\n')
                            if log_content:
                                log_lines.append(log_content)
                        except json.JSONDecodeError:
                            # 非 JSON 格式，直接添加
                            if line.strip():
                                log_lines.append(line.strip())
                    if log_lines:
                        return '\n'.join(log_lines)
            except subprocess.TimeoutExpired:
                logger.warning(f"读取日志文件超时: {log_path}")
            except Exception as e:
                logger.debug(f"读取日志文件失败，尝试 docker logs: {e}")
        
        # 方式2：回退到 docker logs 命令（设置更短的超时）
        result = subprocess.run(
            ["docker", "logs", "--tail", str(lines), container_name],
            capture_output=True,
            text=True,
            timeout=10  # 缩短超时时间
        )
        logs = result.stdout + result.stderr
        return logs.strip() if logs else ""
        
    except subprocess.TimeoutExpired:
        logger.warning(f"收集容器日志超时: {container_name}")
        return ""
    except Exception as e:
        logger.error(f"收集容器日志失败: {e}")
        return ""

def upload_container_logs(container_name="middleware"):
    """上传容器日志到服务器"""
    device_id = get_device_id()
    logs = collect_container_logs(container_name)
    
    if not logs:
        return False
    
    try:
        resp = requests.post(
            f"{CLOUD_SERVER}/devices/{device_id}/upload_logs/",
            json={
                "logs": logs,
                "container_name": container_name
            },
            timeout=30
        )
        
        if resp.status_code == 200:
            logger.debug("容器日志上传成功")
            return True
        else:
            logger.warning(f"日志上传失败: {resp.status_code}")
            return False
    except Exception as e:
        logger.error(f"日志上传失败: {e}")
        return False

# ==================== Agent 自动更新 ====================
def check_agent_update():
    """检查 Agent 是否有新版本"""
    try:
        resp = requests.get(
            f"{CLOUD_SERVER}/agent/version/",
            timeout=10
        )
        if resp.status_code == 200:
            data = resp.json()
            latest_version = data.get('version', '')
            if latest_version and latest_version != AGENT_VERSION:
                logger.info(f"发现 Agent 新版本: {latest_version} (当前: {AGENT_VERSION})")
                return latest_version
        return None
    except Exception as e:
        logger.debug(f"检查 Agent 更新失败: {e}")
        return None

def download_new_agent():
    """下载新版本 Agent 脚本"""
    try:
        resp = requests.get(
            f"{CLOUD_SERVER}/agent/download/",
            timeout=60
        )
        if resp.status_code == 200:
            return resp.text
        else:
            logger.error(f"下载 Agent 失败: {resp.status_code}")
            return None
    except Exception as e:
        logger.error(f"下载 Agent 失败: {e}")
        return None

def apply_agent_update():
    """应用 Agent 更新：下载新版本并重启服务"""
    if BUNDLED_AGENT or has_managed_ssh_config():
        logger.warning("当前 Agent 需要通过可信运维入口升级完整发布包")
        return False

    logger.info("开始更新 Agent...")
    
    # 1. 下载新版本
    new_script = download_new_agent()
    if not new_script:
        logger.error("下载新版本失败，取消更新")
        return False
    
    # 2. 备份当前版本
    backup_path = f"{AGENT_SCRIPT_PATH}.backup"
    try:
        if os.path.exists(AGENT_SCRIPT_PATH):
            import shutil
            shutil.copy2(AGENT_SCRIPT_PATH, backup_path)
            logger.info(f"已备份当前版本到: {backup_path}")
    except Exception as e:
        logger.warning(f"备份失败: {e}")
    
    # 3. 写入新版本
    try:
        with open(AGENT_SCRIPT_PATH, 'w') as f:
            f.write(new_script)
        logger.info("新版本已写入")
    except Exception as e:
        logger.error(f"写入新版本失败: {e}")
        # 尝试恢复备份
        if os.path.exists(backup_path):
            import shutil
            shutil.copy2(backup_path, AGENT_SCRIPT_PATH)
            logger.info("已恢复备份版本")
        return False
    
    # 4. 重启服务
    logger.info("重启 Agent 服务...")
    try:
        subprocess.run(
            ["systemctl", "restart", "device-agent"],
            timeout=30
        )
    except Exception as e:
        logger.error(f"重启服务失败: {e}")
        return False
    
    return True

# ==================== 轮询部署任务 ====================
def poll_deployment_tasks():
    """轮询待执行的部署任务"""
    device_id = get_device_id()
    
    try:
        # 首先获取设备的数据库主键
        device_resp = requests.get(
            f"{CLOUD_SERVER}/devices/{device_id}/",
            timeout=10
        )
        
        if device_resp.status_code != 200:
            logger.warning(f"获取设备信息失败: {device_resp.status_code}")
            return []
        
        device_pk = device_resp.json().get('id')
        if not device_pk:
            logger.warning("设备信息中没有主键")
            return []
        
        # 使用设备主键查询待执行的部署任务
        resp = requests.get(
            f"{CLOUD_SERVER}/deployments/",
            params={"device": device_pk, "status": "pending"},
            timeout=10
        )
        
        if resp.status_code == 200:
            data = resp.json()
            tasks = data.get('results', [])
            return tasks
        else:
            logger.warning(f"轮询部署任务失败: {resp.status_code}")
            return []
    except Exception as e:
        logger.error(f"轮询部署任务失败: {e}")
        return []

# ==================== 部署任务执行 ====================
def execute_deployment(task):
    """执行部署任务"""
    task_id = task['id']
    task_type = task.get('task_type', 'deploy')
    image_info = task.get('image_info', {})
    container_name = task.get('container_name', 'middleware')
    container_config = task.get('container_config', {})
    config = task.get('config', {})
    
    # 如果是重启任务，执行简单的容器重启
    # 支持两种方式：task_type='restart' 或 config.action='restart_container'
    if task_type == 'restart' or config.get('action') == 'restart_container':
        return execute_restart(task_id, container_name)
    
    logger.info(f"开始执行部署任务 #{task_id}")
    
    # 检查镜像信息是否存在
    if not image_info:
        error_msg = "任务缺少镜像信息，无法部署"
        logger.error(error_msg)
        report_deployment_progress(task_id, status="failed", progress=0,
                                   error_message=error_msg)
        return False
    
    logger.info(f"镜像: {image_info.get('full_name', 'unknown')}")
    logger.info(f"容器名称: {container_name}")
    
    try:
        # 步骤1：更新状态为running
        report_deployment_progress(task_id, status="downloading", progress=10, 
                                   message="Pulling Docker image...")
        
        # 步骤2：拉取镜像
        full_name = image_info.get('full_name')
        if not full_name:
            raise Exception("镜像信息不完整")
        
        logger.info(f"拉取镜像: {full_name}")
        result = subprocess.run(
            ["docker", "pull", full_name],
            capture_output=True,
            text=True,
            timeout=600  # 10分钟超时
        )
        
        if result.returncode != 0:
            raise Exception(f"镜像拉取失败: {result.stderr}")
        
        logger.info("镜像拉取完成")
        report_deployment_progress(task_id, status="configuring", progress=50,
                                   message="Image pulled, preparing container...")
        
        # 步骤3：停止并删除旧容器（如果存在）
        logger.info(f"停止旧容器: {container_name}")
        subprocess.run(["docker", "stop", container_name], 
                      capture_output=True, timeout=30)
        subprocess.run(["docker", "rm", container_name], 
                      capture_output=True, timeout=30)
        
        # 步骤4：构建docker run命令
        cmd = ["docker", "run", "-d", "--name", container_name]
        
        # 添加端口映射
        ports = container_config.get('ports', {})
        for container_port, host_port in ports.items():
            cmd.extend(["-p", f"{host_port}:{container_port.replace('/tcp', '')}"])
        
        # 添加环境变量
        environment = container_config.get('environment', {})
        for key, value in environment.items():
            cmd.extend(["-e", f"{key}={value}"])
        
        # 添加数据卷
        volumes = container_config.get('volumes', {})
        for host_path, bind_config in volumes.items():
            container_path = bind_config.get('bind', host_path)
            cmd.extend(["-v", f"{host_path}:{container_path}"])
        
        # 添加重启策略
        restart_policy = container_config.get('restart_policy', {})
        restart_name = restart_policy.get('Name', 'always')
        cmd.extend(["--restart", restart_name])
        
        # 添加镜像名称
        cmd.append(full_name)
        
        # 步骤5：启动容器
        logger.info(f"启动容器: {' '.join(cmd)}")
        report_deployment_progress(task_id, status="starting", progress=80,
                                   message="Starting container...")
        
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        
        if result.returncode != 0:
            raise Exception(f"容器启动失败: {result.stderr}")
        
        container_id = result.stdout.strip()
        logger.info(f"容器启动成功: {container_id[:12]}")
        
        # 步骤6：等待容器运行
        time.sleep(5)
        
        # 步骤7：检查容器状态
        check_result = subprocess.run(
            ["docker", "ps", "--filter", f"name={container_name}", "--format", "{{.Status}}"],
            capture_output=True,
            text=True
        )
        
        if "Up" not in check_result.stdout:
            raise Exception("容器未能正常运行")
        
        # 步骤8：更新版本文件
        version = image_info.get('tag', 'unknown')
        save_version(version)
        
        # 步骤9：上报成功
        logger.info(f"部署成功: {image_info.get('name')}:{version}")
        report_deployment_progress(task_id, status="completed", progress=100,
                                   message="Deployment completed")
        return True
        
    except subprocess.TimeoutExpired:
        error_msg = "操作超时"
        logger.error(f"部署失败: {error_msg}")
        report_deployment_progress(task_id, status="failed", progress=0, 
                                   error_message=error_msg)
        return False
    except Exception as e:
        error_msg = str(e)
        logger.error(f"部署失败: {error_msg}")
        report_deployment_progress(task_id, status="failed", progress=0,
                                   error_message=error_msg)
        return False

# ==================== 重启任务执行 ====================
def execute_restart(task_id, container_name):
    """执行容器重启任务"""
    logger.info(f"开始执行重启任务 #{task_id}")
    logger.info(f"容器名称: {container_name}")
    
    try:
        # 步骤1：更新状态
        report_deployment_progress(task_id, status="running", progress=30, 
                                   message="Restarting container...")
        
        # 步骤2：重启容器
        logger.info(f"重启容器: {container_name}")
        result = subprocess.run(
            ["docker", "restart", container_name],
            capture_output=True,
            text=True,
            timeout=60
        )
        
        if result.returncode != 0:
            raise Exception(f"容器重启失败: {result.stderr}")
        
        logger.info("容器重启成功")
        report_deployment_progress(task_id, status="running", progress=70,
                                   message="Waiting for container...")
        
        # 步骤3：等待容器运行
        time.sleep(5)
        
        # 步骤4：检查容器状态
        check_result = subprocess.run(
            ["docker", "ps", "--filter", f"name={container_name}", "--format", "{{.Status}}"],
            capture_output=True,
            text=True
        )
        
        if "Up" not in check_result.stdout:
            raise Exception("容器未能正常运行")
        
        # 步骤5：上报成功
        logger.info(f"重启成功: {container_name}")
        report_deployment_progress(task_id, status="completed", progress=100,
                                   message="Restart completed")
        return True
        
    except subprocess.TimeoutExpired:
        error_msg = "重启操作超时"
        logger.error(f"重启失败: {error_msg}")
        report_deployment_progress(task_id, status="failed", progress=0, 
                                   error_message=error_msg)
        return False
    except Exception as e:
        error_msg = str(e)
        logger.error(f"重启失败: {error_msg}")
        report_deployment_progress(task_id, status="failed", progress=0,
                                   error_message=error_msg)
        return False

def report_deployment_progress(task_id, **kwargs):
    """上报部署进度"""
    try:
        requests.post(
            f"{CLOUD_SERVER}/deployments/{task_id}/update_progress/",
            json=kwargs,
            timeout=5
        )
        logger.debug(f"上报部署进度: {kwargs}")
    except Exception as e:
        logger.warning(f"上报部署进度失败: {e}")

# ==================== OTA更新 ====================
def execute_update(task_id, version):
    """执行OTA更新"""
    logger.info(f"开始OTA更新: {version}")
    
    try:
        # 步骤1：拉取新镜像
        logger.info("[1/3] 下载新版本...")
        report_update_progress(task_id, "downloading", 30)
        
        image = f"registry:5000/middleware:{version}"
        result = subprocess.run(
            ["docker", "pull", image],
            capture_output=True,
            text=True,
            timeout=600
        )
        
        if result.returncode != 0:
            raise Exception(f"镜像拉取失败: {result.stderr}")
        
        # 步骤2：停止旧容器
        logger.info("[2/3] 停止旧服务...")
        report_update_progress(task_id, "installing", 60)
        subprocess.run(["docker", "stop", "middleware"], capture_output=True)
        subprocess.run(["docker", "rm", "middleware"], capture_output=True)
        
        # 步骤3：启动新容器
        logger.info("[3/3] 启动新版本...")
        cmd = [
            "docker", "run",
            "-d",
            "--name", "middleware",
            "--restart", "always",
            "--network", "host",
            "-v", "/work/config:/work/config",
            "-v", "/work/localstore:/work/localstore",
            "--env-file", "/work/.env",
            image
        ]
        
        result = subprocess.run(cmd, capture_output=True, text=True)
        
        if result.returncode != 0:
            raise Exception(f"容器启动失败: {result.stderr}")
        
        # 等待健康检查
        time.sleep(10)
        
        # 更新版本文件
        save_version(version)
        
        logger.info(f"✓ 更新成功: {version}")
        report_update_progress(task_id, "success", 100)
        return True
        
    except Exception as e:
        logger.error(f"✗ 更新失败: {e}")
        report_update_progress(task_id, "failed", 0, str(e))
        return False

def report_update_progress(task_id, status, progress, error_msg=""):
    """上报更新进度"""
    try:
        requests.post(
            f"{CLOUD_SERVER}/updates/{task_id}/update_progress/",
            json={
                "status": status,
                "progress": progress,
                "error_message": error_msg
            },
            timeout=5
        )
    except Exception as e:
        logger.warning(f"上报更新进度失败: {e}")

# ==================== 项目部署 ====================
def poll_project_deployments():
    """轮询项目部署任务"""
    device_id = get_device_id()
    
    try:
        # 获取设备主键
        device_resp = requests.get(
            f"{CLOUD_SERVER}/devices/{device_id}/",
            timeout=10
        )
        
        if device_resp.status_code != 200:
            return []
        
        device_pk = device_resp.json().get('id')
        
        # 查询待执行的项目部署任务
        resp = requests.get(
            f"{CLOUD_SERVER}/project-deployments/",
            params={"device_id": device_id, "status": "pending"},
            timeout=10
        )
        
        if resp.status_code == 200:
            return resp.json().get('results', [])
        else:
            logger.warning(f"轮询项目部署任务失败: {resp.status_code}")
            return []
    except Exception as e:
        logger.error(f"轮询项目部署任务失败: {e}")
        return []

def _code_archive_path(stage, name):
    """Reject unsafe names on both Linux and Windows before extracting anything."""
    path = Path(name)
    if (not name or '\x00' in name or '\\' in name or ':' in name
            or path.is_absolute() or '..' in path.parts):
        raise ValueError(f'Unsafe code archive path: {name!r}')
    destination = stage / path
    try:
        destination.resolve().relative_to(stage.resolve())
    except ValueError:
        raise ValueError(f'Code archive path escapes staging: {name!r}') from None
    return destination


def _extract_code_archive(archive_path, stage):
    """Read every regular file fully (including ZIP CRC checks) into private staging."""
    import zipfile
    import tarfile
    import shutil

    directories = []
    file_count = 0
    if zipfile.is_zipfile(archive_path):
        with zipfile.ZipFile(archive_path) as archive:
            members = archive.infolist()
            for member in members:
                _code_archive_path(stage, member.filename)
                kind = stat.S_IFMT(member.external_attr >> 16)
                if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ValueError('Code archives cannot contain links or special files')
            for member in members:
                destination = _code_archive_path(stage, member.filename)
                mode = (member.external_attr >> 16) & 0o777
                if member.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                    if mode:
                        directories.append((destination, mode))
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as source, destination.open('wb') as output:
                        shutil.copyfileobj(source, output)
                    if mode:
                        destination.chmod(mode)
                    file_count += 1
    else:
        with tarfile.open(archive_path, 'r:*') as archive:
            members = archive.getmembers()
            for member in members:
                _code_archive_path(stage, member.name)
                if not (member.isfile() or member.isdir()):
                    raise ValueError('Code archives cannot contain links or special files')
            for member in members:
                destination = _code_archive_path(stage, member.name)
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                    directories.append((destination, member.mode & 0o777))
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as source, destination.open('wb') as output:
                        shutil.copyfileobj(source, output)
                    destination.chmod(member.mode & 0o777)
                    file_count += 1
            # Tar end markers may precede the compression trailer; validate it too.
            while archive.fileobj.read(1024 * 1024):
                pass
    if not file_count:
        raise ValueError('Code archive contains no regular files')
    # Apply directory permissions last so read-only directories can contain files.
    for directory, mode in sorted(directories, key=lambda entry: len(entry[0].parts), reverse=True):
        directory.chmod(mode)


def _carry_code_runtime(backup: Path, stage: Path, moved: List[Tuple[Path, Path]]) -> None:
    """将原运行数据移入暂存代码，并按移动顺序记录原路径和目标路径。

    Args:
        backup: 本次更新备份的原代码目录。
        stage: 已校验的新代码暂存目录。
        moved: 追加移动记录，供调用方失败时逆序恢复。

    Raises:
        ValueError: 受保护的配置或数据库目录是符号链接。
        OSError: 运行数据移动失败，由外层事务恢复原目录。
    """
    import shutil

    scopes = [backup] + [entry for entry in backup.iterdir()
                         if entry.is_dir() and not entry.is_symlink()]
    runtime_paths = []
    for scope in scopes:
        runtime_paths.extend([scope / '.env', scope / 'localstore'])
        # 只保留运行目录，不解释业务字段或使用废弃的迁移清单。
        plugin_root = scope / 'config/plugins'
        if (scope / 'config').is_symlink() or plugin_root.is_symlink():
            raise ValueError('Plugin runtime configuration must not be a symlink')
        if plugin_root.exists():
            runtime_paths.append(plugin_root)
        server = scope / 'server'
        if server.is_symlink():
            raise ValueError('Runtime server directory must not be a symlink')
        if server.is_dir():
            runtime_paths.extend(server.glob('db.sqlite3*'))
    for source in runtime_paths:
        if not source.exists() and not source.is_symlink():
            continue
        destination = stage / source.relative_to(backup)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink() or destination.is_file():
            destination.unlink()
        elif destination.exists():
            shutil.rmtree(destination)
        # Rename keeps live database/log inodes, including the SQLite sidecar files.
        os.replace(str(source), str(destination))
        moved.append((source, destination))


def download_and_extract_code_package(code_package_info, target_dir):
    """Stage and validate code, then replace entries with rollback, keeping the mount root."""
    import tempfile
    import shutil

    pkg_id = code_package_info.get('id')
    pkg_name = code_package_info.get('name')
    pkg_version = code_package_info.get('version')
    logger.info(f"下载代码包: {pkg_name} ({pkg_version})")
    target = Path(target_dir).resolve()
    if target == target.parent or (target.exists() and not target.is_dir()):
        raise ValueError('Code target must be a non-root directory')
    target.parent.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix=f'.{target.name}-update-', dir=str(target.parent)))
    stage = workspace / 'stage'
    backup = workspace / 'backup'
    keep_workspace = False
    download_url = f"{CLOUD_SERVER}/code-packages/{pkg_id}/download/"
    try:
        stage.mkdir()
        archive_path = workspace / 'package.archive'
        checksum = str(code_package_info.get('checksum') or '').lower()
        if checksum and not re.fullmatch(r'(?:[0-9a-f]{32}|[0-9a-f]{64})', checksum):
            raise ValueError('Invalid code package checksum')
        digest = hashlib.sha256() if len(checksum) == 64 else hashlib.md5()
        try:
            with requests.get(download_url, timeout=300, stream=True,
                              headers={'Accept-Encoding': 'identity'}) as resp:
                if resp.status_code != 200:
                    raise ValueError(f"下载失败: HTTP {resp.status_code}")
                total_size = resp.headers.get('content-length')
                downloaded = 0
                with archive_path.open('wb') as output:
                    for chunk in resp.iter_content(chunk_size=8192):
                        output.write(chunk)
                        digest.update(chunk)
                        downloaded += len(chunk)
                if total_size is not None and downloaded != int(total_size):
                    raise ValueError('Code package Content-Length mismatch')
                if code_package_info.get('size') is not None and downloaded != int(code_package_info['size']):
                    raise ValueError('Code package size mismatch')
                if checksum and digest.hexdigest() != checksum:
                    raise ValueError('Code package checksum mismatch')
        except Exception as exc:
            raise RuntimeError(f'Code package download failed: {exc}') from exc
        logger.info(f"代码包下载完成: {downloaded} bytes")
        _extract_code_archive(archive_path, stage)
        target.mkdir(exist_ok=True)
        backup.mkdir()
        saved = []
        installed = []
        runtime_moves = []
        try:
            # Keep the bind-mounted root inode; only its top-level entries move.
            for entry in list(target.iterdir()):
                os.replace(str(entry), str(backup / entry.name))
                saved.append(entry.name)
            _carry_code_runtime(backup, stage, runtime_moves)
            for entry in list(stage.iterdir()):
                os.replace(str(entry), str(target / entry.name))
                installed.append(entry.name)
        except BaseException:
            # Also roll back an interrupt before finally can clean up the backup.
            rollback_errors = []
            for name in reversed(installed):
                try:
                    os.replace(str(target / name), str(stage / name))
                except OSError as exc:
                    rollback_errors.append(str(exc))
            for source, destination in reversed(runtime_moves):
                try:
                    source.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(str(destination), str(source))
                except OSError as exc:
                    rollback_errors.append(str(exc))
            for name in saved:
                try:
                    original = backup / name
                    if original.exists() or original.is_symlink():
                        os.replace(str(original), str(target / name))
                except OSError as exc:
                    rollback_errors.append(str(exc))
            if rollback_errors:
                keep_workspace = True
                raise RuntimeError(f'Code rollback incomplete; backup retained at {backup}')
            raise
        logger.info(f"代码解压完成: {target_dir}")
        return True
    finally:
        if not keep_workspace:
            try:
                shutil.rmtree(workspace)
            except OSError:
                logger.warning(f'Code package staging cleanup failed: {workspace}')


def execute_project_restart(deployment):
    """执行项目重启任务（ProjectDeployment 类型）"""
    deployment_id = deployment['id']
    project = deployment.get('project_info') or deployment.get('project')
    
    # 获取容器名称
    container_name = 'middleware'  # 默认值
    if project:
        container_name = project.get('container_name', container_name)
    
    logger.info(f"开始执行重启任务 #{deployment_id}")
    logger.info(f"容器名称: {container_name}")
    
    try:
        # 步骤1：更新状态
        report_project_deployment_progress(deployment_id, status="starting", progress=30, 
                                           message="Restarting container...")
        
        # 步骤2：重启容器
        logger.info(f"重启容器: {container_name}")
        result = subprocess.run(
            ["docker", "restart", container_name],
            capture_output=True,
            text=True,
            timeout=60
        )
        
        if result.returncode != 0:
            raise Exception(f"容器重启失败: {result.stderr}")
        
        logger.info("容器重启成功")
        report_project_deployment_progress(deployment_id, status="running", progress=70,
                                           message="Waiting for container...")
        
        # 步骤3：等待容器运行
        time.sleep(5)
        
        # 步骤4：检查容器状态
        check_result = subprocess.run(
            ["docker", "ps", "--filter", f"name={container_name}", "--format", "{{.Status}}"],
            capture_output=True,
            text=True
        )
        
        if "Up" not in check_result.stdout:
            raise Exception("容器未能正常运行")
        
        # 步骤5：上报成功
        logger.info(f"重启成功: {container_name}")
        report_project_deployment_progress(deployment_id, status="completed", progress=100,
                                           message="Restart completed")
        return True
        
    except subprocess.TimeoutExpired:
        error_msg = "重启操作超时"
        logger.error(f"重启失败: {error_msg}")
        report_project_deployment_progress(deployment_id, status="failed", progress=0, 
                                           error_message=error_msg)
        return False
    except Exception as e:
        error_msg = str(e)
        logger.error(f"重启失败: {error_msg}")
        report_project_deployment_progress(deployment_id, status="failed", progress=0,
                                           error_message=error_msg)
        return False


def execute_project_deployment(deployment):
    """执行项目部署（支持代码包 + 本地镜像 + 重启）"""
    deployment_id = deployment['id']
    task_type = deployment.get('task_type', 'deploy')
    project = deployment.get('project_info') or deployment.get('project')
    
    # ========== 处理重启任务 ==========
    if task_type == 'restart':
        return execute_project_restart(deployment)
    
    # ========== 处理部署任务 ==========
    if not project:
        logger.error(f"部署任务 #{deployment_id} 缺少项目信息")
        report_project_deployment_progress(deployment_id, status="failed", progress=0,
                                           error_message="缺少项目信息")
        return False
    
    project_name = project.get('name')
    project_version = project.get('version')
    
    logger.info(f"开始执行项目部署 #{deployment_id}")
    logger.info(f"项目: {project_name} v{project_version}")
    
    git_commit = ""
    
    try:
        # ========== 步骤1: 检查Docker镜像 ==========
        report_project_deployment_progress(deployment_id, status="pulling_image", progress=10, 
                                           message="Checking Docker image...")
        
        docker_image = project.get('docker_image_info')
        # 支持直接指定本地镜像名称
        local_image_name = project.get('local_image_name', '')
        image_full_name = None
        
        if local_image_name:
            # 使用本地预装镜像（不拉取）
            image_full_name = local_image_name
            logger.info(f"使用本地镜像: {image_full_name}")
            
            # 检查镜像是否存在
            check_result = subprocess.run(
                ["docker", "images", "-q", image_full_name],
                capture_output=True, text=True
            )
            if not check_result.stdout.strip():
                raise Exception(f"本地镜像不存在: {image_full_name}")
            logger.info("本地镜像检查通过")
            
        elif docker_image:
            image_full_name = docker_image.get('full_name')
            logger.info(f"拉取镜像: {image_full_name}")
            result = subprocess.run(
                ["docker", "pull", image_full_name],
                capture_output=True,
                text=True,
                timeout=600
            )
            
            if result.returncode != 0:
                logger.warning(f"镜像拉取失败(可能本地已有): {result.stderr}")
            else:
                logger.info("镜像拉取完成")
        else:
            logger.info("未指定Docker镜像，将使用现有镜像")
        
        # ========== 步骤2: 获取代码 ==========
        report_project_deployment_progress(deployment_id, status="pulling_code", progress=30,
                                           message="Pulling project code...")
        
        # 宿主机上的代码目录
        code_mount_path = project.get('code_mount_path', '/opt/project-code')
        work_dir = project.get('work_dir', '/work')
        
        code_package = project.get('code_package_info')
        git_repo = project.get('git_repo')
        
        # 优先使用代码包
        if code_package:
            logger.info(f"使用代码包: {code_package.get('name')} v{code_package.get('version')}")
            download_and_extract_code_package(code_package, code_mount_path)
            git_commit = f"pkg-{code_package.get('version')}"
        
        # 备选：使用Git
        elif git_repo:
            git_branch = project.get('git_branch', 'main')
            logger.info(f"拉取代码: {git_repo} (分支: {git_branch})")
            
            os.makedirs(code_mount_path, exist_ok=True)
            
            git_dir = os.path.join(code_mount_path, '.git')
            if os.path.exists(git_dir):
                result = subprocess.run(
                    ["git", "-C", code_mount_path, "pull", "origin", git_branch],
                    capture_output=True, text=True, timeout=300
                )
            else:
                result = subprocess.run(
                    ["git", "clone", "-b", git_branch, git_repo, code_mount_path],
                    capture_output=True, text=True, timeout=300
                )
            
            if result.returncode != 0:
                raise Exception(f"代码拉取失败: {result.stderr}")
            
            commit_result = subprocess.run(
                ["git", "-C", code_mount_path, "rev-parse", "HEAD"],
                capture_output=True, text=True
            )
            git_commit = commit_result.stdout.strip()[:8] if commit_result.returncode == 0 else ""
            logger.info(f"代码拉取完成 (commit: {git_commit})")
        else:
            logger.info("未配置代码源，跳过代码获取")
        
        # ========== 步骤3: 写入配置 ==========
        report_project_deployment_progress(deployment_id, status="configuring", progress=50,
                                           message="Writing configuration...", git_commit=git_commit)
        
        # 配置目录（独立于代码）
        config_dir = "/opt/project-config"
        os.makedirs(config_dir, exist_ok=True)
        
        configs = project.get('configs', [])
        env_file = os.path.join(config_dir, '.env')
        
        with open(env_file, 'w') as f:
            f.write(f"# 项目配置 - 自动生成\n")
            f.write(f"# 项目: {project_name}\n")
            f.write(f"# 版本: {project_version}\n")
            f.write(f"# 生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n")
            for config in configs:
                key = config.get('key')
                value = config.get('value')
                f.write(f"{key}={value}\n")
        
        logger.info(f"配置文件已写入: {env_file} ({len(configs)}项)")

        # ========== 宿主机钩子 (post-deploy) ==========
        post_deploy_script = os.path.join(code_mount_path, "MiddlewareServer", "setup-browser.sh")
        if os.path.isfile(post_deploy_script):
            logger.info(f"执行宿主机钩子: {post_deploy_script}")
            hook_result = subprocess.run(
                ["bash", post_deploy_script, os.path.join(code_mount_path, "MiddlewareServer")],
                timeout=300, capture_output=True, text=True
            )
            if hook_result.returncode == 0:
                logger.info("宿主机钩子执行成功")
                if hook_result.stdout:
                    logger.info(f"钩子输出: {hook_result.stdout}")
            else:
                logger.warning(f"宿主机钩子执行失败: {hook_result.stderr}")

        # ========== 步骤4: 停止旧容器 ==========
        report_project_deployment_progress(deployment_id, status="starting", progress=70,
                                           message="Starting project...")
        
        container_name = project.get('container_name', 'app')
        start_command = project.get('start_command', '/start.sh')
        container_config = project.get('container_config', {})
        
        logger.info(f"停止旧容器: {container_name}")
        subprocess.run(["docker", "stop", container_name], capture_output=True, timeout=30)
        subprocess.run(["docker", "rm", container_name], capture_output=True, timeout=30)
        
        # ========== 步骤5: 启动新容器 ==========
        if image_full_name:
            cmd = ["docker", "run", "-d", "--name", container_name]
            
            # 重启策略
            restart_policy = container_config.get('restart_policy', 'unless-stopped')
            cmd.extend(["--restart", restart_policy])
            
            # GPU支持（NVIDIA runtime）- 你的场景需要这个
            runtime = container_config.get('runtime', '')
            if runtime == 'nvidia':
                cmd.extend(["--runtime", "nvidia"])
            
            # 网络模式（支持host模式）- 你的场景需要这个
            network_mode = container_config.get('network_mode', '')
            if network_mode == 'host':
                cmd.extend(["--network", "host"])
            else:
                # 端口映射（仅在非host模式下有效）
                ports = container_config.get('ports', {})
                for container_port, host_port in ports.items():
                    port_num = str(container_port).replace('/tcp', '').replace('/udp', '')
                    cmd.extend(["-p", f"{host_port}:{port_num}"])
            
            # 挂载代码目录到 /work
            cmd.extend(["-v", f"{code_mount_path}:{work_dir}"])
            
            # 挂载配置目录
            cmd.extend(["-v", f"{config_dir}:/config"])
            
            # 环境变量
            environment = container_config.get('environment', {})
            for key, value in environment.items():
                cmd.extend(["-e", f"{key}={value}"])
            
            # 特权模式（访问摄像头、串口等硬件需要）
            if container_config.get('privileged', False):
                cmd.append("--privileged")
            
            # 设备映射（如 /dev/video0, /dev/ttyUSB0）
            devices = container_config.get('devices', [])
            for device in devices:
                cmd.extend(["--device", device])
            
            # 额外的卷挂载
            volumes = container_config.get('volumes', {})
            for host_path, container_path in volumes.items():
                cmd.extend(["-v", f"{host_path}:{container_path}"])
            
            # 镜像名称
            cmd.append(image_full_name)
            
            # 启动命令
            # 支持你的格式: /bin/bash -c "cp /work/.../start.sh /start.sh && chmod +x /start.sh && /start.sh"
            if start_command:
                # 如果启动命令包含复杂脚本，用 bash -c 执行
                if '&&' in start_command or '|' in start_command or ';' in start_command:
                    cmd.extend(["/bin/bash", "-c", start_command])
                # 如果是 .sh 脚本，用 bash 执行（避免 ZIP 解压后可执行位丢失的问题）
                elif start_command.strip().endswith('.sh'):
                    cmd.extend(["/bin/bash", start_command.strip()])
                else:
                    cmd.append(start_command)
            
            logger.info(f"启动容器: {' '.join(cmd)}")
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            
            if result.returncode != 0:
                raise Exception(f"容器启动失败: {result.stderr}")
            
            container_id = result.stdout.strip()
            logger.info(f"容器启动成功: {container_id[:12]}")
        else:
            logger.warning("未指定镜像，无法启动容器")
        
        # ========== 步骤6: 健康检查 ==========
        report_project_deployment_progress(deployment_id, status="running", progress=90,
                                           message="Checking container status...")
        
        time.sleep(5)
        check_result = subprocess.run(
            ["docker", "ps", "--filter", f"name={container_name}", "--format", "{{.Status}}"],
            capture_output=True, text=True
        )
        
        if "Up" not in check_result.stdout:
            # 获取容器日志帮助排查
            log_result = subprocess.run(
                ["docker", "logs", "--tail", "20", container_name],
                capture_output=True, text=True
            )
            raise Exception(f"容器未能正常运行。日志: {log_result.stdout or log_result.stderr}")
        
        # ========== 步骤7: 完成 ==========
        logger.info(f"项目部署成功: {project_name} v{project_version}")
        report_project_deployment_progress(deployment_id, status="completed", progress=100,
                                           message="Deployment completed", git_commit=git_commit)
        
        # 更新本地版本文件
        save_version(f"{project_name}-{project_version}")
        
        return True
        
    except subprocess.TimeoutExpired:
        error_msg = "部署操作超时"
        logger.error(f"部署失败: {error_msg}")
        report_project_deployment_progress(deployment_id, status="failed", progress=0,
                                           error_message=error_msg)
        return False
    except Exception as e:
        error_msg = str(e)
        logger.error(f"部署失败: {error_msg}")
        report_project_deployment_progress(deployment_id, status="failed", progress=0,
                                           error_message=error_msg)
        return False

def report_project_deployment_progress(deployment_id, **kwargs):
    """上报项目部署进度"""
    try:
        # 确保所有字符串都是正确的UTF-8编码
        def ensure_utf8(data):
            if isinstance(data, str):
                # 确保字符串是正确的UTF-8
                return data.encode('utf-8', errors='replace').decode('utf-8')
            elif isinstance(data, dict):
                return {k: ensure_utf8(v) for k, v in data.items()}
            elif isinstance(data, list):
                return [ensure_utf8(item) for item in data]
            return data
        
        clean_kwargs = ensure_utf8(kwargs)
        
        resp = requests.post(
            f"{CLOUD_SERVER}/project-deployments/{deployment_id}/update_progress/",
            json=clean_kwargs,
            headers={'Content-Type': 'application/json; charset=utf-8'},
            timeout=5
        )
        resp.raise_for_status()
        logger.debug(f"上报项目部署进度: {clean_kwargs}")
    except Exception as e:
        logger.warning(f"上报项目部署进度失败: {e}")

# ==================== 配置管理功能 ====================
def sanitize_config_data(config_data):
    """清洗配置数据，移除非法字符"""
    import re
    
    def clean_string(s):
        if not isinstance(s, str):
            return s
        # 移除控制字符（0x00-0x1F, 0x7F-0x9F），保留换行符和制表符
        return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]', '', s)
    
    def clean_dict(d):
        if isinstance(d, dict):
            return {clean_string(k): clean_dict(v) for k, v in d.items()}
        elif isinstance(d, list):
            return [clean_dict(item) for item in d]
        elif isinstance(d, str):
            return clean_string(d)
        else:
            return d
    
    return clean_dict(config_data)


def apply_middleware_config(config_id, config_data):
    """应用MiddlewareServer配置"""
    import re
    import shutil
    from datetime import datetime
    
    try:
        # 清洗配置数据
        config_data = sanitize_config_data(config_data)
        
        # 默认代码路径，与Project.code_mount_path一致
        code_path = "/opt/project-code/MiddlewareServer"
        backup_path = f"/opt/config-backup/{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        
        logger.info("=" * 60)
        logger.info("开始应用配置...")
        logger.info(f"配置ID: {config_id}")
        logger.info("=" * 60)
        
        # ========== 步骤1: 备份当前配置 ==========
        logger.info("步骤1: 备份当前配置...")
        os.makedirs(backup_path, exist_ok=True)
        
        files_to_backup = [
            f"{code_path}/config/devices.yml",
            f"{code_path}/config/socket.yml",
            f"{code_path}/server/server/settings.py",
            f"{code_path}/frontend/vite.config.ts"
        ]
        
        for file_path in files_to_backup:
            if os.path.exists(file_path):
                filename = os.path.basename(file_path)
                shutil.copy2(file_path, f"{backup_path}/{filename}")
                logger.info(f"  已备份: {filename}")
        
        # ========== 步骤2: 生成新的配置文件 ==========
        logger.info("步骤2: 生成新的配置文件...")
        
        # 2.1 生成 devices.yml
        logger.info("  生成 devices.yml...")
        generate_devices_yml(f"{code_path}/config/devices.yml", config_data['cameras'])
        
        # 2.2 修改 PLC Socket 配置
        logger.info("  修改 socket 配置...")
        patch_plc_config(code_path, config_data['plc'])
        
        # 2.3 修改 vite.config.ts 中的 proxy target
        logger.info("  修改 vite.config.ts...")
        patch_vite_config(f"{code_path}/frontend/vite.config.ts", config_data['backend'])
        
        # ========== 步骤3: 重启容器 ==========
        logger.info("步骤3: 重启容器...")
        subprocess.run(["docker", "restart", "middleware"], check=True, timeout=60)
        logger.info("  容器重启命令已执行")
        
        # ========== 步骤4: 等待服务启动 ==========
        logger.info("步骤4: 等待服务启动...")
        time.sleep(15)  # 等待15秒让服务启动
        
        # ========== 步骤5: 验证服务 ==========
        logger.info("步骤5: 验证服务...")
        try:
            resp = requests.get("http://localhost:8088/", timeout=10)
            if resp.status_code == 200:
                logger.info("  ✅ 服务启动成功")
            else:
                logger.warning(f"  ⚠️ 服务响应异常: {resp.status_code}")
        except Exception as e:
            logger.warning(f"  ⚠️ 服务验证失败（可能正在启动）: {e}")
        
        logger.info("=" * 60)
        logger.info("✅ 配置应用成功")
        logger.info(f"备份位置: {backup_path}")
        logger.info("=" * 60)
        
        return {"success": True}
        
    except Exception as e:
        logger.error("=" * 60)
        logger.error(f"❌ 配置应用失败: {e}")
        logger.error("=" * 60)
        
        # 尝试回滚
        try:
            logger.info("尝试回滚配置...")
            rollback_config(backup_path, code_path)
            subprocess.run(["docker", "restart", "middleware"], timeout=60)
            logger.info("配置已回滚")
        except Exception as rollback_error:
            logger.error(f"回滚失败: {rollback_error}")
        
        return {"success": False, "error": str(e)}

def generate_devices_yml(output_path, cameras_config):
    """生成devices.yml - 使用安全的方式构建YAML内容"""
    import re
    import yaml
    
    # 相机的默认配置
    camera_defaults = {
        "样品盘": {"exposure": 11000, "frame_rate": 3, "reverse_y": False},
        "前处理": {"exposure": 5600, "frame_rate": 6, "reverse_y": True},
        "孔板传送": {"exposure": 8000, "frame_rate": 3, "reverse_y": False},
        "提取-纯化": {"exposure": 12000, "frame_rate": 3, "reverse_y": False},
        "反应体系构建": {"exposure": 5000, "frame_rate": 3, "reverse_y": False}
    }
    
    # 清洗相机名称和IP，移除非法字符
    def clean_str(s):
        if not isinstance(s, str):
            return str(s)
        return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]', '', s).strip()
    
    # 构建设备配置列表
    devices = []
    for name, ip in cameras_config.items():
        clean_name = clean_str(name)
        clean_ip = clean_str(ip)
        cfg = camera_defaults.get(clean_name, {"exposure": 10000, "frame_rate": 3, "reverse_y": False})
        
        device = {
            "name": clean_name,
            "device": "devices.HiKDevice",
            "params": clean_ip,
            "config": {
                "ExposureTime": cfg['exposure'],
                "AcquisitionFrameRate": cfg['frame_rate']
            }
        }
        if cfg.get('reverse_y'):
            device['config']['ReverseY'] = True
        devices.append(device)
    
    # 使用yaml库序列化，确保格式正确
    yaml_content = "## devices.yml - Auto generated by Device Agent\n\n"
    yaml_content += yaml.dump(devices, default_flow_style=False, allow_unicode=True, sort_keys=False)
    
    # 验证生成的YAML是否有效
    try:
        yaml.safe_load(yaml_content)
        logger.info("YAML验证通过")
    except yaml.YAMLError as e:
        logger.error(f"生成的YAML无效: {e}")
        raise ValueError(f"生成的YAML无效: {e}")
    
    # 写入文件
    with open(output_path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(yaml_content)
    
    logger.info(f"devices.yml 已生成: {output_path}")

def patch_settings_py(file_path, plc_config):
    """修改settings.py中的SOCKET_CONFIG - 使用安全的方式"""
    import re
    
    # 读取文件
    with open(file_path, 'r', encoding='utf-8') as f:
        content = f.read()
    
    # 构建新的 SOCKET_CONFIG（使用列表拼接避免编码问题）
    new_lines = [
        'SOCKET_CONFIG = {',
        '    "reverse": {',
        f'        "HOST": "{plc_config["host"]}",',
        f'        "PORT": {plc_config["port"]},',
        '    },',
        '}'
    ]
    new_socket_config = "\n".join(new_lines)
    
    # 正则替换 SOCKET_CONFIG (匹配多行)
    pattern = r'SOCKET_CONFIG\s*=\s*\{[^}]*"reverse"[^}]*\}[^}]*\}'
    if not re.search(pattern, content, flags=re.DOTALL):
        logger.info(f"settings.py 未发现旧版 SOCKET_CONFIG 结构，跳过: {file_path}")
        return False
    content = re.sub(pattern, new_socket_config, content, flags=re.DOTALL)
    
    # 写入文件
    with open(file_path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(content)
    
    logger.info(f"settings.py 已修改: {file_path}")
    return True

def patch_socket_yml(file_path, plc_config):
    """修改 config/socket.yml 中的 reverse 配置"""
    import yaml

    config = {}
    if os.path.exists(file_path):
        with open(file_path, 'r', encoding='utf-8') as f:
            config = yaml.safe_load(f) or {}
        if not isinstance(config, dict):
            raise ValueError(f"socket.yml 格式无效: {file_path}")

    reverse_config = config.get('reverse')
    if reverse_config is None or not isinstance(reverse_config, dict):
        reverse_config = {}
        config['reverse'] = reverse_config

    reverse_config['HOST'] = str(plc_config["host"])
    reverse_config['PORT'] = int(plc_config["port"])

    with open(file_path, 'w', encoding='utf-8', newline='\n') as f:
        yaml.safe_dump(config, f, allow_unicode=True, sort_keys=False)

    logger.info(f"socket.yml 已修改: {file_path}")
    return True

def patch_plc_config(code_path, plc_config):
    """优先修改新版 socket.yml，兼容旧版 settings.py"""
    socket_yml_path = f"{code_path}/config/socket.yml"
    settings_path = f"{code_path}/server/server/settings.py"

    updated = False

    if os.path.exists(socket_yml_path):
        patch_socket_yml(socket_yml_path, plc_config)
        updated = True

    if os.path.exists(settings_path):
        updated = patch_settings_py(settings_path, plc_config) or updated

    if not updated:
        raise FileNotFoundError("未找到可更新的 PLC Socket 配置文件")

def patch_vite_config(file_path, backend_config):
    """修改vite.config.ts中的proxy target - 使用安全的方式"""
    import re
    
    # 读取文件
    with open(file_path, 'r', encoding='utf-8') as f:
        content = f.read()
    
    # 构建替换字符串
    host = str(backend_config["host"])
    port = int(backend_config["port"])
    replacement = f'target: "http://{host}:{port}"'
    
    # 替换 target 行
    pattern = r'target:\s*"http://[^"]*"'
    content = re.sub(pattern, replacement, content)
    
    # 写入文件
    with open(file_path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(content)
    
    logger.info(f"vite.config.ts 已修改: {file_path}")

def rollback_config(backup_path, code_path):
    """回滚配置"""
    import shutil
    
    files_to_restore = [
        ("devices.yml", f"{code_path}/config/devices.yml"),
        ("socket.yml", f"{code_path}/config/socket.yml"),
        ("settings.py", f"{code_path}/server/server/settings.py"),
        ("vite.config.ts", f"{code_path}/frontend/vite.config.ts")
    ]
    
    for filename, dest_path in files_to_restore:
        backup_file = f"{backup_path}/{filename}"
        if os.path.exists(backup_file):
            shutil.copy2(backup_file, dest_path)
            logger.info(f"已恢复: {filename}")

def check_and_apply_config(device_id):
    """检查并应用待处理的配置"""
    try:
        resp = requests.get(
            f"{CLOUD_SERVER}/devices/{device_id}/pending_config/",
            timeout=10
        )
        
        if resp.status_code == 200:
            pending_config = resp.json()
            if pending_config.get('has_pending'):
                logger.info("检测到待应用的配置...")
                config_id = pending_config['config_id']
                config_data = pending_config['config_data']
                
                # 应用配置
                result = apply_middleware_config(config_id, config_data)
                
                # 上报应用结果
                requests.post(
                    f"{CLOUD_SERVER}/devices/{device_id}/config_result/",
                    json={
                        'config_id': config_id,
                        'success': result['success'],
                        'error': result.get('error', '')
                    },
                    timeout=10
                )
                
                if result['success']:
                    logger.info("✅ 配置应用成功并已上报")
                else:
                    logger.error(f"❌ 配置应用失败: {result.get('error')}")
    except Exception as e:
        logger.warning(f"检查配置时出错: {e}")

# ==================== 日志管理功能 ====================
MAX_LOG_LINES = 2000
MAX_LOG_TEXT_BYTES = 512 * 1024
MAX_LOG_SCAN_BYTES = 16 * 1024 * 1024
MAX_LOG_ARCHIVE_BYTES = 16 * 1024 * 1024
LOG_SCAN_SECONDS = 5
JOURNAL_TIMEOUT_SECONDS = 15
JOURNAL_PRIORITIES = {'DEBUG': 7, 'INFO': 6, 'WARNING': 4, 'ERROR': 3, 'CRITICAL': 2}


def _log_date(value):
    """Validate a calendar date before using it as a path component."""
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise ValueError('date must use YYYY-MM-DD')
    datetime.strptime(value, '%Y-%m-%d')
    return value


def _log_path(date, filename=None):
    """Resolve both directory and file symlinks within the configured log root."""
    root = Path(MIDDLEWARE_LOG_DIR).resolve()
    directory = (root / _log_date(date)).resolve()
    try:
        directory.relative_to(root)
    except ValueError:
        raise ValueError('Log date directory escapes the log root') from None
    if filename is None:
        return directory
    if (not isinstance(filename, str) or not filename or filename in ('.', '..')
            or any(c in filename for c in '/\\:\x00')):
        raise ValueError('file must be a basename without paths')
    path = (directory / filename).resolve()
    try:
        path.relative_to(directory)
    except ValueError:
        raise ValueError('Log file escapes the date directory') from None
    return path


def _log_budget():
    return {'deadline': time.monotonic() + LOG_SCAN_SECONDS,
            'remaining': MAX_LOG_SCAN_BYTES, 'entries': 4096,
            'names': MAX_LOG_TEXT_BYTES, 'truncated': False}


def _log_entries(directory, budget):
    """Bound directory enumeration across the entire task, including sorting."""
    entries = []
    with os.scandir(directory) as iterator:
        for entry in iterator:
            budget['entries'] -= 1
            budget['names'] -= len(entry.name.encode('utf-8'))
            if (budget['entries'] < 0 or budget['names'] < 0
                    or time.monotonic() >= budget['deadline']):
                raise ValueError('Log directory scan limit reached; select a narrower date')
            entries.append(entry.name)
    return sorted(entries)


def _log_dates(budget):
    dates = []
    for name in _log_entries(MIDDLEWARE_LOG_DIR, budget):
        if time.monotonic() >= budget['deadline']:
            raise ValueError('Log directory scan timed out; select a narrower date')
        try:
            directory = _log_path(name)
        except ValueError:
            continue
        if directory.is_dir():
            dates.append(name)
    return dates


def _log_files(date, budget):
    files = []
    for name in _log_entries(_log_path(date), budget):
        if time.monotonic() >= budget['deadline']:
            raise ValueError('Log directory scan timed out; select a narrower date')
        try:
            path = _log_path(date, name)
        except ValueError:
            continue
        if path.is_file():
            files.append(name)
    return files


def _open_log(path):
    # O_NONBLOCK prevents a replaced FIFO from blocking; only regular files are read.
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Only regular log files can be read')
        return os.fdopen(fd, 'rb')
    except Exception:
        os.close(fd)
        raise


def _log_lines(handle, budget):
    """Yield bounded physical lines, discarding oversized line suffixes safely."""
    while budget['remaining'] > 0 and time.monotonic() < budget['deadline']:
        raw = handle.readline(min(MAX_LOG_TEXT_BYTES, budget['remaining']))
        if not raw:
            return
        budget['remaining'] -= len(raw)
        # A single huge line must not become many apparent log entries.
        if not raw.endswith(b'\n') and len(raw) == MAX_LOG_TEXT_BYTES:
            budget['truncated'] = True
            while budget['remaining'] > 0 and time.monotonic() < budget['deadline']:
                suffix = handle.readline(min(65536, budget['remaining']))
                budget['remaining'] -= len(suffix)
                if not suffix or suffix.endswith(b'\n'):
                    break
        yield raw.decode('utf-8', errors='ignore')
    budget['truncated'] = True


def _log_line_limit(value, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError('lines must be a positive integer')
    if value == 0:
        if not allow_zero:
            raise ValueError('lines must be a positive integer')
        return MAX_LOG_LINES
    return min(value, MAX_LOG_LINES)


def _journal_time(value):
    """Accept ISO datetimes only, never journalctl's relative/epoch expressions."""
    pattern = r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})?'
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError('start_time/end_time must be ISO datetimes with seconds')
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)


def _bounded_log_process(args, deadline):
    """Drain both pipes incrementally; kill and reap on deadline or byte limit."""
    output = {'stdout': bytearray(), 'stderr': bytearray()}
    truncated = False
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               stdin=subprocess.DEVNULL, shell=False, bufsize=0,
                               env={**os.environ, 'LC_ALL': 'C', 'SYSTEMD_COLORS': '0'})
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, 'stdout')
            selector.register(process.stderr, selectors.EVENT_READ, 'stderr')
            remaining = MAX_LOG_TEXT_BYTES
            while selector.get_map():
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise subprocess.TimeoutExpired(args, JOURNAL_TIMEOUT_SECONDS)
                for key, _ in selector.select(timeout):
                    chunk = os.read(key.fileobj.fileno(), min(8192, remaining + 1))
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output[key.data].extend(chunk[:remaining])
                    remaining -= min(len(chunk), remaining)
                    if remaining == 0:
                        truncated = True
                        break
                if truncated:
                    break
        if truncated:
            process.kill()
        process.wait(timeout=max(0.001, deadline - time.monotonic()))
        return (bytes(output['stdout']), bytes(output['stderr']),
                process.returncode, truncated)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=1)
        process.stdout.close()
        process.stderr.close()


def collect_journal_logs(params):
    """Collect a bounded recent journal window from a fixed source whitelist."""
    try:
        allowed = {'source', 'start_time', 'end_time', 'lines', 'level', 'keyword'}
        if not isinstance(params, dict) or set(params) - allowed:
            raise ValueError('journal accepts source, start_time, end_time, lines, level, keyword only')
        source = params.get('source')
        frpc_unit = FRP_SERVICE_NAME[:-8] if FRP_SERVICE_NAME.endswith('.service') else FRP_SERVICE_NAME
        units = {'agent': 'device-agent.service', 'frpc': f'{frpc_unit}.service',
                 'docker': 'docker.service', 'system': None}
        if not isinstance(source, str) or source not in units:
            raise ValueError('source must be agent, frpc, docker or system')
        lines = _log_line_limit(params.get('lines', 500))
        level = params.get('level')
        if level == '':
            level = None  # The platform serializer accepts blank as "all levels".
        if level is not None and (not isinstance(level, str) or level not in JOURNAL_PRIORITIES):
            raise ValueError('level must be DEBUG, INFO, WARNING, ERROR or CRITICAL')
        keyword = params.get('keyword', '')
        if not isinstance(keyword, str) or len(keyword) > 1024:
            raise ValueError('keyword must be a string of at most 1024 characters')
        start = _journal_time(params['start_time']) if params.get('start_time') is not None else None
        end = _journal_time(params['end_time']) if params.get('end_time') is not None else None
        if start and end and start > end:
            raise ValueError('start_time must not be after end_time')
        # Keep diagnostics enabled: --quiet hides unavailable-journal warnings.
        args = ['journalctl', '--no-pager', '--output=short-iso',
                '--reverse', f'--lines={lines}']
        unit = units[source]
        if unit:
            args.append(f'--unit={unit}')
        for flag, value in (('since', start), ('until', end)):
            if value:
                timestamp = value.replace(tzinfo=None).isoformat(sep=' ', timespec='microseconds')
                args.append(f'--{flag}={timestamp} UTC')
        if level:
            priority = JOURNAL_PRIORITIES[level]
            args.append(f'--priority={priority}..{priority}')
        deadline = time.monotonic() + JOURNAL_TIMEOUT_SECONDS
        if unit:
            state, error, code, clipped = _bounded_log_process(
                ['systemctl', 'show', '--property=LoadState', '--value', unit], deadline)
            if state.strip() == b'not-found':
                return {'error': f'Service {unit} is absent; install/check the service on this device'}
            if code or clipped or state.strip() not in (b'loaded', b'masked', b'error', b'bad-setting', b'merged'):
                return {'error': 'Service lookup unavailable; check systemd and service permissions on the host'}
        raw, diagnostic, code, truncated = _bounded_log_process(args, deadline)
        diagnostic = diagnostic.decode('utf-8', errors='replace')
        if any(word in diagnostic.lower() for word in (
                'permission denied', 'insufficient permissions', 'access denied',
                'not seeing messages from')):
            return {'error': 'Journal permission denied; grant the Agent journal access (root or systemd-journal group)'}
        if 'no journal files' in diagnostic.lower():
            return {'error': 'Journal unavailable; check systemd-journald and journal storage on the host'}
        if code and not truncated:
            return {'error': f'journalctl failed; check journal access/storage: {diagnostic[:1000].strip()}'}
        # --reverse keeps the newest data if the byte cap is reached. Return chronological order.
        text = raw.decode('utf-8', errors='ignore')
        window = [line for line in text.splitlines() if not line.startswith('-- ')]
        truncated = truncated or len(window) > lines
        window = window[:lines]
        if keyword:
            window = [line for line in window if keyword in line]
        window.reverse()
        content = '\n'.join(window)
        return {'content': content, 'returned_lines': len(window),
                'truncated': truncated, 'source': source,
                'collected_at': datetime.now(timezone.utc).isoformat()}
    except subprocess.TimeoutExpired:
        return {'error': 'Journal collection timed out after 15 seconds; narrow the time range or line count'}
    except FileNotFoundError as exc:
        return {'error': f'Journal unavailable ({exc.filename or "journalctl/systemctl"} missing); use a Linux systemd host'}
    except PermissionError:
        return {'error': 'Journal permission denied; check journalctl/systemctl executable and journal access'}
    except (ValueError, OSError) as exc:
        return {'error': str(exc)}


def list_log_files(params):
    """
    列出日志文件
    params: {"date": "2025-12-10"}  # date可选
    返回: {"dates": [...], "files": {"2025-12-10": [...]}}
    """
    try:
        budget = _log_budget()
        log_dir = Path(MIDDLEWARE_LOG_DIR)
        if not log_dir.exists():
            return {"error": f"Log directory not found: {MIDDLEWARE_LOG_DIR}"}
        
        target_date = params.get('date')
        
        if target_date is not None:
            # 列出指定日期的文件
            date_dir = _log_path(target_date)
            if not date_dir.exists():
                return {"dates": [], "files": {}}
            
            files = _log_files(target_date, budget)
            return {
                "dates": [target_date],
                "files": {target_date: files}
            }
        else:
            # 列出所有日期
            dates = list(reversed(_log_dates(budget)))
            files = {}
            for date in dates[:30]:  # 只返回最近30天
                files[date] = _log_files(date, budget)
            
            return {
                "dates": dates[:30],
                "files": files
            }
    except Exception as e:
        logger.error(f"Failed to list log files: {e}")
        return {"error": str(e)}

def read_log_file(params):
    """
    读取日志文件内容
    params: {"date": "2025-12-10", "file": "14h48m.log", "lines": 500, "tail": true}
    返回: {"content": "...", "total_lines": 1234}
    """
    try:
        date = params.get('date')
        file = params.get('file')
        lines = _log_line_limit(params.get('lines', 0), allow_zero=True)
        tail = params.get('tail', False)
        
        if not date or not file:
            return {"error": "Missing required parameters: date and file"}
        
        log_file = _log_path(date, file)
        if not log_file.exists():
            return {"error": f"Log file not found: {date}/{file}"}
        
        budget = _log_budget()
        selected_lines = deque()
        selected_bytes = 0
        total_lines = 0
        truncated = False
        with _open_log(log_file) as handle:
            size = os.fstat(handle.fileno()).st_size
            if tail and size > MAX_LOG_SCAN_BYTES:
                handle.seek(size - MAX_LOG_SCAN_BYTES)
                # Discard the first partial line in the bounded tail window.
                next(_log_lines(handle, budget), None)
                truncated = True
            for line in _log_lines(handle, budget):
                total_lines += 1
                length = len(line.encode('utf-8'))
                if tail:
                    selected_lines.append(line)
                    selected_bytes += length
                    while len(selected_lines) > lines or selected_bytes > MAX_LOG_TEXT_BYTES:
                        selected_bytes -= len(selected_lines.popleft().encode('utf-8'))
                        truncated = True
                elif not truncated and len(selected_lines) < lines and selected_bytes + length <= MAX_LOG_TEXT_BYTES:
                    selected_lines.append(line)
                    selected_bytes += length
                else:
                    truncated = True
        content = ''.join(selected_lines)
        
        return {
            "content": content,
            "total_lines": total_lines,
            "returned_lines": len(selected_lines),
            "truncated": truncated or budget['truncated'],
            "total_lines_exact": not budget['truncated'] and not (tail and size > MAX_LOG_SCAN_BYTES)
        }
    except Exception as e:
        logger.error(f"Failed to read log file: {e}")
        return {"error": str(e)}

def search_logs(params):
    """
    搜索日志内容
    params: {
        "keyword": "ERROR",
        "start_date": "2025-12-01",
        "end_date": "2025-12-10",
        "level": "ERROR",
        "case_sensitive": false
    }
    返回: {"matches": [...], "total_matches": 123}
    """
    try:
        keyword = params.get('keyword')
        start_date = params.get('start_date')
        end_date = params.get('end_date')
        level = params.get('level')
        if level == '':
            level = None
        case_sensitive = params.get('case_sensitive', False)
        
        if not keyword:
            return {"error": "Missing required parameter: keyword"}
        if not isinstance(keyword, str) or len(keyword) > 1024:
            raise ValueError('keyword must be a string of at most 1024 characters')
        if level is not None and (not isinstance(level, str) or level not in JOURNAL_PRIORITIES):
            raise ValueError('level must be DEBUG, INFO, WARNING, ERROR or CRITICAL')
        if start_date is not None:
            _log_date(start_date)
        if end_date is not None:
            _log_date(end_date)
        if start_date and end_date and start_date > end_date:
            raise ValueError('start_date must not be after end_date')
        budget = _log_budget()
        
        log_dir = Path(MIDDLEWARE_LOG_DIR)
        if not log_dir.exists():
            return {"error": f"Log directory not found: {MIDDLEWARE_LOG_DIR}"}
        
        # 确定搜索日期范围
        all_dates = _log_dates(budget)
        if start_date:
            all_dates = [d for d in all_dates if d >= start_date]
        if end_date:
            all_dates = [d for d in all_dates if d <= end_date]
        
        matches = []
        total_matches = 0
        returned_bytes = 0
        
        # 搜索关键词（支持大小写）
        search_keyword = keyword if case_sensitive else keyword.lower()
        
        for date in all_dates[-7:]:  # 只搜索最近7天，避免耗时过长
            for name in _log_files(date, budget):
                log_file = _log_path(date, name)
                with _open_log(log_file) as f:
                    for line_num, line in enumerate(_log_lines(f, budget), 1):
                        if level and f'[{level}]' not in line:
                            continue
                        search_line = line if case_sensitive else line.lower()
                        if search_keyword in search_line:
                            total_matches += 1
                            length = len(line.encode('utf-8'))
                            if len(matches) < 500 and returned_bytes + length <= MAX_LOG_TEXT_BYTES:
                                matches.append({
                                    "date": date,
                                    "file": name,
                                    "line_num": line_num,
                                    "content": line.strip()
                                })
                                returned_bytes += length
                            else:
                                budget['truncated'] = True
                                break
                if budget['truncated']:
                    break
            if budget['truncated']:
                break
        
        return {
            "matches": matches,
            "total_matches": total_matches,
            "returned_matches": len(matches),
            "truncated": budget['truncated']
        }
    except Exception as e:
        logger.error(f"Failed to search logs: {e}")
        return {"error": str(e)}

def download_log_files(params):
    """
    打包下载多个日志文件
    params: {"date": "2025-12-10", "files": ["14h48m.log", "15h20m.log"]}
    返回: {"content": "base64编码的zip文件", "filename": "logs_2025-12-10.zip"}
    """
    import zipfile
    import base64
    from io import BytesIO
    
    try:
        date = params.get('date')
        files = params.get('files', [])
        
        if not date or not files:
            return {"error": "Missing required parameters: date and files"}
        if not isinstance(files, list) or len(files) > 100:
            raise ValueError('files must be a list of at most 100 basenames')
        
        log_dir = _log_path(date)
        if not log_dir.exists():
            return {"error": f"Log directory not found: {date}"}
        
        budget = _log_budget()
        paths = [(name, _log_path(date, name)) for name in dict.fromkeys(files)]
        total_size = 0
        for _, path in paths:
            if time.monotonic() >= budget['deadline']:
                raise ValueError('Log download scan timed out; select fewer/smaller files')
            if path.exists():
                total_size += path.stat().st_size
            if total_size > MAX_LOG_ARCHIVE_BYTES:
                raise ValueError('Log download exceeds 16 MiB; select fewer/smaller files')
        # Stream source files; bound raw data as well as compressed archive size.
        zip_buffer = BytesIO()
        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            for file_name, file_path in paths:
                if file_path.exists():
                    with _open_log(file_path) as source, zip_file.open(file_name, 'w') as target:
                        while True:
                            if time.monotonic() >= budget['deadline']:
                                raise ValueError('Log download scan timed out; select fewer/smaller files')
                            chunk = source.read(min(65536, budget['remaining'] + 1))
                            if not chunk:
                                break
                            budget['remaining'] -= len(chunk)
                            if budget['remaining'] < 0:
                                raise ValueError('Log download exceeds 16 MiB; select fewer/smaller files')
                            target.write(chunk)
                            if zip_buffer.tell() > MAX_LOG_ARCHIVE_BYTES:
                                raise ValueError('Log archive exceeds 16 MiB; select fewer/smaller files')
        if zip_buffer.tell() > MAX_LOG_ARCHIVE_BYTES:
            raise ValueError('Log archive exceeds 16 MiB; select fewer/smaller files')
        
        # 转为base64
        zip_buffer.seek(0)
        content_base64 = base64.b64encode(zip_buffer.read()).decode('utf-8')
        
        return {
            "content": content_base64,
            "filename": f"logs_{date}.zip",
            "size": len(zip_buffer.getvalue())
        }
    except Exception as e:
        logger.error(f"Failed to package log files: {e}")
        return {"error": str(e)}

def poll_and_execute_log_tasks():
    """轮询并执行日志任务"""
    device_id = get_device_id()
    
    try:
        # 轮询待执行的日志任务
        resp = requests.get(
            f"{CLOUD_SERVER}/devices/{device_id}/pending_log_tasks/",
            params={'limit': 1},
            timeout=10
        )
        
        if resp.status_code != 200:
            return
        
        data = resp.json()
        tasks = data.get('tasks', [])
        
        if not tasks:
            return
        
        logger.info(f"收到 {len(tasks)} 个日志任务")
        
        # 执行每个任务
        for task in tasks:
            task_id = task['task_id']
            task_type = task['task_type']
            params = task['params']
            
            logger.info(f"执行日志任务 #{task_id}: {task_type}")
            
            try:
                # 根据任务类型执行
                if task_type == 'list':
                    result = list_log_files(params)
                elif task_type == 'read':
                    result = read_log_file(params)
                elif task_type == 'search':
                    result = search_logs(params)
                elif task_type == 'download':
                    result = download_log_files(params)
                elif task_type == 'journal':
                    result = collect_journal_logs(params)
                else:
                    result = {"error": f"Unknown task type: {task_type}"}
                
                # 判断是否成功
                if "error" in result:
                    task_status = "failed"
                    error_message = result["error"]
                    result = {}
                else:
                    task_status = "completed"
                    error_message = ""
                
                # 上报结果
                report_resp = requests.post(
                    f"{CLOUD_SERVER}/devices/{device_id}/report_log_task/",
                    json={
                        "task_id": task_id,
                        "status": task_status,
                        "result": result,
                        "error_message": error_message
                    },
                    timeout=30
                )
                
                if report_resp.status_code == 200:
                    logger.info(f"日志任务 #{task_id} 结果已上报: {task_status}")
                else:
                    logger.warning(f"上报任务结果失败: {report_resp.status_code}")
                    
            except Exception as e:
                logger.error(f"执行日志任务 #{task_id} 失败: {e}")
                # 上报失败
                try:
                    requests.post(
                        f"{CLOUD_SERVER}/devices/{device_id}/report_log_task/",
                        json={
                            "task_id": task_id,
                            "status": "failed",
                            "result": {},
                            "error_message": str(e)
                        },
                        timeout=10
                    )
                except:
                    pass
    
    except Exception as e:
        logger.debug(f"Failed to poll log tasks: {e}")

# ==================== 主循环 ====================
def main():
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s',
        handlers=[logging.FileHandler('/var/log/device-agent.log'), logging.StreamHandler()],
    )
    device_id = get_device_id()
    if os.path.lexists(os.path.join(SSH_MANAGEMENT_ROOT, 'enrollment.json')):
        try:
            from threading import Thread
            from ssh_management import SshManagement

            ssh_manager = SshManagement(device_id)
            Thread(
                target=ssh_manager.run_poll_loop, args=(logger,), daemon=True, name='device-ssh-management',
            ).start()
        except (ImportError, OSError, ValueError) as exc:
            logger.warning("SSH 管理未启动 (%s)，原有设备功能保持运行", type(exc).__name__)
    logger.info("=" * 60)
    logger.info(f"Device Agent 启动")
    logger.info(f"设备ID: {device_id}")
    logger.info(f"Agent版本: {AGENT_VERSION}")
    logger.info(f"项目版本: {get_current_version()}")
    logger.info(f"云端服务器: {CLOUD_SERVER}")
    logger.info(f"心跳间隔: {HEARTBEAT_INTERVAL}秒")
    logger.info(f"任务轮询间隔: {TASK_POLL_INTERVAL}秒")
    logger.info(f"日志上传间隔: {LOG_UPLOAD_INTERVAL}秒")
    logger.info(f"更新检查间隔: {UPDATE_CHECK_INTERVAL}秒")
    logger.info("=" * 60)
    
    last_heartbeat = 0
    last_task_poll = 0
    last_log_upload = 0
    last_update_check = 0
    last_config_check = 0
    last_log_task_poll = 0
    next_frp_recovery = 0.0
    
    while True:
        try:
            current_time = time.time()
            
            # 定时发送心跳
            if current_time - last_heartbeat >= HEARTBEAT_INTERVAL:
                logger.debug("发送心跳...")
                command = send_heartbeat()
                last_heartbeat = current_time
                
                # 处理心跳返回的命令
                cmd_type = command.get("command")
                if cmd_type == "update":
                    task_id = command.get("task_id")
                    version = command.get("version")
                    logger.info(f"收到更新命令: 版本 {version}")
                    execute_update(task_id, version)
                elif cmd_type == "update_agent":
                    # 收到服务器推送的 Agent 更新命令
                    logger.info("收到 Agent 更新命令")
                    apply_agent_update()
                
                # 🔥 处理 FRP 配置更新
                if command.get("frp_update_required") and current_time >= next_frp_recovery:
                    frp_config = command.get("frp_config")
                    if frp_config:
                        logger.info("检测到 FRP 配置更新，开始应用...")
                        success, error = apply_frp_config(frp_config)
                        if success:
                            logger.info("FRP 配置更新成功")
                            report_frp_status("connected")
                        else:
                            next_frp_recovery = time.time() + 30
                            logger.error(f"FRP 配置更新失败: {error}")
                            report_frp_status("error", error)
                elif command.get("frp_disable_required"):
                    next_frp_recovery = 0.0
                    logger.info("检测到 FRP 停用指令，开始关闭本地 frpc...")
                    success, error = disable_frp()
                    if success:
                        report_frp_status("disconnected")
                    else:
                        logger.error(f"停用 FRP 失败: {error}")
                        report_frp_status("error", error)
            
            # 定时轮询部署任务
            if current_time - last_task_poll >= TASK_POLL_INTERVAL:
                logger.debug("轮询部署任务...")
                
                # 轮询Docker镜像部署任务
                tasks = poll_deployment_tasks()
                for task in tasks:
                    logger.info(f"发现待执行的部署任务: #{task['id']}")
                    execute_deployment(task)
                
                # 轮询项目部署任务
                project_deployments = poll_project_deployments()
                for deployment in project_deployments:
                    logger.info(f"发现待执行的项目部署: #{deployment['id']}")
                    execute_project_deployment(deployment)
                
                last_task_poll = current_time
            
            # 定时检查待应用的配置
            if current_time - last_config_check >= CONFIG_CHECK_INTERVAL:
                logger.debug("检查待应用的配置...")
                check_and_apply_config(device_id)
                last_config_check = current_time
            
            # 定时轮询日志任务
            if current_time - last_log_task_poll >= LOG_TASK_POLL_INTERVAL:
                logger.debug("轮询日志任务...")
                poll_and_execute_log_tasks()
                last_log_task_poll = current_time
            
            # 定时上传容器日志
            if current_time - last_log_upload >= LOG_UPLOAD_INTERVAL:
                logger.debug("上传容器日志...")
                upload_container_logs("middleware")
                last_log_upload = current_time
            
            # 定时检查 Agent 更新（每小时）
            if not BUNDLED_AGENT and current_time - last_update_check >= UPDATE_CHECK_INTERVAL:
                logger.debug("检查 Agent 更新...")
                new_version = check_agent_update()
                if new_version:
                    apply_agent_update()
                last_update_check = current_time
            
            # 短暂休眠，避免CPU占用过高
            time.sleep(1)
            
        except KeyboardInterrupt:
            logger.info("收到中断信号，停止Device Agent")
            break
        except Exception as e:
            logger.error(f"主循环错误: {e}", exc_info=True)
            time.sleep(10)  # 发生错误后等待10秒再继续

if __name__ == "__main__":
    main()


