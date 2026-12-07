import importlib
import os
import re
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
PERSONAL_PASSWORD = 'temporary-test-password'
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
            'DASHBOARD_SESSION_KEY': 'test-session-signing-key-not-for-deployments',
            'DASHBOARD_SECURE_COOKIE': 'false', 'DASHBOARD_ADMIN_PASSWORD': ADMIN[1],
        }):
            cls.review = importlib.import_module('app')

    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(self.review, 'DB_PATH', str(Path(tmp) / 'test.db')))
        self.enterContext(patch.object(self.review, '_diff_cache', {}))
        self.enterContext(patch('app.time.sleep'))
        self.gitlab = self.review.GitLabProvider('lab', 'https://lab.example.invalid', 'test-token', 'test-secret')
        self.enterContext(patch.object(self.review, 'PROVIDERS', [self.gitlab]))
        self.review.init_db()
        self.anonymous = self.review.app.test_client()
        self.client = self.sign_in(*ADMIN)

    def csrf(self, client):
        with client.session_transaction() as state:
            return state['csrf']

    def sign_in(self, account, password=PERSONAL_PASSWORD):
        client = self.review.app.test_client()
        self.assertEqual(client.get('/login').status_code, 200)
        result = self.submit(client, '/login', account=account, password=password)
        self.assertEqual(result.status_code, 303)
        return client

    def submit(self, client, path, **fields):
        return client.post(path, data={'csrf_token': self.csrf(client), **fields})

    def api_post(self, client, path, body):
        return client.post(path, json=body, headers={'X-CSRF-Token': self.csrf(client)})

    def create_account(self, email):
        response = self.submit(self.client, '/manage/accounts', action='create', email=email, password=PERSONAL_PASSWORD)
        self.assertEqual(response.status_code, 303)

    def test_history_is_saved_when_another_branch_fails(self):
        now = datetime.now(timezone.utc).isoformat()

        def gitlab(url, *, params, **kwargs):
            if url.endswith('/projects'):
                return api_response([{'id': 42, 'name': 'example', 'default_branch': 'main'}])
            if url.endswith('/repository/tree'):
                return api_response([])
            if url.endswith('/repository/branches'):
                return api_response([{'name': 'main', 'commit': {'id': 'abc123'}},
                                     {'name': 'feature/review', 'commit': {'id': 'deadbeef'}}])
            if params.get('ref_name') == 'deadbeef':
                return api_response(status=404)
            return api_response([{'id': 'abc123', 'title': 'An update', 'author_email': EMAIL, 'committed_date': now}])

        with patch('app.requests.get', side_effect=gitlab):
            self.review.sync_projects()

        result = self.client.get('/api/contributors/commits', query_string={'email': EMAIL})
        self.assertEqual([item['title'] for item in result.get_json()['items']], ['An update'])

    def push(self, project=42, delivery='push-1', provider=None, *, branch='main', sha='abc123',
             title="Fix John's test", email=EMAIL, before=None, after=None):
        provider = provider or self.gitlab
        commits = [{'id': sha, 'message': title, 'author': {'name': 'Reviewer', 'email': email},
                    'timestamp': datetime.now(timezone.utc).isoformat()}] if sha else []
        return self.anonymous.post('/webhook', headers={
            'X-Gitlab-Event': 'Push Hook', 'X-Gitlab-Token': provider.webhook_secret,
            'Idempotency-Key': delivery,
        }, json={
            'event_name': 'push', 'project': {'id': project, 'name': f'example-{project}'},
            'ref': 'refs/heads/' + branch, 'before': before, 'after': after, 'total_commits_count': len(commits),
            'commits': commits,
        })

    def test_delivery_is_acknowledged_without_network_and_stored_once(self):
        with patch('app.requests.get') as remote:
            self.assertEqual(self.push().status_code, 200)
            self.assertEqual(self.push().status_code, 200)
            remote.assert_not_called()
        events = self.client.get('/api/events').get_json()
        self.assertEqual([e['project_id'] for e in events], ['gitlab:lab:42'])

    def test_shared_sha_has_separate_repository_diffs(self):
        self.assertEqual(self.push(42, 'push-42').status_code, 200)
        self.assertEqual(self.push(43, 'push-43').status_code, 200)
        with patch('app.requests.get', side_effect=lambda url, **_: api_response(
            [{'new_path': 'first.py' if '/42/' in url else 'second.py', 'diff': '+line'}]
        )):
            self.review.fetch_recent_diffs()
            for project, name in [(42, 'first.py'), (43, 'second.py')]:
                result = self.client.get(f'/api/commits/gitlab:lab:{project}:abc123/diff')
                self.assertEqual(result.json['files'][0]['path'], name)
        self.assertEqual(self.client.get('/api/commits/gitlab:lab:abc123/diff').status_code, 409)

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
        item, = self.client.get('/api/contributors/commits', query_string={'email': EMAIL}).json['items']
        self.assertEqual(item['files_changed'], 1)

    def test_gitee_legacy_project_and_commit_are_migrated(self):
        gitee = self.review.GiteeProvider('team', 'https://gitee.example.invalid/api/v5', 'read-token', 'hook-token')
        self.review.PROVIDERS.append(gitee)
        now = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(self.review.DB_PATH)) as c, c:
            c.executescript('''DROP TABLE branch_grants; DROP TABLE branch_commits;
                DROP TABLE join_requests; DROP TABLE project_members;
                DROP INDEX idx_push_branch; ALTER TABLE push_events DROP COLUMN branch_id;
                DROP TABLE branches; DROP TABLE users; PRAGMA user_version=0;''')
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
            if url.endswith('/repos/team/example/branches'):
                return api_response([])
            if url.endswith('/repos/team/example/commits'):
                return api_response([])
            raise AssertionError(url)

        with patch('app.requests.get', side_effect=gitee_api):
            self.review.sync_projects()
            item, = self.client.get('/api/contributors/commits', query_string={'email': EMAIL}).json['items']
            self.assertEqual(item['project_id'], 'gitee:team:team/example')
            self.assertEqual(item['id'], 'gitee:team:team/example:abc123')
            self.assertEqual(self.client.get('/api/projects/gitee:team:team/example/context').status_code, 200)
            diff = self.client.get(f"/api/commits/{quote(item['id'], safe='')}/diff")
            self.assertEqual(diff.json['files'][0]['path'], 'changed.py')
        event = self.client.post('/webhook', headers={'X-Gitee-Event': 'Push Hook', 'X-Gitee-Token': 'hook-token'}, json={
            'ref': 'refs/heads/main', 'repository': {'full_name': 'team/example'},
            'commits': [{'id': 'abc123', 'message': 'Saved', 'author': {'email': EMAIL}, 'timestamp': now}],
        })
        self.assertEqual(event.status_code, 200)
        self.assertEqual(self.client.get('/api/events').json[0]['project_id'], item['project_id'])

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
            self.assertIn('>101</span>', self.client.get('/').get_data(as_text=True))
            files.clear()
            revision = '2025-01-02T00:00:00Z'
            self.review.sync_projects()
        self.assertIn('<span class="badge green">0</span>', self.client.get('/').get_data(as_text=True))

    def test_instance_filter_runs_before_pagination(self):
        second = self.review.GitLabProvider('other', 'https://other.example.invalid', 'token', 'secret')
        self.review.PROVIDERS.append(second)
        with closing(sqlite3.connect(self.review.DB_PATH)) as c, c:
            c.executemany('INSERT INTO projects (id, name, platform, provider_instance, last_activity_at) VALUES (?,?,?,?,?)',
                          [(f'gitlab:lab:{i}', f'lab-project-{i}', 'gitlab', 'lab', '2025-01-02') for i in range(301)]
                          + [('gitlab:other:900', 'other-only-project', 'gitlab', 'other', '2025-01-01')])
        other = self.client.get('/', query_string={'provider': 'gitlab:other', 'tab': 'repos'}).get_data(as_text=True)
        self.assertIn('other-only-project', other)
        self.assertNotIn('lab-project-', other)
        first = self.client.get('/', query_string={'provider': 'gitlab:lab', 'tab': 'repos'}).get_data(as_text=True)
        self.assertIn('projects=2', first)
        self.push(provider=second)
        self.assertEqual(self.client.get('/api/contributors', query_string={'provider': 'gitlab:lab'}).json['total'], 0)
        self.assertEqual(self.client.get('/api/contributors', query_string={'provider': 'gitlab:other'}).json['total'], 1)

    def test_self_registration_signs_in_without_granting_data(self):
        self.assertEqual(self.push().status_code, 200)
        client = self.review.app.test_client()
        self.assertEqual(client.get('/register').status_code, 200)
        self.assertEqual(self.submit(client, '/register', email='new@example.invalid',
                                     password='short', confirm='short').status_code, 400)
        self.assertEqual(self.submit(client, '/register', email='new@example.invalid',
                                     password=PERSONAL_PASSWORD, confirm=PERSONAL_PASSWORD + 'x').status_code, 400)
        self.assertEqual(self.anonymous.post('/register', data={'email': 'new@example.invalid',
                                                              'password': PERSONAL_PASSWORD,
                                                              'confirm': PERSONAL_PASSWORD}).status_code, 403)
        self.assertEqual(self.submit(client, '/register', email='New@Example.Invalid',
                                     password=PERSONAL_PASSWORD, confirm=PERSONAL_PASSWORD).status_code, 303)
        self.assertEqual(client.get('/api/events').json, [])
        page = client.get('/').get_data(as_text=True)
        self.assertIn('还没有加入任何项目', page)
        self.assertNotIn("Fix John's test", page)
        duplicate = self.review.app.test_client()
        self.assertEqual(duplicate.get('/register').status_code, 200)
        self.assertEqual(self.submit(duplicate, '/register', email='new@example.invalid',
                                     password=PERSONAL_PASSWORD, confirm=PERSONAL_PASSWORD).status_code, 409)
        self.assertEqual(self.sign_in('NEW@example.invalid').get('/api/events').status_code, 200)

    def test_ai_settings_require_admin_and_accept_only_deployed_endpoint(self):
        self.create_account(EMAIL)
        viewer = self.sign_in(EMAIL)
        self.assertEqual(self.anonymous.get('/api/events', auth=('viewer', 'legacy-password')).status_code, 401)
        self.assertEqual(self.anonymous.get('/health').status_code, 200)
        self.assertEqual(viewer.get('/api/ai/config').status_code, 403)
        self.assertEqual(self.api_post(viewer, '/api/ai/config', {'format': 'anthropic'}).status_code, 403)
        self.assertEqual(self.api_post(viewer, '/api/ai/models/scan', {}).status_code, 403)
        self.assertEqual(self.client.post('/api/ai/config', json={'key': 'no-csrf'}).status_code, 403)
        self.assertEqual(self.api_post(self.client, '/api/ai/config', {'key': 'web-admin-test-key'}).status_code, 200)
        self.assertEqual(self.api_post(self.client, '/api/ai/config', {'url': 'https://other.example.invalid/v1'}).status_code, 400)
        with patch('app.requests.get', return_value=api_response({'data': [{'id': 'one-model'}]})) as upstream:
            self.assertEqual(self.api_post(self.client, '/api/ai/models/scan', {}).json['models'], ['one-model'])
            self.assertEqual(upstream.call_args.args[0], 'https://ai.example.invalid/v1/models')
            self.assertEqual(upstream.call_args.kwargs['headers']['Authorization'], 'Bearer web-admin-test-key')
            self.assertFalse(upstream.call_args.kwargs['allow_redirects'])
        models = viewer.get('/api/ai/models').json
        self.assertEqual(models, {'models': ['one-model'], 'default': 'one-model'})
        with patch.object(self.review, 'AI_BASE_URL', 'https://new.example.invalid/v1'), patch.object(self.review, 'AI_API_KEY', ''):
            self.assertFalse(self.client.get('/api/ai/config').json['has_key'])

    def account_id(self, email, project_id):
        html = self.client.get(f'/projects/{project_id}/members').get_data(as_text=True)
        match = re.search(r'<option value="(\d+)">' + re.escape(email) + r'</option>', html)
        self.assertIsNotNone(match, email)
        return match.group(1)

    def branch_id(self, client, project_id, branch):
        html = client.get('/', query_string={'project': project_id, 'tab': 'commits'}).get_data(as_text=True)
        match = re.search(r'<option value="(\d+)"(?: selected)?>' + re.escape(branch) + r'</option>', html)
        self.assertIsNotNone(match, branch)
        return match.group(1)

    def test_join_grant_review_and_revocation_are_scoped(self):
        manager_email = 'lead@example.invalid'
        direct_email = 'direct@example.invalid'
        for email in (manager_email, EMAIL, direct_email):
            self.create_account(email)
        p1, p2 = 'gitlab:lab:42', 'gitlab:lab:43'
        self.assertEqual(self.push(delivery='develop', branch='develop', sha='abc123', after='abc123',
                                   title='Visible develop change').status_code, 200)
        self.push(delivery='main', branch='main', sha='abc123', after='abc123', title='Visible develop change')
        self.push(delivery='hidden', branch='feature/payment', sha='badabc', after='badabc',
                  title='Payment branch confidential', email='restricted@example.invalid')
        self.push(43, 'other', branch='develop', sha='decafe', title='Other repository confidential')
        members = f'/projects/{p1}/members'
        self.assertEqual(self.submit(self.client, members, action='manager', user_id=self.account_id(manager_email, p1)).status_code, 303)
        manager = self.sign_in(manager_email.upper())
        developer = self.sign_in(EMAIL)
        self.assertIn('Payment branch confidential', manager.get('/').get_data(as_text=True))
        self.assertNotIn('Other repository confidential', manager.get('/').get_data(as_text=True))
        self.assertEqual(manager.get(f'/projects/{p2}/members').status_code, 404)
        direct = self.sign_in(direct_email)
        self.assertEqual(self.submit(manager, members, action='add', email=direct_email).status_code, 303)
        self.assertIn(direct_email, manager.get(members).get_data(as_text=True))
        self.assertEqual(direct.get('/api/events').json, [])

        self.assertIn('example-42', developer.get('/join', query_string={'manager': manager_email}).get_data(as_text=True))
        self.assertEqual(self.submit(developer, '/join', manager=manager_email, project_id=p2).status_code, 404)
        for _ in range(2):
            self.assertEqual(self.submit(developer, '/join', manager=manager_email, project_id=p1).status_code, 303)
        self.assertIn('待审批', developer.get('/join').get_data(as_text=True))
        self.assertEqual(developer.get('/api/events').json, [])
        developer_id = self.account_id(EMAIL, p1)
        self.assertEqual(self.submit(manager, members, action='approve', user_id=developer_id).status_code, 303)
        self.assertIn('已加入', developer.get('/join').get_data(as_text=True))
        self.assertEqual(developer.get('/api/events').json, [])
        dev_branch = self.branch_id(manager, p1, 'develop')
        restricted = self.branch_id(manager, p1, 'feature/payment')
        foreign = self.branch_id(self.client, p2, 'develop')
        self.assertEqual(self.submit(manager, members, action='grant', user_id=developer_id, branch_id=foreign).status_code, 400)
        self.assertEqual(self.submit(manager, members, action='grant', user_id=developer_id, branch_id=dev_branch).status_code, 303)

        page = developer.get('/', query_string={'project': p1, 'tab': 'commits'}).get_data(as_text=True)
        self.assertIn('Visible develop change', page)
        self.assertNotIn('Payment branch confidential', page)
        self.assertNotIn('feature/payment', page)
        self.assertNotIn('Other repository', page)
        self.assertEqual([event['ref'] for event in developer.get('/api/events').json], ['refs/heads/develop'])
        author_result = developer.get('/api/contributors').json
        self.assertEqual([(a['email'], a['count']) for a in author_result['items']], [(EMAIL, 1)])
        self.assertEqual(developer.get('/api/contributors/commits', query_string={'email': EMAIL, 'branch': restricted}).json['total'], 0)
        self.assertEqual(developer.get(f'/api/projects/{p1}/context').status_code, 404)
        self.assertEqual(self.api_post(developer, '/api/commits/refresh-diffs', {}).status_code, 403)

        allowed_id = f'{p1}:abc123'
        allowed = f'/api/commits/{allowed_id}/diff'
        hidden = f'/api/commits/{p1}:badabc/diff'
        ai_request = {'message': 'Review this', 'context_type': 'commit', 'context_id': allowed_id}
        reply = api_response()
        reply.iter_lines.return_value = [b'data: [DONE]']
        with patch('app.requests.get', return_value=api_response([{'new_path': 'review.py', 'diff': '+visible'}])) as upstream, \
             patch('app.requests.post', return_value=reply) as ai_upstream:
            self.assertEqual(developer.get(allowed).status_code, 200)
            self.assertEqual(upstream.call_count, 1)
            self.assertEqual(self.api_post(developer, f'/api/ai/chat?branch={dev_branch}', ai_request).get_data(), b'data: [DONE]\n\n')
            self.assertEqual(self.api_post(developer, f'/api/ai/chat?branch={restricted}', ai_request).status_code, 404)
            self.assertEqual(developer.get(hidden).status_code, 404)
            self.assertEqual(ai_upstream.call_count, 1)
            self.assertEqual(upstream.call_count, 1)
            self.assertEqual(self.submit(manager, members, action='grant', user_id=developer_id).status_code, 303)
            self.assertEqual(developer.get(allowed).status_code, 404)

        self.assertEqual(self.submit(manager, members, action='grant', user_id=developer_id, branch_id=dev_branch).status_code, 303)
        self.push(delivery='delete', branch='develop', sha=None, before='abc123', after='0'*40)
        self.push(delivery='recreate', branch='develop', sha='abc123', before='0'*40, after='abc123')
        self.assertEqual(developer.get(allowed).status_code, 404)
        self.assertNotEqual(self.branch_id(manager, p1, 'develop'), dev_branch)
        self.assertIn('develop（已删除）', manager.get('/', query_string={'project': p1}).get_data(as_text=True))
        self.assertEqual(self.submit(manager, members, action='remove', user_id=developer_id).status_code, 303)
        self.assertEqual(developer.get('/api/events').json, [])
        self.assertEqual(self.submit(self.client, '/manage/accounts', action='disable', user_id=developer_id).status_code, 303)
        self.assertEqual(developer.get('/api/events').status_code, 401)
        self.assertEqual(self.submit(self.client, '/manage/accounts', action='enable', user_id=developer_id).status_code, 303)
        self.assertEqual(developer.get('/api/events').status_code, 401)

    def test_all_platforms_poll_non_default_branches_and_merge_history(self):
        github = self.review.GitHubProvider('hub', 'https://github.example.invalid', 'test-token', '')
        gitee = self.review.GiteeProvider('team', 'https://gitee.example.invalid', 'test-token', '')
        self.review.PROVIDERS.extend([github, gitee])
        current = 'root'
        now = datetime.now(timezone.utc).isoformat()

        def remote(url, *, params, **_):
            gitlab = 'lab.example' in url
            if url.endswith('/projects'):
                return api_response([{'id': 42, 'name': 'example', 'default_branch': 'main'}])
            if url.endswith('/user/repos'):
                return api_response([{'full_name': 'people/example', 'default_branch': 'main'}])
            if url.endswith('/branches'):
                key = 'id' if gitlab else 'sha'
                if gitlab and params['page'] == 1:
                    return api_response([{'name': f'b{i}', 'commit': {key: 'shared'}} for i in range(100)])
                return api_response([{'name': 'feature/scoped', 'commit': {key: current}}])
            if not url.endswith('/commits'):
                if url.endswith('/repository/tree'):
                    return api_response([])
                if '/git/trees/' in url:
                    return api_response({'tree': []})
                return api_response({'default_branch': 'main'})
            sha = params.get('ref_name') or params.get('sha')
            if sha == 'merge':
                batch = [('merge', ['root', 'side']), ('root', [])] if params['page'] == 1 else [('side', [])]
            else:
                batch = [(sha, [])]
            if gitlab:
                return api_response([{'id': commit, 'parent_ids': parents, 'title': commit,
                                      'author_email': EMAIL, 'committed_date': now} for commit, parents in batch])
            return api_response([{'sha': commit, 'parents': [{'sha': p} for p in parents],
                                  'commit': {'message': commit, 'author': {'email': EMAIL}, 'committer': {'date': now}}}
                                 for commit, parents in batch])

        with patch('app.requests.get', side_effect=remote):
            self.review.sync_projects()
            current = 'merge'
            self.review.sync_projects()
        for project in ('gitlab:lab:42', 'github:hub:people/example', 'gitee:team:people/example'):
            with self.subTest(project=project):
                branch = self.branch_id(self.client, project, 'feature/scoped')
                rows = self.client.get('/api/contributors/commits', query_string={'email': EMAIL, 'branch': branch}).json['items']
                self.assertCountEqual([row['title'] for row in rows], ['root', 'merge', 'side'])

    def test_dashboard_keeps_streaming_reply_in_its_original_review(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest('Playwright is optional')
        from werkzeug.serving import make_server

        self.assertEqual(self.push().status_code, 200)
        self.enterContext(patch('app.requests.get', return_value=api_response([{'new_path': 'review.py', 'diff': '+example'}])))
        self.review.fetch_recent_diffs()
        server = self.enterContext(make_server('127.0.0.1', 0, self.review.app, threaded=True))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).is_file():
                self.skipTest('Run playwright install chromium to enable this test')
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={'width': 375, 'height': 812}, is_mobile=True, has_touch=True)
            page.set_default_timeout(5_000)
            pending = []
            page.route('**/api/ai/chat*', lambda route: pending.append(route))
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            base = f'http://127.0.0.1:{server.port}'
            page.goto(base + '/login')
            page.get_by_label('邮箱或管理员账号').fill(ADMIN[0])
            page.get_by_label('密码', exact=True).fill(ADMIN[1])
            page.get_by_role('button', name='登录', exact=True).click()
            page.get_by_role('button', name='柱状图').click()
            expect(page.locator('#activityChart rect')).to_have_count(1)
            tab = page.get_by_role('link', name='提交', exact=True)
            tab.click()
            expect(tab).to_have_attribute('aria-current', 'page')
            expect(page).to_have_url(base + '/?tab=commits')
            toggle = page.get_by_role('button', name='提交扫描', exact=True)
            toggle.press('Enter')
            expect(page.locator('#s5-body')).to_be_hidden()
            expect(toggle).to_have_attribute('aria-expanded', 'false')
            toggle.press('Enter')
            details = page.locator('#s5').get_by_role('button', name='详情', exact=True)
            details.press('Enter')
            expect(page.get_by_role('dialog', name='完整 Diff')).to_contain_text('+example')
            page.keyboard.press('Escape')
            expect(page.locator('#diffOverlay')).to_be_hidden()
            expect(details).to_be_focused()
            expect(page.locator('#contribSelect option')).to_have_count(2)
            page.locator('#contribSelect').select_option(EMAIL)
            expect(page.locator('.ci-title')).to_have_text("Fix John's test")
            review_button = page.locator('#s3').get_by_role('button', name='审阅', exact=True)
            review_button.click()
            panel = page.get_by_role('dialog', name='AI 代码审阅')
            expect(panel).to_have_css('position', 'fixed')
            page.set_viewport_size({'width': 1440, 'height': 900})
            expect(panel).to_have_css('position', 'sticky')
            content_box = page.locator('main').bounding_box()
            self.assertLess(content_box['x'] + content_box['width'], panel.bounding_box()['x'])
            expect(page.locator('#aiCtx')).to_contain_text("Fix John's test")
            page.locator('#aiInput').fill('Question for this commit')
            with page.expect_request('**/api/ai/chat*') as sent:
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
            page.locator('#aiInput').press('Escape')
            expect(panel).to_be_hidden()
            expect(review_button).to_be_focused()
            self.assertEqual(errors, [])
