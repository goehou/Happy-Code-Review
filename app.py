#!/usr/bin/env python3
"""
Happy Code Review — 自建 GitLab 监控 + AI 代码审阅
  1. 谁推了代码 / 推了什么     (webhook push 实时)
  2. 代码库有什么              (API 轮询 projects / branches / 最近提交)
  3. 全部代码库代码汇总        (文件树扫描: 文件数 / 语言分布)
  4. 别人 commit 扫描 + diff   (push 实时 + 轮询补全, 增删行 / 文件变更)
  5. AI 审阅                   (项目级 / commit 级, GLM-5.2 / DeepSeek-V4, 流式对话)
"""
import hashlib
import hmac
import os
import sqlite3
import json
import threading
import time
import logging
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from itertools import count
from urllib.parse import urlsplit

from flask import (Flask, request, jsonify, abort, g, render_template,
                   Response, stream_with_context)
from dotenv import load_dotenv
import requests

load_dotenv()

POLL_MINUTES   = max(1, int(os.getenv("POLL_MINUTES", "15")))
PORT           = int(os.getenv("PORT", "5000"))
DB_PATH        = os.getenv("DB_PATH", "gitlab_monitor.db")
VERIFY_SSL     = os.getenv("VERIFY_SSL", "true").lower() == "true"
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
DASHBOARD_ADMIN_PASSWORD = os.getenv("DASHBOARD_ADMIN_PASSWORD", "")

AI_BASE_URL = os.getenv("AI_BASE_URL", "").strip().rstrip("/")
AI_API_KEY  = os.getenv("AI_API_KEY", "")
AI_MODELS   = [m.strip() for m in os.getenv("AI_MODELS", "GLM-5.2,DeepSeek-V4").split(",") if m.strip()]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gitlab-monitor")

app = Flask(__name__)
diff_requested = threading.Event()


@app.before_request
def authorize_dashboard():
    if request.endpoint in (None, "webhook", "health"):
        return
    if not DASHBOARD_PASSWORD and not DASHBOARD_ADMIN_PASSWORD:
        return jsonify(error="请在部署配置中设置看板密码"), 503
    auth = request.authorization
    user = auth.username if auth and auth.type == "basic" else None
    expected = {"viewer": DASHBOARD_PASSWORD, "admin": DASHBOARD_ADMIN_PASSWORD}.get(user)
    if not expected or not hmac.compare_digest((auth.password or "").encode(), expected.encode()):
        return jsonify(error="请登录看板"), 401, {"WWW-Authenticate": 'Basic realm="Happy Code Review", charset="UTF-8"'}
    g.dashboard_admin = user == "admin"
    if request.endpoint in ("api_ai_config", "api_ai_config_save", "api_ai_models_scan") and not g.dashboard_admin:
        return jsonify(error="仅管理员可操作 AI 设置"), 403
    if request.method == "POST" and not request.is_json:
        return jsonify(error="请使用 application/json"), 415


def http_url(value):
    if not isinstance(value, str) or not value.startswith(("https://", "http://")):
        return ""
    try:
        parts = urlsplit(value)
        if parts.hostname and parts.username is None:
            return value
    except ValueError:
        pass
    return ""


def json_object():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, description="请求内容必须是 JSON 对象")
    return body


# --------------------------------------------------------------------------- #
#  数据库
# --------------------------------------------------------------------------- #
@contextmanager
def db():
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.row_factory = sqlite3.Row
        yield conn


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS projects (
            id                TEXT PRIMARY KEY,
            name              TEXT,
            path_with_namespace TEXT,
            web_url           TEXT,
            default_branch    TEXT,
            visibility        TEXT,
            last_activity_at  TEXT,
            fetched_at        TEXT,
            platform          TEXT,
            provider_instance TEXT,
            remote_id         TEXT
        );
        CREATE TABLE IF NOT EXISTS push_events (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            received_at       TEXT,
            user_name         TEXT,
            user_username     TEXT,
            user_email        TEXT,
            project_id        TEXT,
            project_name      TEXT,
            project_web_url   TEXT,
            ref               TEXT,
            before            TEXT,
            after             TEXT,
            total_commits     INTEGER,
            commits_json      TEXT,
            platform          TEXT,
            provider_instance TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_push_time ON push_events(received_at);
        CREATE TABLE IF NOT EXISTS commits (
            id                TEXT PRIMARY KEY,
            project_id        TEXT,
            project_name      TEXT,
            author_name       TEXT,
            author_email      TEXT,
            authored_date     TEXT,
            committed_date    TEXT,
            title             TEXT,
            message           TEXT,
            web_url           TEXT,
            additions         INTEGER,
            deletions         INTEGER,
            fetched_at        TEXT,
            platform          TEXT,
            provider_instance TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_commits_proj ON commits(project_id);
        CREATE TABLE IF NOT EXISTS code_summary (
            project_id        TEXT PRIMARY KEY,
            project_name      TEXT,
            total_files       INTEGER DEFAULT 0,
            extensions_json   TEXT,
            scanned_at        TEXT,
            platform          TEXT,
            provider_instance TEXT
        );
        CREATE TABLE IF NOT EXISTS commit_diffs (
            commit_id         TEXT PRIMARY KEY,
            project_id        TEXT,
            author_name       TEXT,
            author_email      TEXT,
            title             TEXT,
            files_changed     INTEGER,
            total_additions   INTEGER,
            total_deletions   INTEGER,
            diff_detail       TEXT,
            is_push_event     INTEGER DEFAULT 0,
            fetched_at        TEXT,
            platform          TEXT,
            provider_instance TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_diffs_proj ON commit_diffs(project_id);
        CREATE INDEX IF NOT EXISTS idx_diffs_author ON commit_diffs(author_email);
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        """)
        c.execute("BEGIN IMMEDIATE")
        extra = {"projects": ["remote_id"], "push_events": ["delivery_id"],
                 "code_summary": ["activity_at"], "commits": ["diff_attempted_at"]}
        for table in ("projects", "push_events", "commits", "commit_diffs", "code_summary"):
            columns = {row["name"] for row in c.execute(f"PRAGMA table_info({table})")}
            for column in ["platform", "provider_instance", *extra.get(table, [])]:
                if column not in columns:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_push_delivery "
                  "ON push_events(platform, provider_instance, delivery_id)")
        if c.execute("PRAGMA user_version").fetchone()[0] == 0:
            migrate_repository_ids(c)
            c.execute("PRAGMA user_version = 1")


def migrate_repository_ids(c):
    # 旧版 Gitee 轮询使用数字 ID，REST 和推送实际使用 owner/repo。
    for p in c.execute("SELECT * FROM projects WHERE platform='gitee'").fetchall():
        name = p["path_with_namespace"] or ""
        if not (p["remote_id"] or "").isdigit() or "/" not in name:
            continue
        old_id = p["id"]
        project_id = _gid("gitee", p["provider_instance"], name)
        if old_id != project_id:
            c.execute("UPDATE OR IGNORE projects SET id=?, remote_id=? WHERE id=?", (project_id, name, old_id))
            c.execute("DELETE FROM projects WHERE id=?", (old_id,))
            for table in ("push_events", "commits", "commit_diffs", "code_summary"):
                c.execute(f"UPDATE OR IGNORE {table} SET project_id=? WHERE project_id=?", (project_id, old_id))
            c.execute("DELETE FROM code_summary WHERE project_id=?", (old_id,))
    for table, key in (("commits", "id"), ("commit_diffs", "commit_id")):
        rows = c.execute(f"SELECT {key}, project_id FROM {table} WHERE project_id IS NOT NULL").fetchall()
        for row in rows:
            old_id = row[key]
            if not old_id:
                continue
            commit_id = _commit_id(row["project_id"], old_id.rsplit(":", 1)[-1])
            if commit_id != old_id:
                c.execute(f"UPDATE {table} SET {key}=? WHERE {key}=?", (commit_id, old_id))


# --------------------------------------------------------------------------- #
#  GitLab API
# --------------------------------------------------------------------------- #
def now_iso():
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
#  Provider 适配层 —— 多平台 (GitLab / GitHub / Gitee)
# --------------------------------------------------------------------------- #
# ponytail: 不拆包, adapter 类都在本文件内; 一个基类 + 三个子类, 每家实现 7 个方法.
# 配置从 providers.json 读; 不存在则回退 .env 单 GitLab 实例 (旧部署零改动).


class Provider:
    """平台适配基类. 子类实现 7 个方法, 返回统一内部结构."""
    platform = ""

    def __init__(self, name, api_base, token, webhook_secret):
        self.instance_name = name
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.webhook_secret = webhook_secret

    # ---- HTTP 辅助 ----
    def _get(self, path, params=None, raw=False):
        url = f"{self.api_base}{path}"
        r = requests.get(url, headers=self._auth_headers(),
                         params=params, timeout=30, verify=VERIFY_SSL)
        r.raise_for_status()
        return r.text if raw else r.json()

    def _auth_headers(self):
        return {}  # 子类覆盖

    def _paginate(self, path, params=None, per_page=100, max_pages=100):
        params = dict(params or {})
        params["per_page"] = per_page
        out = []
        for page in count(1):
            if max_pages is not None and page > max_pages:
                break
            params["page"] = page
            data = self._get(path, params)
            if not data:
                break
            out.extend(data)
            if len(data) < per_page:
                break
        return out

    # ---- 7 个能力, 子类实现 ----
    def list_projects(self): ...           # -> [{remote_id, name, full_path, web_url, default_branch, visibility, last_activity_at}]
    def list_commits(self, remote_id, per_page=20): ...  # -> [{sha, title, message, author_name, author_email, authored_date, committed_date, web_url, additions, deletions}]
    def list_tree(self, remote_id): ...    # -> [{path, type, name}]
    def get_commit_diff(self, remote_id, sha): ...  # -> {files:[{path,diff,additions,deletions,extension,new_file,renamed_file,deleted_file}], total_additions, total_deletions} | None
    def get_file_raw(self, remote_id, path, ref): ...
    def verify_webhook(self, headers, raw_body): ...  # -> bool
    def parse_push(self, payload): ...     # -> {user_name, user_username, user_email, project_remote_id, project_name, project_web_url, ref, before, after, total_commits, commits:[...]} | None


class GitLabProvider(Provider):
    platform = "gitlab"

    def _auth_headers(self):
        return {"PRIVATE-TOKEN": self.token}

    def list_projects(self):
        ps = self._paginate("/api/v4/projects", {"membership": True})
        return [{
            "remote_id": str(p.get("id")),
            "name": p.get("name"),
            "full_path": p.get("path_with_namespace") or p.get("name"),
            "web_url": p.get("web_url"),
            "default_branch": p.get("default_branch"),
            "visibility": p.get("visibility"),
            "last_activity_at": p.get("last_activity_at"),
        } for p in ps]

    def list_commits(self, remote_id, per_page=20, ref_name=None):
        params = {"per_page": per_page}
        if ref_name:
            params["ref_name"] = ref_name
        cs = self._get(f"/api/v4/projects/{remote_id}/repository/commits", params)
        out = []
        for cm in cs:
            stats = cm.get("stats") or {}
            out.append({
                "sha": cm.get("id"),
                "title": cm.get("title"),
                "message": cm.get("message"),
                "author_name": cm.get("author_name"),
                "author_email": cm.get("author_email"),
                "authored_date": cm.get("authored_date"),
                "committed_date": cm.get("committed_date"),
                "web_url": cm.get("web_url"),
                "additions": stats.get("additions"),
                "deletions": stats.get("deletions"),
            })
        return out

    def list_tree(self, remote_id):
        items = self._paginate(f"/api/v4/projects/{remote_id}/repository/tree",
                               {"recursive": True}, max_pages=None)
        return [{"path": it.get("path"), "type": it.get("type"), "name": it.get("name")}
                for it in items]

    def get_commit_diff(self, remote_id, sha):
        try:
            diffs = self._get(f"/api/v4/projects/{remote_id}/repository/commits/{sha}/diff",
                              {"per_page": 100})
        except Exception:
            return None
        files, ta, td = [], 0, 0
        for d in diffs:
            diff_text = d.get("diff", "")
            add = sum(1 for ln in diff_text.split("\n") if ln.startswith("+") and not ln.startswith("+++"))
            dele = sum(1 for ln in diff_text.split("\n") if ln.startswith("-") and not ln.startswith("---"))
            path = d.get("new_path", d.get("old_path", ""))
            _, ext = os.path.splitext(path)
            files.append({
                "path": path, "diff": diff_text,
                "additions": add, "deletions": dele,
                "extension": ext.lower() if ext else "(none)",
                "new_file": d.get("new_file", False),
                "renamed_file": d.get("renamed_file", False),
                "deleted_file": d.get("deleted_file", False),
            })
            ta += add
            td += dele
        return {"files": files, "total_additions": ta, "total_deletions": td}

    def get_file_raw(self, remote_id, path, ref):
        return self._get(f"/api/v4/projects/{remote_id}/repository/files/{path}/raw",
                         {"ref": ref}, raw=True)

    def verify_webhook(self, headers, raw_body):
        if not self.webhook_secret:
            return False
        return headers.get("X-Gitlab-Token") == self.webhook_secret

    def parse_push(self, payload):
        if payload.get("event_name") not in ("push", "tag_push"):
            return None
        proj = payload.get("project", {})
        commits = payload.get("commits", [])
        return {
            "user_name": payload.get("user_name"),
            "user_username": payload.get("user_username"),
            "user_email": payload.get("user_email"),
            "project_remote_id": str(proj.get("id") or ""),
            "project_name": proj.get("path_with_namespace") or proj.get("name"),
            "project_web_url": proj.get("web_url"),
            "ref": payload.get("ref"),
            "before": payload.get("before"),
            "after": payload.get("after"),
            "total_commits": payload.get("total_commits_count"),
            "commits": [{
                "sha": c.get("id"), "message": c.get("message"),
                "url": c.get("url"),
                "author_name": (c.get("author") or {}).get("name"),
                "author_email": (c.get("author") or {}).get("email"),
                "timestamp": c.get("timestamp"),
                "added": c.get("added", []), "modified": c.get("modified", []),
                "removed": c.get("removed", []),
            } for c in commits],
        }



class GitHubProvider(Provider):
    platform = "github"

    def _auth_headers(self):
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"}

    def list_projects(self):
        # membership: 当前用户参与/拥有的仓库
        ps = self._paginate("/user/repos", {"affiliation": "owner,collaborator"})
        return [{
            "remote_id": p.get("full_name"),  # owner/repo 字符串
            "name": p.get("name"),
            "full_path": p.get("full_name"),
            "web_url": p.get("html_url"),
            "default_branch": p.get("default_branch"),
            "visibility": "private" if p.get("private") else "public",
            "last_activity_at": p.get("pushed_at"),
        } for p in ps]

    def list_commits(self, remote_id, per_page=20, ref_name=None):
        # remote_id = owner/repo
        params = {"per_page": per_page}
        if ref_name:
            params["sha"] = ref_name   # github 用 sha 参数指定分支
        cs = self._get(f"/repos/{remote_id}/commits", params)
        out = []
        for cm in cs:
            c = cm.get("commit", {})
            author = c.get("author", {}) or {}
            out.append({
                "sha": cm.get("sha"),
                "title": (c.get("message") or "").split("\n", 1)[0][:200],
                "message": c.get("message"),
                "author_name": author.get("name"),
                "author_email": author.get("email"),
                "authored_date": c.get("author", {}).get("date"),
                "committed_date": c.get("committer", {}).get("date"),
                "web_url": cm.get("html_url"),
                "additions": None,  # github 列表无 stats, 需另调
                "deletions": None,
            })
        return out

    def list_tree(self, remote_id):
        # 默认分支 tree, recursive
        repo = self._get(f"/repos/{remote_id}")
        ref = repo.get("default_branch", "main")
        items = self._get(f"/repos/{remote_id}/git/trees/{ref}", {"recursive": 1})
        return [{"path": it.get("path"), "type": it.get("type"), "name": it.get("path", "").split("/")[-1]}
                for it in items.get("tree", [])]

    def get_commit_diff(self, remote_id, sha):
        try:
            # 单个 commit 详情含 files[].patch
            data = self._get(f"/repos/{remote_id}/commits/{sha}")
        except Exception:
            return None
        files, ta, td = [], 0, 0
        for f in data.get("files", []):
            diff_text = f.get("patch", "")
            add = sum(1 for ln in diff_text.split("\n") if ln.startswith("+") and not ln.startswith("+++"))
            dele = sum(1 for ln in diff_text.split("\n") if ln.startswith("-") and not ln.startswith("---"))
            path = f.get("filename", "")
            _, ext = os.path.splitext(path)
            files.append({
                "path": path, "diff": diff_text,
                "additions": f.get("additions", add), "deletions": f.get("deletions", dele),
                "extension": ext.lower() if ext else "(none)",
                "new_file": f.get("status") == "added",
                "renamed_file": f.get("status") == "renamed",
                "deleted_file": f.get("status") == "removed",
            })
            ta += add
            td += dele
        return {"files": files, "total_additions": ta, "total_deletions": td}

    def get_file_raw(self, remote_id, path, ref):
        return self._get(f"/repos/{remote_id}/contents/{path}", {"ref": ref}, raw=True)

    def verify_webhook(self, headers, raw_body):
        if not self.webhook_secret:
            return False
        sig = headers.get("X-Hub-Signature-256", "")
        if not sig.startswith("sha256="):
            return False
        import hmac, hashlib
        mac = hmac.new(self.webhook_secret.encode(), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(f"sha256={mac}", sig)

    def parse_push(self, payload):
        if "ref" not in payload or "repository" not in payload:
            return None
        repo = payload.get("repository", {})
        pusher = payload.get("pusher", {}) or {}
        commits = payload.get("commits", [])
        return {
            "user_name": pusher.get("name") or (payload.get("sender") or {}).get("login"),
            "user_username": (payload.get("sender") or {}).get("login"),
            "user_email": pusher.get("email"),
            "project_remote_id": repo.get("full_name"),
            "project_name": repo.get("full_name"),
            "project_web_url": repo.get("html_url"),
            "ref": payload.get("ref"),
            "before": payload.get("before"),
            "after": payload.get("after"),
            "total_commits": payload.get("size") or len(commits),
            "commits": [{
                "sha": c.get("id"), "message": c.get("message"),
                "url": c.get("url"),
                "author_name": (c.get("author") or {}).get("name", (c.get("author") or {}).get("username")),
                "author_email": (c.get("author") or {}).get("email"),
                "timestamp": c.get("timestamp"),
                "added": c.get("added", []), "modified": c.get("modified", []),
                "removed": c.get("removed", []),
            } for c in commits],
        }


class GiteeProvider(Provider):
    platform = "gitee"

    def _auth_headers(self):
        return {"Authorization": f"token {self.token}"}

    def list_projects(self):
        ps = self._paginate("/user/repos", {"affiliation": "admin,owner"})
        return [{
            "remote_id": p["full_name"],
            "name": p.get("name"),
            "full_path": p["full_name"],
            "web_url": p.get("html_url"),
            "default_branch": p.get("default_branch"),
            "visibility": "private" if p.get("private") else "public",
            "last_activity_at": p.get("pushed_at"),
        } for p in ps if p.get("full_name")]

    def list_commits(self, remote_id, per_page=20, ref_name=None):
        # remote_id = owner/repo (Gitee commits 用 path 形式)
        params = {"per_page": per_page}
        if ref_name:
            params["sha"] = ref_name
        cs = self._get(f"/repos/{remote_id}/commits", params)
        out = []
        for cm in cs:
            c = cm.get("commit", {})
            author = c.get("author", {}) or {}
            out.append({
                "sha": cm.get("sha"),
                "title": (c.get("message") or "").split("\n", 1)[0][:200],
                "message": c.get("message"),
                "author_name": author.get("name"),
                "author_email": author.get("email"),
                "authored_date": c.get("author", {}).get("date"),
                "committed_date": c.get("committer", {}).get("date"),
                "web_url": cm.get("html_url"),
                "additions": None,
                "deletions": None,
            })
        return out

    def list_tree(self, remote_id):
        repo = self._get(f"/repos/{remote_id}")
        ref = repo.get("default_branch", "master")
        items = self._get(f"/repos/{remote_id}/git/trees/{ref}", {"recursive": 1})
        return [{"path": it.get("path"), "type": it.get("type"), "name": it.get("path", "").split("/")[-1]}
                for it in items.get("tree", [])]

    def get_commit_diff(self, remote_id, sha):
        try:
            data = self._get(f"/repos/{remote_id}/commits/{sha}")
        except Exception:
            return None
        files, ta, td = [], 0, 0
        for f in data.get("files", []):
            diff_text = f.get("patch", "")
            add = sum(1 for ln in diff_text.split("\n") if ln.startswith("+") and not ln.startswith("+++"))
            dele = sum(1 for ln in diff_text.split("\n") if ln.startswith("-") and not ln.startswith("---"))
            path = f.get("filename", "")
            _, ext = os.path.splitext(path)
            files.append({
                "path": path, "diff": diff_text,
                "additions": f.get("additions", add), "deletions": f.get("deletions", dele),
                "extension": ext.lower() if ext else "(none)",
                "new_file": f.get("status") == "added",
                "renamed_file": f.get("status") == "renamed",
                "deleted_file": f.get("status") == "removed",
            })
            ta += add
            td += dele
        return {"files": files, "total_additions": ta, "total_deletions": td}

    def get_file_raw(self, remote_id, path, ref):
        return self._get(f"/repos/{remote_id}/contents/{path}", {"ref": ref}, raw=True)

    def verify_webhook(self, headers, raw_body):
        if not self.webhook_secret:
            return False
        return headers.get("X-Gitee-Token") == self.webhook_secret

    def parse_push(self, payload):
        if "ref" not in payload or "repository" not in payload:
            return None
        repo = payload.get("repository", {})
        commits = payload.get("commits", [])
        return {
            "user_name": payload.get("user_name"),
            "user_username": payload.get("user_name"),
            "user_email": payload.get("user_email"),
            "project_remote_id": repo.get("full_name"),
            "project_name": repo.get("full_name") or repo.get("path"),
            "project_web_url": repo.get("html_url"),
            "ref": payload.get("ref"),
            "before": payload.get("before"),
            "after": payload.get("after"),
            "total_commits": payload.get("total_commits_count") or len(commits),
            "commits": [{
                "sha": c.get("id"), "message": c.get("message"),
                "url": c.get("url"),
                "author_name": (c.get("author") or {}).get("name"),
                "author_email": (c.get("author") or {}).get("email"),
                "timestamp": c.get("timestamp"),
                "added": c.get("added", []), "modified": c.get("modified", []),
                "removed": c.get("removed", []),
            } for c in commits],
        }


PROVIDER_CLASSES = {"gitlab": GitLabProvider, "github": GitHubProvider, "gitee": GiteeProvider}


def load_providers():
    """读 providers.json; 不存在则回退 .env 单 GitLab 实例 (旧部署兼容)."""
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "providers.json")
    instances = []
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as f:
                for it in json.load(f):
                    if not it.get("enabled", True):
                        continue
                    cls = PROVIDER_CLASSES.get(it.get("platform"))
                    if not cls:
                        log.warning("未知 platform: %s, 跳过", it.get("platform"))
                        continue
                    name = it["name"]
                    if not isinstance(name, str) or not name.strip() or ":" in name:
                        log.warning("provider 实例名为空或包含冒号，跳过")
                        continue
                    if any(p.platform == cls.platform and p.instance_name == name for p in instances):
                        log.warning("provider 实例重复，跳过: %s/%s", cls.platform, name)
                        continue
                    instances.append(cls(name, it["api_base"],
                                         it.get("token", ""), it.get("webhook_secret", "")))
        except Exception as e:
            log.error("providers.json 加载失败: %s", e)
    if not instances:
        # 回退: .env 单 GitLab
        gl_url = os.getenv("GITLAB_URL", "https://gitlab.example.com").rstrip("/")
        gl_token = os.getenv("GITLAB_TOKEN", "")
        gl_secret = os.getenv("WEBHOOK_SECRET", "")
        if gl_token or gl_secret:
            instances.append(GitLabProvider("gitlab-default", gl_url, gl_token, gl_secret))
            log.info("回退 .env 单 GitLab 实例")
    return instances


PROVIDERS = load_providers()


def get_provider(platform, instance_name):
    for p in PROVIDERS:
        if p.platform == platform and p.instance_name == instance_name:
            return p
    return None


# --------------------------------------------------------------------------- #
#  Webhook 接收 —— 实时捕获"谁推了 / 推了什么"
# --------------------------------------------------------------------------- #
@app.route("/webhook", methods=["POST"])
def webhook():
    raw = request.get_data()
    headers = request.headers
    event_headers = {"gitlab": "X-Gitlab-Event", "github": "X-GitHub-Event", "gitee": "X-Gitee-Event"}
    provider = next((p for p in PROVIDERS if headers.get(event_headers[p.platform])
                     and p.verify_webhook(headers, raw)), None)
    if provider is None:
        log.warning("webhook 拒绝: 无匹配 provider 或验签失败")
        abort(403)
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            abort(400)
        parsed = provider.parse_push(payload)
    except (ValueError, TypeError, AttributeError):
        abort(400)
    if parsed:
        project_remote_id = parsed["project_remote_id"]
        if not isinstance(project_remote_id, str) or not project_remote_id or ":" in project_remote_id:
            abort(400)
        if any((cm["sha"] is not None and (not isinstance(cm["sha"], str) or ":" in cm["sha"]))
               or (cm["message"] is not None and not isinstance(cm["message"], str)) for cm in parsed["commits"]):
            abort(400)
        delivery_id = None
        if provider.platform == "gitlab":
            delivery_id = headers.get("Idempotency-Key") or headers.get("X-Gitlab-Event-UUID")
        elif provider.platform == "github":
            delivery_id = headers.get("X-GitHub-Delivery")
        # shortcut: 无稳定投递标识时按请求体去重，平台提供标识后优先使用。
        delivery_key = f"id:{delivery_id}" if delivery_id else f"body:{hashlib.sha256(raw).hexdigest()}"
        store_push(provider, parsed, delivery_key)
    return jsonify(ok=True), 200


def _gid(platform, instance, remote_id):
    """全局 id: {platform}:{instance}:{remote_id}, 避免跨平台 id 冲突"""
    return f"{platform}:{instance}:{remote_id}"


def _commit_id(project_id, sha):
    return f"{project_id}:{sha}"


def store_push(provider, ev, delivery_id):
    inst = provider.instance_name
    plat = provider.platform
    proj_id = _gid(plat, inst, ev["project_remote_id"])
    commits = ev.get("commits", [])
    payload = [{
        "id": c.get("sha"),
        "message": c.get("message"),
        "url": c.get("url"),
        "author": {"name": c.get("author_name"), "email": c.get("author_email")},
        "timestamp": c.get("timestamp"),
        "added": c.get("added", []),
        "modified": c.get("modified", []),
        "removed": c.get("removed", []),
    } for c in commits]
    with db() as c:
        inserted = c.execute(
            """INSERT INTO push_events
               (received_at, user_name, user_username, user_email,
                project_id, project_name, project_web_url,
                ref, before, after, total_commits, commits_json,
                platform, provider_instance, delivery_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(platform, provider_instance, delivery_id) DO NOTHING""",
            (now_iso(), ev.get("user_name"), ev.get("user_username"),
             ev.get("user_email"), proj_id,
             ev.get("project_name"), ev.get("project_web_url"),
             ev.get("ref"), ev.get("before"), ev.get("after"),
             ev.get("total_commits"), json.dumps(payload, ensure_ascii=False),
             plat, inst, delivery_id))
        if not inserted.rowcount:
            return
        for cm in commits:
            if not cm.get("sha"):
                continue
            cid = _commit_id(proj_id, cm["sha"])
            c.execute(
                """INSERT OR IGNORE INTO commits
                   (id, project_id, project_name, author_name, author_email,
                    authored_date, committed_date, title, message, web_url,
                    additions, deletions, fetched_at, platform, provider_instance)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cid, proj_id, ev.get("project_name"),
                 cm.get("author_name"), cm.get("author_email"),
                 cm.get("timestamp"), cm.get("timestamp"),
                 (cm.get("message") or "").split("\n", 1)[0][:200],
                 cm.get("message"), cm.get("url"),
                 None, None, now_iso(), plat, inst))
    diff_requested.set()
    log.info("push 入库: %s -> %s (%d commits)",
             ev.get("user_name"), ev.get("project_name"), len(commits))


# --------------------------------------------------------------------------- #
#  API 轮询 —— 补全"代码库有什么" + 历史"推了什么"
# --------------------------------------------------------------------------- #
def poll_loop():
    time.sleep(5)
    while True:
        try:
            sync_projects()
        except Exception:
            log.exception("轮询失败")
        time.sleep(POLL_MINUTES * 60)


def diff_loop():
    while True:
        diff_requested.wait(POLL_MINUTES * 60)
        diff_requested.clear()
        try:
            fetch_recent_diffs()
        except Exception:
            log.exception("补抓 diff 失败")


def sync_projects():
    threads = [threading.Thread(target=_sync_one_provider, args=(p,), daemon=True) for p in PROVIDERS if p.token]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def _sync_one_provider(provider):
    inst, plat = provider.instance_name, provider.platform
    try:
        projects = provider.list_projects()
    except Exception as e:
        log.error("拉取项目列表失败 %s/%s: %s", plat, inst, e)
        return
    fetched = now_iso()
    try:
        with db() as c:
            for p in projects:
                gid = _gid(plat, inst, p["remote_id"])
                c.execute(
                    """INSERT OR REPLACE INTO projects
                       (id, name, path_with_namespace, web_url, default_branch,
                        visibility, last_activity_at, fetched_at,
                        platform, provider_instance, remote_id)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (gid, p["name"], p["full_path"], p["web_url"],
                     p["default_branch"], p["visibility"], p["last_activity_at"],
                     fetched, plat, inst, p["remote_id"]))
        log.info("同步 %s/%s: %d 个项目", plat, inst, len(projects))
        sync_recent_commits(provider, projects, per_project=20)
        diff_requested.set()
        scan_changed_projects(provider, fetched)
    except Exception as e:
        log.error("同步 %s/%s 失败: %s", plat, inst, e)


def sync_recent_commits(provider, projects, per_project=20):
    inst, plat = provider.instance_name, provider.platform
    fetched = now_iso()
    for p in projects:
        gid = _gid(plat, inst, p["remote_id"])
        refs = [p.get("default_branch")]
        if plat == "gitlab":
            refs.extend(ref for ref in ("main", "develop") if ref not in refs)
        commits = {}
        for ref in refs:
            try:
                for cm in provider.list_commits(p["remote_id"], per_page=per_project, ref_name=ref):
                    if cm.get("sha"):
                        commits.setdefault(cm["sha"], cm)
            except requests.HTTPError as e:
                if ref != refs[0] and e.response is not None and e.response.status_code == 404:
                    continue
                log.warning("拉取提交失败 %s %s: %s", gid, ref or "默认分支", e)
            except Exception as e:
                log.warning("拉取提交失败 %s %s: %s", gid, ref or "默认分支", e)
        with db() as c:
            for cm in commits.values():
                cid = _commit_id(gid, cm["sha"])
                c.execute(
                    """INSERT INTO commits
                       (id, project_id, project_name, author_name, author_email,
                        authored_date, committed_date, title, message, web_url,
                        additions, deletions, fetched_at, platform, provider_instance)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET
                         project_name=excluded.project_name,
                         author_name=COALESCE(excluded.author_name, commits.author_name),
                         author_email=COALESCE(excluded.author_email, commits.author_email),
                         authored_date=COALESCE(excluded.authored_date, commits.authored_date),
                         committed_date=COALESCE(excluded.committed_date, commits.committed_date),
                         title=COALESCE(excluded.title, commits.title),
                         message=COALESCE(excluded.message, commits.message),
                         web_url=COALESCE(excluded.web_url, commits.web_url),
                         additions=COALESCE(excluded.additions, commits.additions),
                         deletions=COALESCE(excluded.deletions, commits.deletions),
                         fetched_at=excluded.fetched_at""",
                    (cid, gid, p["full_path"], cm["author_name"], cm["author_email"],
                     cm["authored_date"], cm["committed_date"], cm["title"],
                     cm["message"], cm["web_url"], cm["additions"], cm["deletions"],
                     fetched, plat, inst))
    log.info("同步 %s/%s 的最近提交", plat, inst)


def scan_changed_projects(provider, fetched):
    with db() as c:
        projects = c.execute(
            """SELECT p.id, p.remote_id, p.path_with_namespace, p.last_activity_at
               FROM projects p LEFT JOIN code_summary s ON s.project_id=p.id
               WHERE p.platform=? AND p.provider_instance=? AND p.fetched_at=?
               AND (s.project_id IS NULL OR s.activity_at IS NOT p.last_activity_at
                    OR (p.last_activity_at IS NULL AND datetime(s.scanned_at) < datetime('now','-1 day')))""",
            (provider.platform, provider.instance_name, fetched)).fetchall()
    for p in projects:
        try:
            ext_counts = {}
            for item in provider.list_tree(p["remote_id"]):
                if item.get("type") == "blob":
                    ext = os.path.splitext(item["path"])[1].lower() or "(none)"
                    ext_counts[ext] = ext_counts.get(ext, 0) + 1
            with db() as c:
                c.execute(
                    """INSERT OR REPLACE INTO code_summary
                       (project_id, project_name, total_files, extensions_json, scanned_at,
                        platform, provider_instance, activity_at) VALUES (?,?,?,?,?,?,?,?)""",
                    (p["id"], p["path_with_namespace"], sum(ext_counts.values()),
                     json.dumps(ext_counts, ensure_ascii=False), now_iso(),
                     provider.platform, provider.instance_name, p["last_activity_at"]))
        except Exception as e:
            log.warning("代码扫描失败 %s: %s", p["id"], e)
        time.sleep(1)


# --------------------------------------------------------------------------- #
#  Commit Diff 抓取 —— 扫描别人 commit 代码
# --------------------------------------------------------------------------- #
# ponytail: 内存缓存完整 diff, 列表展示用截断版, AI 审阅/详情用完整版
_diff_cache = {}


def _resolve_provider_for_project(project_id):
    """从全局 project_id (platform:instance:remote_id) 反查 provider 与 remote_id"""
    parts = project_id.split(":", 2)
    if len(parts) != 3:
        return None, project_id
    plat, inst, remote_id = parts
    return get_provider(plat, inst), remote_id


def fetch_full_commit_diff(project_id, commit_id):
    """获取单个 commit 的完整 diff(带内存缓存). project_id/commit_id 均为全局 id."""
    if commit_id in _diff_cache:
        return _diff_cache[commit_id]
    provider, remote_id = _resolve_provider_for_project(project_id)
    sha = commit_id.rsplit(":", 1)[-1]
    if not provider:
        return None
    result = provider.get_commit_diff(remote_id, sha)
    if result:
        _diff_cache[commit_id] = result
    return result


def fetch_commit_diff(provider, remote_id, sha):
    """列表展示版: 每个 diff 截断到 500 字符(省存储). 用 provider+remote_id+sha 直调."""
    full = provider.get_commit_diff(remote_id, sha)
    if not full:
        return None
    return {
        "files": [{**f, "diff": f["diff"][:500]} for f in full["files"]],
        "total_additions": full["total_additions"],
        "total_deletions": full["total_deletions"],
    }


def store_commit_diff(commit_id, project_id, author_name, author_email, title, diff_result,
                platform=None, provider_instance=None):
    if not diff_result:
        return
    with db() as c:
        c.execute(
            """INSERT OR REPLACE INTO commit_diffs
               (commit_id, project_id, author_name, author_email, title,
                files_changed, total_additions, total_deletions, diff_detail,
                is_push_event, fetched_at, platform, provider_instance)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (commit_id, project_id, author_name, author_email, title or "",
             len(diff_result["files"]), diff_result["total_additions"],
             diff_result["total_deletions"],
             json.dumps(diff_result["files"], ensure_ascii=False),
             1 if title else 0, now_iso(), platform, provider_instance))


def fetch_recent_diffs():
    scopes = [(p.platform, p.instance_name) for p in PROVIDERS if p.token]
    if not scopes:
        return
    placeholders = ", ".join(["(?, ?)"] * len(scopes))
    params = tuple(value for scope in scopes for value in scope)
    with db() as c:
        pending = c.execute(
            f"""SELECT c.id, c.project_id, c.author_name, c.author_email, c.title,
                   c.platform, c.provider_instance
               FROM commits c LEFT JOIN commit_diffs d ON c.id=d.commit_id
               WHERE d.commit_id IS NULL
                 AND (c.platform, c.provider_instance) IN (VALUES {placeholders})
               ORDER BY c.diff_attempted_at, c.committed_date DESC, c.id
               LIMIT 100""", params).fetchall()
    filled = 0
    for row in pending:
        provider, remote_id = _resolve_provider_for_project(row["project_id"] or "")
        if provider and provider.token and remote_id:
            try:
                diff = fetch_commit_diff(provider, remote_id, row["id"].rsplit(":", 1)[-1])
                if diff is not None:
                    store_commit_diff(row["id"], row["project_id"], row["author_name"], row["author_email"],
                                      row["title"], diff, row["platform"], row["provider_instance"])
                    filled += 1
                    continue
            except Exception as e:
                log.warning("拉取 diff 失败 %s: %s", row["id"], e)
            finally:
                time.sleep(0.5)
        with db() as c:
            c.execute("UPDATE commits SET diff_attempted_at=? WHERE id=?", (now_iso(), row["id"]))
    if filled:
        log.info("补全了 %d 个 commit 的 diff", filled)


# --------------------------------------------------------------------------- #
#  AI 代码审阅 —— 项目级 / commit 级上下文 + 流式对话
# --------------------------------------------------------------------------- #
def build_project_context(project_id):
    """构建单个项目的 AI 上下文: 元信息 + 代码结构 + 文件树 + README + 最近提交"""
    with db() as c:
        p = c.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        s = c.execute("SELECT * FROM code_summary WHERE project_id=?", (project_id,)).fetchone()
        commits = c.execute(
            "SELECT title, author_name, committed_date FROM commits WHERE project_id=? "
            "ORDER BY committed_date DESC LIMIT 10", (project_id,)).fetchall()
    if not p:
        return None
    ctx = f"## 项目: {p['path_with_namespace']}\n"
    ctx += f"- 默认分支: {p['default_branch']}\n- 可见性: {p['visibility']}\n"
    ctx += f"- 最后活动: {p['last_activity_at']}\n\n"
    if s:
        try:
            langs = json.loads(s["extensions_json"])
        except Exception:
            langs = {}
        ctx += f"## 代码结构(共 {s['total_files']} 个文件)\n"
        for ext, cnt in sorted(langs.items(), key=lambda x: -x[1])[:15]:
            ctx += f"- {ext}: {cnt}\n"
    # 文件树(前 80 个路径, 让 AI 理解项目结构)
    prov, remote_id = _resolve_provider_for_project(project_id)
    if prov:
        try:
            tree = prov.list_tree(remote_id)
            paths = [it["path"] for it in tree if it.get("type") == "blob"]
            ctx += f"\n## 文件列表(共 {len(paths)} 个, 展示前 80 个)\n"
            ctx += "\n".join(paths[:80])
        except Exception as e:
            ctx += f"\n(文件树获取失败: {e})\n"
        # 默认分支 README
        if p["default_branch"]:
            for rname in ("README.md", "readme.md", "README.rst", "README"):
                try:
                    txt = prov.get_file_raw(remote_id, rname, p["default_branch"])
                    ctx += f"\n\n## {rname}\n{txt[:3000]}"
                    break
                except Exception:
                    continue
    if commits:
        ctx += "\n\n## 最近提交\n"
        for cm in commits:
            ctx += f"- [{(cm['committed_date'] or '')[:10]}] {cm['author_name']}: {cm['title']}\n"
    return ctx


def build_commit_context(commit_id):
    """构建单个 commit 的 AI 上下文: 元信息 + 完整 message + 完整 diff"""
    with db() as c:
        cm = c.execute("SELECT * FROM commits WHERE id=?", (commit_id,)).fetchone()
    if not cm:
        return f"提交 {commit_id} 不存在"
    ctx = f"## 提交: {cm['title']}\n"
    ctx += f"- 作者: {cm['author_name']} <{cm['author_email']}>\n"
    ctx += f"- 时间: {cm['committed_date']}\n"
    ctx += f"- 完整提交信息:\n{cm['message']}\n\n"
    diff = fetch_full_commit_diff(cm["project_id"], commit_id)
    if not diff:
        ctx += "(diff 获取失败)\n"
        return ctx
    ctx += f"## 完整 Diff(共 {len(diff['files'])} 个文件, +{diff['total_additions']}/-{diff['total_deletions']})\n"
    total = 0
    for f in diff["files"]:
        if total > 60000:  # ponytail: 简单上限防爆 token, 多了截断
            ctx += f"\n(剩余文件 diff 已截断...)\n"
            break
        ctx += f"\n### {f['path']} (+{f['additions']}/-{f['deletions']})\n```diff\n{f['diff']}\n```\n"
        total += len(f["diff"])
    return ctx


def get_ai_config():
    """只在部署指定的上游使用其 Key 与已保存的模型。"""
    url = http_url(AI_BASE_URL) if "?" not in AI_BASE_URL and "#" not in AI_BASE_URL else ""
    base = {"url": url, "format": "openai", "key": AI_API_KEY if url else "",
            "models": AI_MODELS, "default_model": AI_MODELS[0] if AI_MODELS else ""}
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE key='ai_config'").fetchone()
    if row and url:
        try:
            cfg = json.loads(row["value"])
        except (ValueError, TypeError):
            log.warning("已保存的 AI 配置格式无效")
            return base
        stored_url = cfg.get("url") if isinstance(cfg, dict) else None
        if isinstance(stored_url, str) and stored_url.rstrip("/") == url:
            for key in ("format", "key", "models", "default_model"):
                if cfg.get(key):
                    base[key] = cfg[key]
    return base


def update_ai_config(body):
    cfg = get_ai_config()
    url = body.get("url", cfg["url"])
    fmt = body.get("format", cfg["format"])
    key = body.get("key", "")
    if not cfg["url"]:
        return None, "请先在部署配置中填写 AI_BASE_URL"
    if not isinstance(url, str) or url.strip().rstrip("/") != cfg["url"]:
        return None, "AI 地址由部署配置决定"
    if fmt not in ("openai", "anthropic") or not isinstance(key, str) or "\r" in key or "\n" in key:
        return None, "接口格式或 API Key 无效"
    cfg["format"] = fmt
    if key.strip():
        cfg["key"] = key.strip()
    return cfg, None


def save_ai_config(cfg):
    stored = dict(cfg)
    if stored["key"] == AI_API_KEY:
        stored.pop("key")
    with db() as c:
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('ai_config', ?)",
                  (json.dumps(stored, ensure_ascii=False),))


def check_ai_response(response):
    response.raise_for_status()
    if not 200 <= response.status_code < 300:
        raise requests.HTTPError("AI 上游返回非成功状态", response=response)


def scan_ai_models(url, key, fmt):
    """拉上游 /models 列表. openai: Bearer; anthropic: x-api-key + version."""
    url = (url or "").rstrip("/")
    headers = {"Content-Type": "application/json"}
    if fmt == "anthropic":
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
    else:
        headers["Authorization"] = f"Bearer {key}"
    with requests.get(f"{url}/models", headers=headers, timeout=20, allow_redirects=False) as r:
        check_ai_response(r)
        data = r.json()
    items = data.get("data") if isinstance(data, dict) else data
    models = []
    for it in (items or []):
        mid = (it.get("id") or it.get("name")) if isinstance(it, dict) else it
        if mid:
            models.append(str(mid))
    seen, out = set(), []
    for m in models:
        if m not in seen:
            seen.add(m)
            out.append(m)
    return out


def ai_stream(messages, model, cfg):
    """转发上游 SSE, 逐 token 吐给前端. openai / anthropic 归一化成同一输出."""
    url = (cfg.get("url") or "").rstrip("/")
    key = cfg.get("key") or ""
    fmt = cfg.get("format") or "openai"
    if not url or not key:
        yield f"data: {json.dumps({'error': '未配置 AI URL 或 Key, 请在 AI 设置里配置'}, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
        return
    try:
        if fmt == "anthropic":
            yield from _anthropic_stream(url, key, messages, model)
        else:
            yield from _openai_stream(url, key, messages, model)
    except Exception as e:
        log.warning("AI 请求失败: %s", type(e).__name__)
        yield f"data: {json.dumps({'error': 'AI 请求失败，请检查上游服务及配置'}, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"


def _openai_stream(url, key, messages, model):
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    payload = {"model": model, "messages": messages, "stream": True}
    with requests.post(f"{url}/chat/completions", headers=headers, json=payload,
                       stream=True, timeout=120, allow_redirects=False) as r:
        check_ai_response(r)
        for line in r.iter_lines():
            if not line:
                continue
            line = line.decode("utf-8", errors="replace")
            if not line.startswith("data: "):
                continue
            data = line[6:]
            if data.strip() == "[DONE]":
                yield "data: [DONE]\n\n"
                return
            try:
                chunk = json.loads(data)
                delta = (chunk.get("choices") or [{}])[0].get("delta", {})
                content = delta.get("content")
                if content:
                    yield f"data: {json.dumps({'content': content}, ensure_ascii=False)}\n\n"
            except json.JSONDecodeError:
                continue


def _anthropic_stream(url, key, messages, model):
    # anthropic: system 抽到顶层, messages 只留 user/assistant, 必填 max_tokens
    system = ""
    msgs = []
    for m in messages:
        if m.get("role") == "system":
            system += (m.get("content") or "") + "\n"
        elif m.get("role") in ("user", "assistant"):
            msgs.append({"role": m["role"], "content": m.get("content") or ""})
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01",
               "Content-Type": "application/json"}
    payload = {"model": model, "messages": msgs, "max_tokens": 4096, "stream": True}
    if system.strip():
        payload["system"] = system.strip()
    with requests.post(f"{url}/messages", headers=headers, json=payload,
                       stream=True, timeout=120, allow_redirects=False) as r:
        check_ai_response(r)
        for line in r.iter_lines():
            if not line:
                continue
            line = line.decode("utf-8", errors="replace")
            if not line.startswith("data: "):
                continue
            data = line[6:]
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            etype = chunk.get("type")
            if etype == "content_block_delta":
                text = (chunk.get("delta") or {}).get("text")
                if text:
                    yield f"data: {json.dumps({'content': text}, ensure_ascii=False)}\n\n"
            elif etype == "message_stop":
                yield "data: [DONE]\n\n"
                return
        yield "data: [DONE]\n\n"


# --------------------------------------------------------------------------- #
#  看板
# --------------------------------------------------------------------------- #
app.jinja_env.filters["from_json"] = json.loads
app.jinja_env.filters["http_url"] = http_url


def provider_filter(alias=""):
    scope = request.args.get("provider", "")
    if not scope:
        return "1=1", ()
    platform, _, instance = scope.partition(":")
    if get_provider(platform, instance) is None:
        abort(400, description="未知的仓库实例")
    return f"{alias}platform=? AND {alias}provider_instance=?", (platform, instance)


@app.route("/")
def dashboard():
    where, params = provider_filter()
    diff_where, _ = provider_filter("d.")
    pages = {}

    def page(c, name, sql, size):
        number = max(1, min(request.args.get(name, 1, type=int), 10**12))
        rows = c.execute(sql + " LIMIT ? OFFSET ?", (*params, size + 1, (number - 1) * size)).fetchall()
        pages[name] = {"number": number, "more": len(rows) > size}
        return rows[:size]

    with db() as c:
        pushes = page(c, "pushes", f"SELECT * FROM push_events WHERE {where} ORDER BY id DESC", 50)
        projects = page(c, "projects", f"SELECT * FROM projects WHERE {where} "
                        "ORDER BY last_activity_at DESC, id", 300)
        summaries = page(c, "summaries", f"SELECT * FROM code_summary WHERE {where} "
                         "ORDER BY total_files DESC, project_id", 200)
        diffs = page(c, "diffs", f"""SELECT d.*, COALESCE(c.project_name, p.path_with_namespace) project_name,
                    c.committed_date, c.authored_date
               FROM commit_diffs d LEFT JOIN commits c ON d.commit_id=c.id
               LEFT JOIN projects p ON d.project_id=p.id
               WHERE {diff_where} ORDER BY COALESCE(c.committed_date, d.fetched_at) DESC, d.commit_id""", 50)
        top = c.execute(f"""SELECT MAX(author_name) author_name, author_email, COUNT(*) cnt
               FROM commits WHERE {where} AND author_email IS NOT NULL AND author_email != ''
               GROUP BY author_email ORDER BY cnt DESC, author_email LIMIT 10""", params).fetchall()
        ch = c.execute(f"""SELECT date(committed_date) d, COUNT(*) n FROM commits
               WHERE {where} AND date(committed_date) >= date('now','-39 days')
               GROUP BY date(committed_date) ORDER BY d""", params).fetchall()
        lang_counts = {}
        lrows = c.execute(f"SELECT extensions_json FROM code_summary WHERE {where} "
                          "AND extensions_json IS NOT NULL", params)
        for row in lrows:
            try:
                items = json.loads(row["extensions_json"]).items()
            except (ValueError, AttributeError):
                continue
            for ext, cnt in items:
                if isinstance(cnt, int) and cnt > 0:
                    lang_counts[ext] = lang_counts.get(ext, 0) + cnt
        counts = {label: c.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]
                  for label, table in (("projects", "projects"), ("scanned", "code_summary"), ("diffs", "commit_diffs"))}
    stats = {
        "commit_history": [[r["d"], r["n"]] for r in ch],
        "langs": sorted(lang_counts.items(), key=lambda x: (-x[1], x[0])),
        "counts": counts,
    }
    tab = request.args.get("tab", "overview")
    if tab not in ("overview", "pushes", "repos", "commits"):
        tab = "overview"
    ai = get_ai_config()
    return render_template("dashboard.html", providers=PROVIDERS, pushes=pushes,
                           projects=projects, top=top, summaries=summaries, diffs=diffs,
                           stats=stats, pages=pages, scope=request.args.get("provider", ""),
                           tab=tab, ai_models=ai["models"], ai_default_model=ai["default_model"])


@app.route("/health")
def health():
    return jsonify(ok=True)


@app.route("/api/events")
def api_events():
    where, params = provider_filter()
    with db() as c:
        rows = c.execute(f"SELECT * FROM push_events WHERE {where} ORDER BY id DESC LIMIT 100", params).fetchall()
    return jsonify([dict(r) for r in rows])


# --------------------------------------------------------------------------- #
#  提交 diff 刷新 API —— 手动触发补全最新 diff
# --------------------------------------------------------------------------- #
@app.route("/api/commits/refresh-diffs", methods=["POST"])
def api_refresh_diffs():
    diff_requested.set()
    return jsonify(ok=True, msg="已请求后台补抓 diff")


# --------------------------------------------------------------------------- #
#  贡献者提交 API —— 按人钻取查看最近提交
# --------------------------------------------------------------------------- #
@app.route("/api/contributors")
def api_contributors():
    """返回全部贡献者(按提交数降序), 支持分页"""
    try:
        limit = max(1, min(int(request.args.get("limit", 200)), 500))
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        return jsonify(error="limit/offset 必须为整数"), 400
    where, params = provider_filter()
    with db() as c:
        total = c.execute(f"SELECT COUNT(DISTINCT author_email) FROM commits WHERE {where} AND author_email != ''",
                          params).fetchone()[0]
        rows = c.execute(
            f"""SELECT author_email, MAX(author_name) author_name, COUNT(*) cnt
               FROM commits WHERE {where} AND author_email != ''
               GROUP BY author_email ORDER BY cnt DESC, author_email
               LIMIT ? OFFSET ?""",
            (*params, limit, offset)).fetchall()
    items = [{"email": r["author_email"], "name": r["author_name"], "count": r["cnt"]}
            for r in rows]
    return jsonify(items=items, total=total, limit=limit, offset=offset)


@app.route("/api/contributors/commits")
def api_contributor_commits():
    """按 author_email 查该人最近提交(默认 30 天, 每次 20 条)"""
    from datetime import timedelta
    email = (request.args.get("email") or "").strip()
    try:
        limit = max(1, min(int(request.args.get("limit", 20)), 100))
        offset = max(0, int(request.args.get("offset", 0)))
        days = max(1, min(int(request.args.get("days", 30)), 3650))
    except ValueError:
        return jsonify(error="limit/offset/days 必须为整数"), 400
    where, params = provider_filter("c.")
    if not email:
        return jsonify(email="", name="", items=[], total=0, limit=limit, offset=offset)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with db() as c:
        total = c.execute(f"SELECT COUNT(*) FROM commits c WHERE {where} AND c.author_email=? AND c.committed_date >= ?",
                          (*params, email, cutoff)).fetchone()[0]
        rows = c.execute(
            f"""SELECT c.id, c.title, c.project_name, c.project_id, c.author_name,
                      c.committed_date, d.total_additions, d.total_deletions, d.files_changed
               FROM commits c LEFT JOIN commit_diffs d ON c.id=d.commit_id
               WHERE {where} AND c.author_email=? AND c.committed_date >= ?
               ORDER BY c.committed_date DESC, c.id LIMIT ? OFFSET ?""",
            (*params, email, cutoff, limit, offset)).fetchall()
        name_row = rows[0] if rows else c.execute(f"SELECT c.author_name FROM commits c WHERE {where} AND c.author_email=? "
                                                  "ORDER BY c.committed_date DESC LIMIT 1", (*params, email)).fetchone()
    items = [{
        "id": r["id"], "title": r["title"],
        "project_name": r["project_name"], "project_id": r["project_id"],
        "committed_date": r["committed_date"],
        "additions": r["total_additions"], "deletions": r["total_deletions"],
        "files_changed": r["files_changed"],
    } for r in rows]
    return jsonify(email=email, name=(name_row["author_name"] if name_row else ""),
                   items=items, total=total, limit=limit, offset=offset)


# --------------------------------------------------------------------------- #
#  AI / diff 详情 API
# --------------------------------------------------------------------------- #
@app.route("/api/ai/models")
def api_ai_models():
    cfg = get_ai_config()
    return jsonify(models=cfg["models"], default=cfg["default_model"] or None)


@app.route("/api/ai/config")
def api_ai_config():
    """返回当前 AI 配置 (key 不外泄, 只回 has_key)"""
    cfg = get_ai_config()
    return jsonify(url=cfg["url"], format=cfg["format"], has_key=bool(cfg["key"]),
                   models=cfg["models"], default=cfg["default_model"])


@app.route("/api/ai/config", methods=["POST"])
def api_ai_config_save():
    cfg, error = update_ai_config(json_object())
    if error:
        return jsonify(error=error), 400
    save_ai_config(cfg)
    return jsonify(ok=True)


@app.route("/api/ai/models/scan", methods=["POST"])
def api_ai_models_scan():
    cfg, error = update_ai_config(json_object())
    if error:
        return jsonify(error=error), 400
    if not cfg["key"]:
        return jsonify(error="未配置 AI Key"), 400
    try:
        models = scan_ai_models(cfg["url"], cfg["key"], cfg["format"])
    except (requests.RequestException, ValueError):
        log.warning("AI 模型扫描失败", exc_info=True)
        return jsonify(error="扫描失败，请检查配置的 AI 服务"), 502
    if not models:
        return jsonify(error="未扫描到任何模型, 检查 URL / 格式 / Key 是否匹配"), 502
    cfg.update({"models": models, "default_model": models[0]})
    save_ai_config(cfg)
    log.info("AI 模型扫描: 命中 %d 个 (%s)", len(models), cfg["format"])
    return jsonify(models=models, default=models[0])


@app.route("/api/commits/<path:commit_id>/diff")
def api_commit_diff(commit_id):
    """完整 diff(前端详情弹窗用, 带内存缓存)"""
    with db() as c:
        row = c.execute("SELECT project_id FROM commits WHERE id=?", (commit_id,)).fetchone()
        if not row:
            row = c.execute("SELECT project_id FROM commit_diffs WHERE commit_id=?", (commit_id,)).fetchone()
        if not row and commit_id.count(":") == 2:
            platform, instance, sha = commit_id.split(":", 2)
            suffix = ":" + sha
            params = (platform, instance, -len(suffix), suffix)
            matches = c.execute("""SELECT id, project_id FROM commits
                   WHERE platform=? AND provider_instance=? AND substr(id, ?)=?
                   UNION SELECT commit_id, project_id FROM commit_diffs
                   WHERE platform=? AND provider_instance=? AND substr(commit_id, ?)=? LIMIT 2""",
                (*params, *params)).fetchall()
            if len(matches) > 1:
                return jsonify(error="该提交属于多个仓库，请从看板选择仓库"), 409
            if matches:
                row = matches[0]
                commit_id = row["id"]
    if not row:
        return jsonify(error="commit 不存在"), 404
    diff = fetch_full_commit_diff(row["project_id"], commit_id)
    if not diff:
        return jsonify(error="diff 获取失败"), 502
    return jsonify(commit_id=commit_id, project_id=row["project_id"], **diff)


@app.route("/api/projects/<path:project_id>/context")
def api_project_context(project_id):
    """预览将发送给 AI 的项目上下文"""
    context = build_project_context(project_id)
    if context is None:
        return jsonify(error="项目不存在"), 404
    return jsonify(project_id=project_id, context=context)


@app.route("/api/ai/chat", methods=["POST"])
def api_ai_chat():
    body = json_object()
    cfg = get_ai_config()
    models = cfg["models"]
    model = body.get("model") or cfg["default_model"]
    if models and model not in models:
        model = cfg["default_model"]
    context_type = body.get("context_type")
    context_id = body.get("context_id")
    user_msg = body.get("message")
    history = body.get("history", [])
    if not isinstance(user_msg, str) or not user_msg.strip():
        return jsonify(error="message 不能为空"), 400
    if not isinstance(history, list) or (context_id is not None and not isinstance(context_id, str)):
        return jsonify(error="history 或 context_id 的格式无效"), 400
    if not cfg["key"]:
        return jsonify(error="未配置 AI 地址或 Key"), 503

    context_text = ""
    try:
        if context_type == "project" and context_id:
            context_text = build_project_context(context_id)
        elif context_type == "commit" and context_id:
            context_text = build_commit_context(context_id)
    except Exception as e:
        log.error("构建 AI 上下文失败: %s", e)
        context_text = f"(上下文构建失败: {e})"

    messages = [{"role": "system", "content":
        "你是专业的代码审阅助手, 帮助用户审阅 GitLab 代码库和提交。"
        "请基于提供的上下文回答问题, 给出清晰、专业的中文分析、风险点和改进建议。"
        + (f"\n\n以下是相关代码上下文:\n\n{context_text}" if context_text else "")}]
    for h in history[-20:]:
        if isinstance(h, dict) and h.get("role") in ("user", "assistant") and isinstance(h.get("content"), str):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_msg.strip()})

    log.info("AI 审阅: model=%s context=%s/%s", model, context_type, context_id)
    return Response(stream_with_context(ai_stream(messages, model, cfg)),
                    mimetype="text/event-stream")


# --------------------------------------------------------------------------- #
# 启动初始化: gunicorn (app:app) 和 python app.py 都会走到这里
# shortcut: 同一 SQLite 部署使用一个 Web worker，后台只运行一份。
init_db()
if PROVIDERS:
    threading.Thread(target=poll_loop, daemon=True).start()
    threading.Thread(target=diff_loop, daemon=True).start()
else:
    log.warning("未配置仓库实例，可使用 providers.json 或 .env")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, threaded=True)
