"""验证 Agent 版本接口与旧版单脚本下载内容保持一致。"""

import ast
import hashlib
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase

from .views import AGENT_VERSION, BUNDLED_AGENT_VERSION


class AgentUpdateTests(SimpleTestCase):
    def test_version_endpoint_matches_downloaded_single_file_agent(self):
        version = self.client.get('/api/agent/version/')
        download = self.client.get('/api/agent/download/')

        agent_dir = settings.BASE_DIR / 'device-agent'
        if not agent_dir.is_dir():
            agent_dir = settings.BASE_DIR.parent / 'device-agent'
        source = agent_dir / 'legacy/device-agent-1.7.4.py'
        script = download.content.decode('utf-8')
        self.assertEqual(version.status_code, 200)
        self.assertEqual(version.json()['version'], AGENT_VERSION)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(script, source.read_text(encoding='utf-8'))
        self.assertIn(f'AGENT_VERSION = "{AGENT_VERSION}"', script)
        compile(script, str(source), 'exec')

    def test_legacy_script_is_frozen_while_complete_bundle_has_new_version(self) -> None:
        """完整包发版不改变旧设备可下载的源码，也不触发其版本检查。"""
        download = self.client.get('/api/agent/download/')
        digest = hashlib.sha256(download.content.replace(b'\r\n', b'\n')).hexdigest()
        self.assertEqual(digest, '4971f87c755e1da66975608734d7733ea0573b0ba12c5b9b9f34c08e8ac41d1e')
        installed = self.client.get('/api/agent/device-agent.py').content
        # 安装入口沿用按请求主机替换服务器地址的既有行为。
        self.assertEqual(installed, download.content.replace(
            b'http://your-server.com/api', b'http://testserver:8081/api'))
        agent_dir = settings.BASE_DIR / 'device-agent'
        if not agent_dir.is_dir():
            agent_dir = settings.BASE_DIR.parent / 'device-agent'
        model = ast.parse((agent_dir / 'device-agent.py').read_text(encoding='utf-8-sig'))
        version = next(ast.literal_eval(node.value) for node in model.body
                       if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == 'AGENT_VERSION'
                               for target in node.targets))
        self.assertEqual(version, BUNDLED_AGENT_VERSION)
        self.assertNotEqual(version, AGENT_VERSION)

    def test_missing_frozen_script_does_not_serve_new_agent(self) -> None:
        """缺少兼容资源时明确报错，不把新版源码静默发给旧设备。"""
        with patch('management.views.legacy_agent_source', side_effect=FileNotFoundError):
            for path in ('/api/agent/download/', '/api/agent/device-agent.py'):
                self.assertEqual(self.client.get(path).status_code, 404)
