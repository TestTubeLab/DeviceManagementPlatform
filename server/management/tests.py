import json
import os
import tempfile
import time
import subprocess
import sys
from threading import Thread
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import BaseRequestHandler, ThreadingTCPServer
from datetime import timedelta
from subprocess import CompletedProcess, TimeoutExpired
from pathlib import Path
from unittest.mock import patch
from django.utils import timezone

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from .models import CodePackage, Device, FrpServerConfig, Project, ProjectConfig, ProjectDeployment
from .views import build_device_id_from_fingerprint
from .frp_health import CHECK_INTERVAL, PROBE_SCRIPT, RECOVERY_KEY, RUNTIME_KEY, check_frp_health, display_health, probe_tunnels


class FrpHealthTests(APITestCase):
    """用实际心跳、配置和序列化入口验证旧 Agent 的隧道恢复兼容性。"""

    def setUp(self) -> None:
        self.now = time.time()
        self.frp = FrpServerConfig.objects.create(server_addr='192.0.2.1', server_port=80,
            token='synthetic-fixture', port_pool_start=11258, port_pool_end=11648, config_version=16)
        self.device = Device.objects.create(device_id='DEV-health-test', status='online',
            last_heartbeat=timezone.now(), service_status='healthy', container_status='running',
            frp_enabled=True, frp_ssh_port=11258, frp_web_port=11259,
            config={'agent_version': '1.7.4', 'frp_config_version': 16, 'site_setting': 'preserved'})
        self.admin = get_user_model().objects.create_user(username='health-admin', password='synthetic-only', is_staff=True)
        self.user = get_user_model().objects.create_user(username='health-user', password='synthetic-only')
        server = patch('management.views.get_frps_service_snapshot', return_value={'running': True})
        self.server = server.start()
        self.addCleanup(server.stop)
        probe = patch('management.frp_health.probe_tunnels', return_value={
            'state': 'disconnected', 'ssh_reachable': False, 'web_reachable': False, 'error': '双通道不可达'})
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        clock = patch('management.frp_health.time.time', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.update_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.update_dir.cleanup)
        directory = patch.dict(os.environ, {'DMP_UPDATE_DIR': self.update_dir.name})
        directory.start()
        self.addCleanup(directory.stop)
        (Path(self.update_dir.name) / 'frp-firewall-status.json').write_text(json.dumps({
            'controller_version': 1, 'heartbeat_at': self.now, 'state': 'applied',
            'requested_revision': 1, 'applied_revision': 1,
        }))

    def check(self, seconds: int = 31) -> bool:
        """推进探测时间，避免等待或实际操作现场服务。"""
        value = check_frp_health(self.device, self.frp)
        self.now += seconds
        return value

    def enable_recovery(self) -> None:
        """仅对当前合成设备开启自动恢复。"""
        self.device.config[RECOVERY_KEY] = True
        self.device.save(update_fields=['config'])

    def test_three_failures_request_same_configuration_through_real_heartbeat(self) -> None:
        """复现心跳和本机健康正常但隧道失效，不升级 Agent、不改版本或端口。"""
        self.enable_recovery()
        responses = []
        for _ in range(3):
            response = self.client.post(f'/api/devices/{self.device.device_id}/heartbeat/', {
                'agent_version': '1.7.4', 'frp_config_version': 16,
                'container_status': 'running', 'service_status': 'healthy',
            }, format='json')
            self.assertEqual(response.status_code, 200)
            responses.append(response.data)
            self.now += CHECK_INTERVAL + 1
            # 防火墙控制器的合成心跳同步推进，不把控制器过期混入本用例。
            path = Path(self.update_dir.name) / 'frp-firewall-status.json'
            data = json.loads(path.read_text()); data['heartbeat_at'] = self.now
            path.write_text(json.dumps(data))
        self.assertNotIn('frp_update_required', responses[0])
        self.assertNotIn('frp_update_required', responses[1])
        self.assertTrue(responses[2]['frp_update_required'])
        self.assertEqual(responses[2]['command'], 'none')
        self.assertEqual(responses[2]['frp_config']['config_version'], 16)
        self.assertEqual(responses[2]['frp_config']['tunnels']['ssh']['remote_port'], 11258)
        self.frp.refresh_from_db(); self.assertEqual(self.frp.config_version, 16)
        self.device.refresh_from_db(); self.assertEqual(self.device.config['site_setting'], 'preserved')

    def test_default_does_not_restart_other_devices(self) -> None:
        self.assertEqual([self.check() for _ in range(5)], [False] * 5)

    def test_rate_limit_and_recovery_reset(self) -> None:
        self.enable_recovery()
        calls = [self.check() for _ in range(20)]
        self.assertEqual(sum(calls), 3)
        self.probe.return_value = {'state': 'connected', 'ssh_reachable': True, 'web_reachable': True, 'error': ''}
        self.check(); self.device.refresh_from_db()
        runtime = self.device.config[RUNTIME_KEY]
        self.assertEqual(runtime['attempts'], [])
        self.assertEqual(runtime['failures'], 0)

    def test_same_interval_and_overlapping_checks_do_not_duplicate_probe(self) -> None:
        self.enable_recovery()
        original = self.probe.side_effect
        nested = []
        def concurrent_probe(device: Device) -> dict:
            nested.append(check_frp_health(Device.objects.get(pk=device.pk), self.frp))
            return {'state': 'disconnected', 'ssh_reachable': False, 'web_reachable': False, 'error': ''}
        self.probe.side_effect = concurrent_probe
        self.assertFalse(check_frp_health(self.device, self.frp))
        self.assertFalse(check_frp_health(self.device, self.frp))
        self.assertEqual(nested, [False])
        self.assertEqual(self.probe.call_count, 1)
        self.probe.side_effect = original

    def test_disable_during_probe_cannot_restart_or_keep_old_snapshot(self) -> None:
        self.enable_recovery()
        def disable(device: Device) -> dict:
            Device.objects.filter(pk=device.pk).update(frp_enabled=False)
            return {'state': 'disconnected', 'ssh_reachable': False, 'web_reachable': False, 'error': ''}
        self.probe.side_effect = disable
        self.assertFalse(self.check())
        self.device.refresh_from_db()
        self.assertEqual(display_health(self.device)['state'], 'disabled')

    def test_disabled_offline_and_stopped_server_do_not_restart(self) -> None:
        self.enable_recovery()
        for field, value in [('frp_enabled', False), ('last_heartbeat', timezone.now() - timedelta(minutes=5))]:
            with self.subTest(field=field):
                old = getattr(self.device, field)
                setattr(self.device, field, value); self.device.save()
                self.assertFalse(self.check())
                setattr(self.device, field, old); self.device.save()
        self.server.return_value = {'running': False}
        self.assertFalse(self.check())
        self.device.refresh_from_db()
        self.assertEqual(display_health(self.device)['state'], 'unknown')
        self.probe.assert_not_called()

    def test_partial_failure_unknown_or_local_unhealthy_does_not_restart(self) -> None:
        self.enable_recovery()
        for result in [
            {'state': 'degraded', 'ssh_reachable': True, 'web_reachable': False, 'error': '网页服务异常'},
            {'state': 'unknown', 'error': '探测工具不可用'},
        ]:
            self.probe.return_value = result
            self.assertEqual([self.check() for _ in range(4)], [False] * 4)
        self.probe.return_value = {'state': 'disconnected', 'ssh_reachable': False, 'web_reachable': False, 'error': ''}
        self.device.refresh_from_db(); self.device.service_status = 'unhealthy'; self.device.save()
        self.assertEqual([self.check() for _ in range(4)], [False] * 4)

    def test_deployment_and_ssh_tasks_pause_recovery(self) -> None:
        self.enable_recovery()
        task = ProjectDeployment.objects.create(device=self.device, status='pulling_code', deployed_version='fixture')
        self.assertEqual([self.check() for _ in range(4)], [False] * 4)
        task.status = 'completed'; task.save()
        from .models import DeviceSshTask
        ssh = DeviceSshTask.objects.create(device=self.device, task_id='fixture', task_type='activate', expires_at=timezone.now()+timedelta(minutes=5))
        self.assertFalse(self.check())
        ssh.status = 'completed'; ssh.save()
        self.assertTrue(self.check())

    def test_agent_report_cannot_overwrite_verified_runtime(self) -> None:
        self.check()
        self.device.refresh_from_db(); original = self.device.config[RUNTIME_KEY]
        response = self.client.post(f'/api/devices/{self.device.device_id}/report_frp_status/', {'status': 'connected'})
        self.assertEqual(response.status_code, 200)
        self.device.refresh_from_db()
        self.assertEqual(self.device.config[RUNTIME_KEY], original)
        self.assertEqual(display_health(self.device)['state'], 'disconnected')

    def test_snapshot_expiry_serialization_and_stats_never_use_old_green(self) -> None:
        self.probe.return_value = {'state': 'connected', 'ssh_reachable': True, 'web_reachable': True, 'error': ''}
        self.check(); self.device.refresh_from_db()
        from .serializers import DeviceSerializer, FrpDeviceSerializer, FrpServerConfigSerializer
        self.assertEqual(DeviceSerializer(self.device).data['frp_health']['state'], 'connected')
        self.now += 91
        self.assertEqual(FrpDeviceSerializer(self.device).data['frp_health']['state'], 'unknown')
        self.assertEqual(FrpServerConfigSerializer(self.frp).data['connected_devices_count'], 0)
        self.assertNotIn(RUNTIME_KEY, DeviceSerializer(self.device).data['config'])

    def test_config_permissions_runtime_protection_and_other_values_preserved(self) -> None:
        self.check()
        self.client.force_authenticate(self.user)
        url = f'/api/devices/{self.device.device_id}/'
        denied = self.client.patch(url, {'config': {RECOVERY_KEY: True}}, format='json')
        self.assertEqual(denied.status_code, 403)
        self.client.force_authenticate(self.admin)
        self.device.refresh_from_db(); values = dict(self.device.config); values.pop(RUNTIME_KEY)
        values[RECOVERY_KEY] = True
        response = self.client.patch(url, {'config': values}, format='json')
        self.assertEqual(response.status_code, 200)
        self.device.refresh_from_db()
        self.assertTrue(self.device.config[RECOVERY_KEY]); self.assertIn(RUNTIME_KEY, self.device.config)
        self.assertEqual(self.device.config['site_setting'], 'preserved')
        for invalid in [{RUNTIME_KEY: {}}, {RECOVERY_KEY: 'true'}]:
            self.assertEqual(self.client.patch(url, {'config': invalid}, format='json').status_code, 400)

    def test_probe_uses_fixed_local_target_and_classifies_tool_errors(self) -> None:
        # 在实际探测函数里只替换 Docker，不让单元测试访问公网或改现场。
        with patch('management.views.run_docker_command', return_value=CompletedProcess([], 0, '{"ssh_reachable":true,"web_reachable":false}')) as run:
            # probe_tunnels 名称在 setUp 被替换，调用原模块函数对象。
            output = probe_tunnels(self.device)
            self.assertEqual(output['state'], 'degraded')
            args = run.call_args.args[0]
            self.assertEqual(args[0], 'exec'); self.assertIn(PROBE_SCRIPT, args)
            self.assertNotIn('192.0.2.1', args[-1])
        with patch('management.views.run_docker_command', side_effect=TimeoutExpired('docker', 5)):
            self.assertEqual(probe_tunnels(self.device)['state'], 'unknown')

    def test_config_change_invalidates_old_success_without_network_on_get(self) -> None:
        self.probe.return_value = {'state': 'connected', 'ssh_reachable': True, 'web_reachable': True, 'error': ''}
        self.check(); self.device.refresh_from_db()
        self.device.health_check_url = 'http://localhost:8088/new-health'
        self.device.save(update_fields=['health_check_url'])
        self.assertEqual(display_health(self.device)['state'], 'unknown')
        count = self.probe.call_count
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(f'/api/devices/{self.device.device_id}/').status_code, 200)
        self.assertEqual(count, self.probe.call_count)

    def test_recovery_retry_spacing_and_rolling_window(self) -> None:
        self.enable_recovery()
        for _ in range(2): self.check()
        self.assertTrue(check_frp_health(self.device, self.frp))
        self.now += 31; self.assertFalse(check_frp_health(self.device, self.frp))
        self.now += 31; self.assertTrue(check_frp_health(self.device, self.frp))
        self.now += 90; self.assertFalse(check_frp_health(self.device, self.frp))
        self.now += 31; self.assertTrue(check_frp_health(self.device, self.frp))
        self.now += 301; self.assertFalse(check_frp_health(self.device, self.frp))
        self.now += 600; self.assertFalse(check_frp_health(self.device, self.frp))
        self.now += 31; self.assertFalse(check_frp_health(self.device, self.frp))
        self.now += 31; self.assertTrue(check_frp_health(self.device, self.frp))

    def test_update_command_has_priority_over_frp_recovery(self) -> None:
        self.enable_recovery()
        self.check(); self.check()
        self.device.refresh_from_db(); values = dict(self.device.config)
        values['pending_agent_update'] = True
        Device.objects.filter(pk=self.device.pk).update(config=values)
        response = self.client.post(f'/api/devices/{self.device.device_id}/heartbeat/', {
            'agent_version': '1.7.4', 'frp_config_version': 16,
            'container_status': 'running', 'service_status': 'healthy',
        }, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['command'], 'update_agent')
        self.assertNotIn('frp_update_required', response.data)

    def test_legacy_agent_version_and_download_contract_are_unchanged(self) -> None:
        """发布仍提供原 1.7.4，不凭平台升级触发设备 Agent 升级。"""
        from .views import AGENT_VERSION
        response = self.client.get('/api/agent/version/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'version': AGENT_VERSION, 'download_url': '/api/agent/download/'})
        self.assertEqual(AGENT_VERSION, '1.7.4')
        download = self.client.get(response.data['download_url'])
        self.assertEqual(download.status_code, 200)
        self.assertIn(b'AGENT_VERSION = "1.7.4"', download.content)

    def test_real_probe_script_checks_banner_and_refuses_redirect(self) -> None:
        """实际运行容器内同一探测代码；只监听本机临时端口，不连接现场。"""
        class SshHandler(BaseRequestHandler):
            def handle(self) -> None:
                self.request.sendall(b'SSH-2.0-isolated-test\r\n')
        paths = []
        redirect = [False]
        class HealthHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                paths.append(self.path)
                self.send_response(302 if redirect[0] else 200)
                if redirect[0]: self.send_header('Location', '/must-not-follow')
                self.end_headers()
            def log_message(self, *args) -> None:
                pass
        with ThreadingTCPServer(('127.0.0.1', 0), SshHandler) as ssh, ThreadingHTTPServer(('127.0.0.1', 0), HealthHandler) as web:
            for server in (ssh, web):
                Thread(target=server.serve_forever, daemon=True).start()
            payload = json.dumps({'ssh_port': ssh.server_address[1], 'web_port': web.server_address[1], 'path': '/health'})
            run = lambda: json.loads(subprocess.check_output([sys.executable, '-c', PROBE_SCRIPT, payload], timeout=5))
            try:
                self.assertEqual(run(), {'ssh_reachable': True, 'web_reachable': True})
                redirect[0] = True
                self.assertEqual(run(), {'ssh_reachable': True, 'web_reachable': False})
                self.assertEqual(paths, ['/health', '/health'])
            finally:
                ssh.shutdown(); web.shutdown()


class FrpManagementTests(APITestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username='tester', password='secret123')
        self.admin = user_model.objects.create_user(
            username='frp-admin', password='secret123', is_staff=True,
        )
        self.update_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.update_dir.cleanup)
        update_dir_patch = patch.dict(os.environ, {'DMP_UPDATE_DIR': self.update_dir.name})
        update_dir_patch.start()
        self.addCleanup(update_dir_patch.stop)
        self.frp_config = FrpServerConfig.objects.create(
            server_addr='212.64.81.95',
            server_port=80,
            token='198631',
            port_pool_start=4430,
            port_pool_end=4435,
            is_active=True,
            config_version=1,
            description='test',
        )
        (Path(self.update_dir.name) / 'frp-firewall-status.json').write_text(json.dumps({
            'controller_version': 1,
            'heartbeat_at': time.time(),
            'state': 'applied',
            'requested_revision': 1,
            'applied_revision': 1,
        }), encoding='utf-8')

    def test_fetch_frp_config_waits_for_firewall_policy_after_allocating_port(self):
        device = Device.objects.create(
            device_id='DEV-fetch',
            name='Fetch Device',
            ip_address='10.0.0.10',
            frp_enabled=True,
        )

        response = self.client.get(f'/api/devices/{device.device_id}/fetch_frp_config/')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['has_config'])

        device.refresh_from_db()
        self.assertEqual(device.frp_ssh_port, 4430)
        self.assertEqual(device.frp_web_port, 4431)
        self.frp_config.refresh_from_db()
        revision = self.frp_config.firewall_revision
        (Path(self.update_dir.name) / 'frp-firewall-status.json').write_text(json.dumps({
            'controller_version': 1,
            'heartbeat_at': time.time(),
            'state': 'applied',
            'requested_revision': revision,
            'applied_revision': revision,
        }), encoding='utf-8')

        response = self.client.get(f'/api/devices/{device.device_id}/fetch_frp_config/')
        self.assertTrue(response.data['has_config'])
        self.assertEqual(response.data['server_addr'], '212.64.81.95')
        self.assertEqual(response.data['server_port'], 80)
        self.assertEqual(response.data['config_version'], 2)
        self.assertEqual(response.data['tunnels']['ssh']['remote_port'], 4430)
        self.assertEqual(response.data['tunnels']['web']['local_port'], 8088)
        self.assertEqual(response.data['tunnels']['web']['remote_port'], 4431)

    def test_fetch_frp_config_returns_disable_required_for_disabled_device(self):
        device = Device.objects.create(
            device_id='DEV-disabled',
            name='Disabled Device',
            ip_address='10.0.0.11',
            frp_enabled=False,
            frp_ssh_port=4430,
            frp_web_port=4431,
        )

        response = self.client.get(f'/api/devices/{device.device_id}/fetch_frp_config/')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['has_config'])
        self.assertTrue(response.data['disable_required'])

    def test_set_frp_enabled_disable_reserves_port_and_marks_agent_update(self):
        self.client.force_authenticate(user=self.user)
        device = Device.objects.create(
            device_id='DEV-toggle',
            name='Toggle Device',
            ip_address='10.0.0.12',
            frp_enabled=True,
            frp_ssh_port=4430,
            frp_web_port=4431,
            config={'agent_version': '1.6.0'},
        )

        response = self.client.post(
            f'/api/devices/{device.device_id}/set_frp_enabled/',
            {'enabled': False},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['frp_enabled'])

        device.refresh_from_db()
        self.assertFalse(device.frp_enabled)
        self.assertEqual(device.frp_ssh_port, 4430)
        self.assertEqual(device.frp_web_port, 4431)
        self.assertIsNotNone(device.frp_stop_requested_at)
        self.assertTrue(device.config.get('pending_agent_update'))

    def test_disabled_device_keeps_its_port_when_another_device_is_enabled_first(self):
        self.client.force_authenticate(user=self.user)
        first = Device.objects.create(
            device_id='DEV-first', frp_enabled=True, frp_ssh_port=4430, frp_web_port=4431,
        )
        response = self.client.post(
            f'/api/devices/{first.device_id}/set_frp_enabled/', {'enabled': False}, format='json',
        )
        self.assertEqual(response.status_code, 200)

        second = Device.objects.create(device_id='DEV-second', frp_enabled=False)
        response = self.client.post(
            f'/api/devices/{second.device_id}/set_frp_enabled/', {'enabled': True}, format='json',
        )
        self.assertEqual(response.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.frp_ssh_port, first.frp_web_port), (4430, 4431))
        self.assertEqual((second.frp_ssh_port, second.frp_web_port), (4432, 4433))

        response = self.client.post(
            f'/api/devices/{first.device_id}/set_frp_enabled/', {'enabled': True}, format='json',
        )
        self.assertEqual(response.status_code, 200)
        first.refresh_from_db()
        self.assertEqual((first.frp_ssh_port, first.frp_web_port), (4430, 4431))

    def test_repeating_enable_does_not_change_separate_public_access_setting(self):
        self.client.force_authenticate(user=self.user)
        device = Device.objects.create(
            device_id='DEV-enable-idempotent', frp_enabled=True, frp_public_access=True,
            frp_ssh_port=4430, frp_web_port=4431,
        )
        response = self.client.post(
            f'/api/devices/{device.device_id}/set_frp_enabled/', {'enabled': True}, format='json',
        )
        self.assertEqual(response.status_code, 200)
        device.refresh_from_db()
        self.assertTrue(device.frp_public_access)

    def test_legacy_disabled_device_needs_a_new_stop_ack_before_port_reset(self):
        self.client.force_authenticate(user=self.admin)
        device = Device.objects.create(
            device_id='DEV-legacy-disabled', frp_enabled=False,
            frp_ssh_port=4430, frp_web_port=4431, frp_status='disconnected',
        )
        response = self.client.patch(
            f'/api/frp/{device.device_id}/ports/', {'ssh_port': 4432}, format='json',
        )
        self.assertEqual(response.status_code, 409)

    def test_public_access_is_admin_only_and_writes_per_device_policy(self):
        device = Device.objects.create(
            device_id='DEV-public', frp_enabled=True, frp_ssh_port=4430, frp_web_port=4431,
        )
        self.client.force_authenticate(user=self.user)
        response = self.client.patch(
            f'/api/frp/{device.device_id}/public-access/', {'enabled': True}, format='json',
        )
        self.assertEqual(response.status_code, 403)

        self.client.force_authenticate(user=self.admin)
        response = self.client.patch(
            f'/api/frp/{device.device_id}/public-access/', {'enabled': True}, format='json',
        )
        self.assertEqual(response.status_code, 202)
        device.refresh_from_db()
        self.assertTrue(device.frp_public_access)
        policy_path = Path(self.update_dir.name) / 'frp-firewall-policy.json'
        self.assertTrue(policy_path.exists(), response.data)
        policy = json.loads(policy_path.read_text())
        self.assertEqual(policy['devices'], [{
            'device_id': device.device_id,
            'ssh_port': 4430,
            'web_port': 4431,
            'public_access': True,
        }])

    def test_public_access_change_is_rejected_when_host_controller_is_unavailable(self):
        device = Device.objects.create(
            device_id='DEV-no-controller', frp_enabled=True, frp_ssh_port=4430, frp_web_port=4431,
        )
        (Path(self.update_dir.name) / 'frp-firewall-status.json').unlink()
        self.client.force_authenticate(user=self.admin)
        response = self.client.patch(
            f'/api/frp/{device.device_id}/public-access/', {'enabled': True}, format='json',
        )
        self.assertEqual(response.status_code, 503)
        device.refresh_from_db()
        self.assertFalse(device.frp_public_access)

    def test_disabling_public_access_persists_private_policy_even_if_controller_is_offline(self):
        device = Device.objects.create(
            device_id='DEV-close-access', frp_enabled=True, frp_ssh_port=4430, frp_web_port=4431,
            frp_public_access=True,
        )
        (Path(self.update_dir.name) / 'frp-firewall-status.json').unlink()
        self.client.force_authenticate(user=self.admin)
        response = self.client.patch(
            f'/api/frp/{device.device_id}/public-access/', {'enabled': False}, format='json',
        )
        self.assertEqual(response.status_code, 202)
        device.refresh_from_db()
        self.assertFalse(device.frp_public_access)
        policy = json.loads((Path(self.update_dir.name) / 'frp-firewall-policy.json').read_text())
        self.assertFalse(policy['devices'][0]['public_access'])

    def test_port_edit_requires_agent_confirmation_that_tunnel_stopped(self):
        self.client.force_authenticate(user=self.admin)
        device = Device.objects.create(
            device_id='DEV-port-edit', frp_enabled=True, frp_status='connected',
            frp_ssh_port=4430, frp_web_port=4431,
        )
        response = self.client.post(
            f'/api/devices/{device.device_id}/set_frp_enabled/', {'enabled': False}, format='json',
        )
        self.assertEqual(response.status_code, 200)

        response = self.client.patch(
            f'/api/frp/{device.device_id}/ports/', {'ssh_port': 4432}, format='json',
        )
        self.assertEqual(response.status_code, 409)

        response = self.client.post(
            f'/api/devices/{device.device_id}/report_frp_status/', {'status': 'disconnected'}, format='json',
        )
        self.assertEqual(response.status_code, 200)
        response = self.client.patch(
            f'/api/frp/{device.device_id}/ports/', {'ssh_port': 4432}, format='json',
        )
        self.assertEqual(response.status_code, 200)
        device.refresh_from_db()
        self.assertEqual((device.frp_ssh_port, device.frp_web_port), (4432, 4433))

    def test_set_frp_enabled_allocates_adjacent_port_pairs(self):
        self.client.force_authenticate(user=self.user)
        devices = [
            Device.objects.create(device_id=f'DEV-pair-{index}', name=f'Pair {index}', frp_enabled=False)
            for index in range(3)
        ]

        for device in devices:
            response = self.client.post(
                f'/api/devices/{device.device_id}/set_frp_enabled/',
                {'enabled': True},
                format='json',
            )
            self.assertEqual(response.status_code, 200)

        pairs = []
        for device in devices:
            device.refresh_from_db()
            pairs.append((device.frp_ssh_port, device.frp_web_port))

        self.assertEqual(pairs, [(4430, 4431), (4432, 4433), (4434, 4435)])

    def test_set_frp_enabled_rejects_when_adjacent_pair_capacity_is_exhausted(self):
        self.client.force_authenticate(user=self.user)
        for index in range(3):
            device = Device.objects.create(device_id=f'DEV-full-{index}', frp_enabled=False)
            response = self.client.post(
                f'/api/devices/{device.device_id}/set_frp_enabled/',
                {'enabled': True},
                format='json',
            )
            self.assertEqual(response.status_code, 200)

        device = Device.objects.create(device_id='DEV-over-capacity', frp_enabled=False)
        response = self.client.post(
            f'/api/devices/{device.device_id}/set_frp_enabled/',
            {'enabled': True},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        device.refresh_from_db()
        self.assertFalse(device.frp_enabled)
        self.assertIsNone(device.frp_ssh_port)
        self.assertIsNone(device.frp_web_port)

    @patch('management.views.sync_frps_service_config')
    def test_update_frp_config_rejects_pool_change_that_would_move_reserved_ports(self, mock_sync):
        self.client.force_authenticate(user=self.user)
        mock_sync.return_value = {
            'backup_path': '/root/frps-service/backups/frps-test.ini.bak',
            'service': {'status': 'running', 'running': True},
        }

        device_a = Device.objects.create(
            device_id='DEV-a',
            name='Device A',
            frp_enabled=True,
            frp_ssh_port=4430,
            frp_web_port=4431,
        )
        device_b = Device.objects.create(
            device_id='DEV-b',
            name='Device B',
            frp_enabled=True,
            frp_ssh_port=4432,
            frp_web_port=4433,
        )

        response = self.client.patch(
            '/api/frp/config/',
            {
                'port_pool_start': 4500,
                'port_pool_end': 4503,
                'server_addr': 'frp.example.com',
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.frp_config.refresh_from_db()
        device_a.refresh_from_db()
        device_b.refresh_from_db()

        self.assertEqual(self.frp_config.config_version, 1)
        self.assertEqual(self.frp_config.server_addr, '212.64.81.95')
        self.assertEqual((device_a.frp_ssh_port, device_a.frp_web_port), (4430, 4431))
        self.assertEqual((device_b.frp_ssh_port, device_b.frp_web_port), (4432, 4433))
        mock_sync.assert_not_called()

    @patch('management.views.sync_frps_service_config')
    def test_update_frp_config_rejects_insufficient_pair_capacity(self, mock_sync):
        self.client.force_authenticate(user=self.user)
        Device.objects.create(device_id='DEV-a', frp_enabled=True, frp_ssh_port=4430, frp_web_port=4431)
        Device.objects.create(device_id='DEV-b', frp_enabled=True, frp_ssh_port=4432, frp_web_port=4433)

        response = self.client.patch(
            '/api/frp/config/',
            {
                'port_pool_start': 4500,
                'port_pool_end': 4502,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.frp_config.refresh_from_db()
        self.assertEqual(self.frp_config.port_pool_start, 4430)
        self.assertEqual(self.frp_config.port_pool_end, 4435)
        mock_sync.assert_not_called()

    @patch('management.views.sync_frps_service_config')
    def test_update_frp_config_preserves_valid_existing_pair(self, mock_sync):
        self.client.force_authenticate(user=self.user)
        mock_sync.return_value = {
            'backup_path': '/root/frps-service/backups/frps-test.ini.bak',
            'service': {'status': 'running', 'running': True},
        }
        device = Device.objects.create(
            device_id='DEV-preserve',
            frp_enabled=True,
            frp_ssh_port=4432,
            frp_web_port=4433,
        )

        response = self.client.patch(
            '/api/frp/config/',
            {'description': 'updated'},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        device.refresh_from_db()
        self.assertEqual((device.frp_ssh_port, device.frp_web_port), (4432, 4433))


class DeviceIdentityTests(APITestCase):
    def test_register_reuses_existing_device_by_hardware_fingerprint(self):
        device = Device.objects.create(
            device_id='DEV-existing',
            hardware_fingerprint='jetson_serial:serial-001',
            mac_address='00:11:22:33:44:55',
            ip_address='192.168.8.110',
            status='offline',
        )

        response = self.client.post(
            '/api/devices/register/',
            {
                'device_id': build_device_id_from_fingerprint('jetson_serial:serial-001'),
                'hardware_fingerprint': 'jetson_serial:serial-001',
                'mac_address': '00:11:22:33:44:55',
                'mac_addresses': ['00:11:22:33:44:55'],
                'ip_address': '192.168.31.36',
                'hostname': 'jetson-a',
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['created'])
        self.assertEqual(response.data['device_id'], 'DEV-existing')
        self.assertEqual(Device.objects.count(), 1)

        device.refresh_from_db()
        self.assertEqual(device.ip_address, '192.168.31.36')
        self.assertEqual(device.hardware_fingerprint, 'jetson_serial:serial-001')

    def test_register_reuses_legacy_device_by_mac_and_backfills_fingerprint(self):
        device = Device.objects.create(
            device_id='DEV-legacy',
            mac_address='00:11:22:33:44:55',
            ip_address='192.168.8.110',
            status='offline',
        )

        response = self.client.post(
            '/api/devices/register/',
            {
                'device_id': build_device_id_from_fingerprint('jetson_serial:serial-002'),
                'hardware_fingerprint': 'jetson_serial:serial-002',
                'mac_address': '00:11:22:33:44:55',
                'mac_addresses': ['00:11:22:33:44:55', '00:11:22:33:44:66'],
                'ip_address': '192.168.31.40',
                'hostname': 'jetson-b',
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['created'])
        self.assertEqual(response.data['device_id'], 'DEV-legacy')
        self.assertEqual(Device.objects.count(), 1)

        device.refresh_from_db()
        self.assertEqual(device.ip_address, '192.168.31.40')
        self.assertEqual(device.hardware_fingerprint, 'jetson_serial:serial-002')

    def test_register_ignores_stale_device_id_when_identity_does_not_match(self):
        Device.objects.create(
            device_id='DEV-stale',
            hardware_fingerprint='jetson_serial:serial-old',
            mac_address='00:11:22:33:44:55',
            ip_address='192.168.8.110',
        )

        response = self.client.post(
            '/api/devices/register/',
            {
                'device_id': 'DEV-stale',
                'hardware_fingerprint': 'jetson_serial:serial-new',
                'mac_address': '00:11:22:33:44:99',
                'mac_addresses': ['00:11:22:33:44:99'],
                'ip_address': '192.168.31.50',
                'hostname': 'jetson-c',
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['created'])
        self.assertEqual(
            response.data['device_id'],
            build_device_id_from_fingerprint('jetson_serial:serial-new'),
        )
        self.assertEqual(Device.objects.count(), 2)

    def test_heartbeat_refreshes_ip_mac_and_hardware_fingerprint(self):
        device = Device.objects.create(
            device_id='DEV-heartbeat',
            ip_address='192.168.8.110',
            mac_address='00:11:22:33:44:55',
            status='offline',
        )

        response = self.client.post(
            f'/api/devices/{device.device_id}/heartbeat/',
            {
                'version': 'v1.7.1',
                'agent_version': '1.7.1',
                'hardware_fingerprint': 'jetson_serial:serial-heartbeat',
                'ip_address': '192.168.31.60',
                'mac_address': '00:11:22:33:44:77',
                'cpu_usage': 10,
                'memory_usage': 20,
                'disk_usage': 30,
                'container_status': 'running',
                'container_name': 'middleware',
                'container_uptime': '5m',
                'service_status': 'healthy',
                'service_response_time': 15,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)

        device.refresh_from_db()
        self.assertEqual(device.ip_address, '192.168.31.60')
        self.assertEqual(device.mac_address, '00:11:22:33:44:77')
        self.assertEqual(device.hardware_fingerprint, 'jetson_serial:serial-heartbeat')
        self.assertEqual(device.status, 'online')

    def test_install_script_preserves_existing_device_id(self):
        response = self.client.get('/api/install.sh')

        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        self.assertIn('保留现有设备ID', content)
        self.assertNotIn('rm -f /etc/device-id', content)


class ProjectManagementTests(APITestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username='pm_tester', password='secret123')
        self.project = Project.objects.create(
            name='Project A',
            version='v1.0.0',
            local_image_name='newserver:latest',
            container_name='middleware',
        )
        self.device_a = Device.objects.create(device_id='DEV-project-a', ip_address='10.0.0.21')
        self.device_b = Device.objects.create(device_id='DEV-project-b', ip_address='10.0.0.22')

    def test_project_deployment_list_requires_auth_without_device_filter(self):
        ProjectDeployment.objects.create(
            project=self.project,
            device=self.device_a,
            deployed_version='v1.0.0',
            status='pending',
        )

        response = self.client.get('/api/project-deployments/')

        self.assertEqual(response.status_code, 401)

    def test_agent_project_deployment_list_only_returns_pending_tasks_for_own_device(self):
        package = CodePackage.objects.create(
            name='Contract package', version='v1', size=123,
            file_path='code_packages/contract.zip', checksum='0123456789abcdef0123456789abcdef',
        )
        self.project.code_package = package
        self.project.save(update_fields=['code_package'])
        ProjectConfig.objects.create(
            project=self.project,
            key='TOKEN',
            value='secret-value',
            is_secret=True,
        )
        pending = ProjectDeployment.objects.create(
            project=self.project,
            device=self.device_a,
            deployed_version='v1.0.0',
            status='pending',
        )
        ProjectDeployment.objects.create(
            project=self.project,
            device=self.device_a,
            deployed_version='v0.9.0',
            status='completed',
        )
        ProjectDeployment.objects.create(
            project=self.project,
            device=self.device_b,
            deployed_version='v1.0.0',
            status='pending',
        )

        response = self.client.get(
            '/api/project-deployments/',
            {'device_id': self.device_a.device_id},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], pending.id)
        self.assertEqual(
            response.data['results'][0]['project_info']['code_package_info']['checksum'],
            package.checksum,
        )
        self.assertEqual(
            response.data['results'][0]['project_info']['configs'][0]['value'],
            'secret-value',
        )

    def test_set_project_config_removes_deleted_items(self):
        self.client.force_authenticate(user=self.user)
        ProjectConfig.objects.create(project=self.project, key='A', value='1')
        ProjectConfig.objects.create(project=self.project, key='B', value='2')

        response = self.client.post(
            f'/api/projects/{self.project.id}/set_config/',
            {
                'configs': [
                    {'key': 'A', 'value': 'updated', 'description': 'kept'},
                ]
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['deleted'], 1)
        self.assertEqual(ProjectConfig.objects.filter(project=self.project).count(), 1)
        self.assertTrue(ProjectConfig.objects.filter(project=self.project, key='A', value='updated').exists())
        self.assertFalse(ProjectConfig.objects.filter(project=self.project, key='B').exists())

    def test_project_detail_counts_distinct_non_failed_deployments(self):
        self.client.force_authenticate(user=self.user)
        self.device_b.auto_deploy_project = self.project
        self.device_b.save(update_fields=['auto_deploy_project'])

        ProjectDeployment.objects.create(
            project=self.project,
            device=self.device_a,
            deployed_version='v1.0.0',
            status='completed',
        )
        ProjectDeployment.objects.create(
            project=self.project,
            device=self.device_a,
            deployed_version='v1.0.1',
            status='pending',
        )
        ProjectDeployment.objects.create(
            project=self.project,
            device=self.device_b,
            deployed_version='v1.0.0',
            status='failed',
        )

        response = self.client.get(f'/api/projects/{self.project.id}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['deployed_devices_count'], 1)
