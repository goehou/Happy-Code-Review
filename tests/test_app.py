import importlib
import os
import sqlite3
import threading
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote
from unittest.mock import MagicMock, patch

import requests


ADMIN = ('admin', 'test-admin-password')
VIEWER = ('viewer', 'test-viewer-password')
EMAIL = 'reviewer@example.invalid'


def api_response(data=None, status=200):
    response = MagicMock(spec=requests.Response)
    response.__enter__.return_value = response
    response.status_code = status
    response.json.return_value = data
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
    return response


class AppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        isfile = os.path.isfile
        with TemporaryDirectory() as tmp, patch('dotenv.load_dotenv'), patch(
            'os.path.isfile', side_effect=lambda path: Path(path).name != 'providers.json' and isfile(path)
        ), patch.dict(os.environ, {
            'DB_PATH': str(Path(tmp) / 'import.db'),
            'GITLAB_TOKEN': '', 'WEBHOOK_SECRET': '',
            'AI_BASE_URL': 'https://ai.example.invalid/v1', 'AI_API_KEY': 'test-api-key',
            'DASHBOARD_PASSWORD': VIEWER[1], 'DASHBOARD_ADMIN_PASSWORD': ADMIN[1],
        }):
            cls.review = importlib.import_module('app')

    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(self.review, 'DB_PATH', str(Path(tmp) / 'test.db')))
        self.enterContext(patch('app.time.sleep'))
        self.gitlab = self.review.GitLabProvider('lab', 'https://lab.example.invalid', 'test-token', 'test-secret')
        self.enterContext(patch.object(self.review, 'PROVIDERS', [self.gitlab]))
        self.review.init_db()
        self.client = self.review.app.test_client()

    def test_history_is_saved_when_optional_branch_is_missing(self):
        now = datetime.now(timezone.utc).isoformat()

        def gitlab(url, *, params, **kwargs):
            if url.endswith('/projects'):
                return api_response([{'id': 42, 'name': 'example', 'default_branch': 'main'}])
            if url.endswith('/repository/tree'):
                return api_response([])
            if params.get('ref_name') == 'develop':
                return api_response(status=404)
            return api_response([{'id': 'abc123', 'title': 'An update', 'author_email': EMAIL, 'committed_date': now}])

        with patch('app.requests.get', side_effect=gitlab):
            self.review.sync_projects()

        result = self.client.get('/api/contributors/commits', query_string={'email': EMAIL}, auth=VIEWER)
        self.assertEqual([item['title'] for item in result.get_json()['items']], ['An update'])

    def push(self, project=42, delivery='push-1', provider=None):
        provider = provider or self.gitlab
        return self.client.post('/webhook', headers={
            'X-Gitlab-Event': 'Push Hook', 'X-Gitlab-Token': provider.webhook_secret,
            'Idempotency-Key': delivery,
        }, json={
            'event_name': 'push', 'project': {'id': project, 'name': f'example-{project}'},
            'ref': 'refs/heads/main', 'total_commits_count': 1,
            'commits': [{'id': 'abc123', 'message': "Fix John's test", 'author': {'name': 'Reviewer', 'email': EMAIL},
                         'timestamp': datetime.now(timezone.utc).isoformat()}],
        })

    def test_delivery_is_acknowledged_without_network_and_stored_once(self):
        with patch('app.requests.get') as remote:
            self.assertEqual(self.push().status_code, 200)
            self.assertEqual(self.push().status_code, 200)
            remote.assert_not_called()
        events = self.client.get('/api/events', auth=VIEWER).get_json()
        self.assertEqual([e['project_id'] for e in events], ['gitlab:lab:42'])

    def test_shared_sha_has_separate_repository_diffs(self):
        self.assertEqual(self.push(42, 'push-42').status_code, 200)
        self.assertEqual(self.push(43, 'push-43').status_code, 200)
        with patch('app.requests.get', side_effect=lambda url, **_: api_response(
            [{'new_path': 'first.py' if '/42/' in url else 'second.py', 'diff': '+line'}]
        )):
            self.review.fetch_recent_diffs()
            for project, name in [(42, 'first.py'), (43, 'second.py')]:
                result = self.client.get(f'/api/commits/gitlab:lab:{project}:abc123/diff', auth=VIEWER)
                self.assertEqual(result.json['files'][0]['path'], name)
        self.assertEqual(self.client.get('/api/commits/gitlab:lab:abc123/diff', auth=VIEWER).status_code, 409)

    def test_diff_worker_moves_past_failed_and_disabled_repositories(self):
        self.assertEqual(self.push().status_code, 200)
        with closing(sqlite3.connect(self.review.DB_PATH)) as c, c:
            c.executemany('INSERT INTO commits (id, project_id, committed_date, platform, provider_instance) '
                          'VALUES (?, ?, ?, ?, ?)',
                          [(f'gitlab:{scope}:99:{i}', f'gitlab:{scope}:99', '2099-01-01', 'gitlab', scope)
                           for scope in ('disabled', 'lab') for i in range(100)])

        def gitlab(url, **_):
            if '/projects/42/' in url:
                return api_response([{'new_path': 'first.py', 'diff': '+line'}])
            return api_response(status=404)

        with patch('app.requests.get', side_effect=gitlab):
            self.review.fetch_recent_diffs()
            self.review.fetch_recent_diffs()
        item, = self.client.get('/api/contributors/commits', query_string={'email': EMAIL}, auth=VIEWER).json['items']
        self.assertEqual(item['files_changed'], 1)

    def test_gitee_legacy_project_and_commit_are_migrated(self):
        gitee = self.review.GiteeProvider('team', 'https://gitee.example.invalid/api/v5', 'read-token', 'hook-token')
        self.review.PROVIDERS.append(gitee)
        now = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(self.review.DB_PATH)) as c, c:
            c.execute('PRAGMA user_version = 0')
            c.execute("INSERT INTO projects (id, name, path_with_namespace, platform, provider_instance, remote_id) "
                      "VALUES ('gitee:team:51', 'Example', 'team/example', 'gitee', 'team', '51')")
            c.execute("INSERT INTO commits (id, project_id, title, author_email, committed_date, platform, provider_instance) "
                      "VALUES ('gitee:team:abc123', 'gitee:team:51', 'Saved', ?, ?, 'gitee', 'team')", (EMAIL, now))
            c.execute("INSERT INTO commit_diffs (commit_id, project_id, diff_detail, platform, provider_instance) "
                      "VALUES ('gitee:team:abc123', 'gitee:team:51', '[]', 'gitee', 'team')")
        self.review.init_db()
        self.review.init_db()
        def gitee_api(url, **_):
            if url.endswith('/api/v4/projects'):
                return api_response([])
            if url.endswith('/user/repos'):
                return api_response([{'id': 51, 'full_name': 'team/example', 'name': 'Example'}])
            if url.endswith('/commits/abc123'):
                return api_response({'files': [{'filename': 'changed.py', 'patch': '+line'}]})
            if url.endswith('/repos/team/example'):
                return api_response({'default_branch': 'main'})
            if url.endswith('/git/trees/main'):
                return api_response({'tree': []})
            if url.endswith('/repos/team/example/commits'):
                return api_response([])
            raise AssertionError(url)

        with patch('app.requests.get', side_effect=gitee_api):
            self.review.sync_projects()
            item, = self.client.get('/api/contributors/commits', query_string={'email': EMAIL}, auth=VIEWER).json['items']
            self.assertEqual(item['project_id'], 'gitee:team:team/example')
            self.assertEqual(item['id'], 'gitee:team:team/example:abc123')
            self.assertEqual(self.client.get('/api/projects/gitee:team:team/example/context', auth=VIEWER).status_code, 200)
            diff = self.client.get(f"/api/commits/{quote(item['id'], safe='')}/diff", auth=VIEWER)
            self.assertEqual(diff.json['files'][0]['path'], 'changed.py')
        event = self.client.post('/webhook', headers={'X-Gitee-Event': 'Push Hook', 'X-Gitee-Token': 'hook-token'}, json={
            'ref': 'refs/heads/main', 'repository': {'full_name': 'team/example'},
            'commits': [{'id': 'abc123', 'message': 'Saved', 'author': {'email': EMAIL}, 'timestamp': now}],
        })
        self.assertEqual(event.status_code, 200)
        self.assertEqual(self.client.get('/api/events', auth=VIEWER).json[0]['project_id'], item['project_id'])

    def test_file_summary_loads_all_pages_and_updates(self):
        files = [f'dir/file-{i}.py' for i in range(101)]
        revision = '2025-01-01T00:00:00Z'
        def gitlab(url, *, params, **_):
            if url.endswith('/projects'):
                return api_response([{'id': 42, 'name': 'example', 'last_activity_at': revision}])
            if url.endswith('/repository/tree'):
                start = (params['page'] - 1) * params['per_page']
                return api_response([{'path': path, 'type': 'blob'} for path in files[start:start+params['per_page']]])
            return api_response([])

        with patch('app.requests.get', side_effect=gitlab):
            self.review.sync_projects()
            self.assertIn('>101</span>', self.client.get('/', auth=VIEWER).get_data(as_text=True))
            files.clear()
            revision = '2025-01-02T00:00:00Z'
            self.review.sync_projects()
        self.assertIn('<span class="badge green">0</span>', self.client.get('/', auth=VIEWER).get_data(as_text=True))

    def test_instance_filter_runs_before_pagination(self):
        second = self.review.GitLabProvider('other', 'https://other.example.invalid', 'token', 'secret')
        self.review.PROVIDERS.append(second)
        with closing(sqlite3.connect(self.review.DB_PATH)) as c, c:
            c.executemany('INSERT INTO projects (id, name, platform, provider_instance, last_activity_at) VALUES (?,?,?,?,?)',
                          [(f'gitlab:lab:{i}', f'lab-project-{i}', 'gitlab', 'lab', '2025-01-02') for i in range(301)]
                          + [('gitlab:other:900', 'other-only-project', 'gitlab', 'other', '2025-01-01')])
        other = self.client.get('/', query_string={'provider': 'gitlab:other', 'tab': 'repos'}, auth=VIEWER).get_data(as_text=True)
        self.assertIn('other-only-project', other)
        self.assertNotIn('lab-project-', other)
        first = self.client.get('/', query_string={'provider': 'gitlab:lab', 'tab': 'repos'}, auth=VIEWER).get_data(as_text=True)
        self.assertIn('projects=2', first)
        self.push(provider=second)
        self.assertEqual(self.client.get('/api/contributors', query_string={'provider': 'gitlab:lab'}, auth=VIEWER).json['total'], 0)
        self.assertEqual(self.client.get('/api/contributors', query_string={'provider': 'gitlab:other'}, auth=VIEWER).json['total'], 1)

    def test_ai_settings_require_admin_and_accept_only_deployed_endpoint(self):
        self.assertEqual(self.client.get('/').status_code, 401)
        self.assertEqual(self.client.get('/health').status_code, 200)
        self.assertEqual(self.client.get('/api/ai/config', auth=VIEWER).status_code, 403)
        self.assertEqual(self.client.post('/api/ai/config', auth=VIEWER, json={'format': 'anthropic'}).status_code, 403)
        self.assertEqual(self.client.post('/api/ai/models/scan', auth=VIEWER, json={}).status_code, 403)
        self.assertEqual(self.client.post('/api/ai/config', auth=ADMIN, json={'key': 'web-admin-test-key'}).status_code, 200)
        self.assertEqual(self.client.post('/api/ai/config', auth=ADMIN, json={'url': 'https://other.example.invalid/v1'}).status_code, 400)
        with patch('app.requests.get', return_value=api_response({'data': [{'id': 'one-model'}]})) as upstream:
            self.assertEqual(self.client.post('/api/ai/models/scan', auth=ADMIN, json={}).json['models'], ['one-model'])
            self.assertEqual(upstream.call_args.args[0], 'https://ai.example.invalid/v1/models')
            self.assertEqual(upstream.call_args.kwargs['headers']['Authorization'], 'Bearer web-admin-test-key')
            self.assertFalse(upstream.call_args.kwargs['allow_redirects'])
        models = self.client.get('/api/ai/models', auth=VIEWER).json
        self.assertEqual(models, {'models': ['one-model'], 'default': 'one-model'})
        with patch.object(self.review, 'AI_BASE_URL', 'https://new.example.invalid/v1'), patch.object(self.review, 'AI_API_KEY', ''):
            self.assertFalse(self.client.get('/api/ai/config', auth=ADMIN).json['has_key'])

    def test_dashboard_keeps_streaming_reply_in_its_original_review(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest('Playwright is optional')
        from werkzeug.serving import make_server

        self.assertEqual(self.push().status_code, 200)
        server = self.enterContext(make_server('127.0.0.1', 0, self.review.app, threaded=True))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).is_file():
                self.skipTest('Run playwright install chromium to enable this test')
            browser = playwright.chromium.launch()
            page = browser.new_page(http_credentials={'username': VIEWER[0], 'password': VIEWER[1]})
            page.set_default_timeout(5_000)
            page.route('https://fonts.googleapis.com/**', lambda route: route.abort())
            pending = []
            page.route('**/api/ai/chat', lambda route: pending.append(route))
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(f'http://127.0.0.1:{server.port}/?tab=commits')
            expect(page.locator('#contribSelect option')).to_have_count(2)
            page.locator('#contribSelect').select_option(EMAIL)
            expect(page.locator('.ci-title')).to_have_text("Fix John's test")
            page.get_by_role('button', name='审阅', exact=True).click()
            expect(page.locator('#aiCtx')).to_contain_text("Fix John's test")
            page.locator('#aiInput').fill('Question for this commit')
            with page.expect_request('**/api/ai/chat') as sent:
                page.locator('#aiSend').click()
            self.assertEqual(sent.value.post_data_json['context_id'], 'gitlab:lab:42:abc123')
            page.get_by_role('button', name='新建对话').click()
            expect(page.locator('#aiCtx')).to_have_text('无上下文')
            pending[0].fulfill(content_type='text/event-stream', body='data: {"content":"Reply for this commit"}\n\ndata: [DONE]\n\n')
            expect(page.locator('#aiSend')).to_be_enabled()
            expect(page.locator('#aiMsgs')).not_to_contain_text('Reply for this commit')
            page.get_by_role('button', name='历史对话').click()
            page.get_by_role('button', name='切换').click()
            expect(page.locator('#aiCtx')).to_contain_text("Fix John's test")
            expect(page.locator('#aiMsgs')).to_contain_text('Reply for this commit')
            self.assertEqual(errors, [])
