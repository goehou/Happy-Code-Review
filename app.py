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
import re
import secrets
import os
import sqlite3
import json
import threading
import time
import logging
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from itertools import count
from urllib.parse import urlsplit

from flask import (Flask, request, jsonify, abort, flash, g, redirect, render_template,
                   Response, session, stream_with_context, url_for)
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash
from dotenv import load_dotenv
import requests

load_dotenv()

POLL_MINUTES   = max(1, int(os.getenv("POLL_MINUTES", "15")))
PORT           = int(os.getenv("PORT", "5000"))
DB_PATH        = os.getenv("DB_PATH", "gitlab_monitor.db")
VERIFY_SSL     = os.getenv("VERIFY_SSL", "true").lower() == "true"
DASHBOARD_ADMIN_PASSWORD = os.getenv("DASHBOARD_ADMIN_PASSWORD", "")
DASHBOARD_SESSION_KEY = os.getenv("DASHBOARD_SESSION_KEY", "")

AI_BASE_URL = os.getenv("AI_BASE_URL", "").strip().rstrip("/")
AI_API_KEY  = os.getenv("AI_API_KEY", "")
AI_MODELS   = [m.strip() for m in os.getenv("AI_MODELS", "GLM-5.2,DeepSeek-V4").split(",") if m.strip()]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gitlab-monitor")

app = Flask(__name__)
app.config.update(
    SECRET_KEY=DASHBOARD_SESSION_KEY if len(DASHBOARD_SESSION_KEY) >= 32 else None,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    SESSION_COOKIE_NAME="happy_review_session",
    SESSION_COOKIE_SECURE=os.getenv("DASHBOARD_SECURE_COOKIE", "true").lower() != "false",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_REFRESH_EACH_REQUEST=False,
)
diff_requested = threading.Event()


def admin_session_signature():
    return hmac.new(app.secret_key.encode(), DASHBOARD_ADMIN_PASSWORD.encode(), hashlib.sha256).hexdigest()


@app.template_global()
def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def matching_token(value, expected):
    return bool(expected and isinstance(value, str) and hmac.compare_digest(value.encode(), expected.encode()))


STATIC_DIR = os.path.join(app.root_path, "static")


def _asset_version(filename):
    """用 mtime + size 做缓存失效标记，文件改动即换版本。"""
    try:
        st = os.stat(os.path.join(STATIC_DIR, filename))
    except OSError:
        return "0"
    return f"{int(st.st_mtime):x}-{st.st_size:x}"


@app.template_global()
def asset_url(filename):
    return url_for("static", filename=filename, v=_asset_version(filename))


@app.before_request
def authorize_dashboard():
    endpoint = request.endpoint
    if endpoint in (None, "webhook", "health", "static"):
        return
    if not app.secret_key:
        return jsonify(error="请配置至少 32 个字符的 DASHBOARD_SESSION_KEY"), 503
    g.dashboard_admin = bool(DASHBOARD_ADMIN_PASSWORD and matching_token(session.get("admin"), admin_session_signature()))
    g.user = None
    if not g.dashboard_admin and "user_id" in session:
        with db() as c:
            g.user = c.execute("SELECT id, email FROM users WHERE id=? AND enabled=1 AND session_version=?",
                               (session["user_id"], session.get("version"))).fetchone()
        if g.user is None:
            session.clear()
    if endpoint not in ("login", "register") and not (g.dashboard_admin or g.user):
        if request.path.startswith("/api/"):
            return jsonify(error="请登录看板"), 401
        return redirect(url_for("login"))
    if endpoint in ("site_accounts", "api_ai_config", "api_ai_config_save", "api_ai_models_scan", "api_refresh_diffs"):
        if not g.dashboard_admin:
            abort(403)
    if request.method == "POST":
        if request.path.startswith("/api/") and not request.is_json:
            return jsonify(error="请使用 application/json"), 415
        token = request.headers.get("X-CSRF-Token") if request.is_json else request.form.get("csrf_token")
        if not matching_token(token, session.get("csrf")):
            abort(403, description="页面会话已过期，请重新打开页面")


@app.errorhandler(HTTPException)
def api_error(error):
    if request.path.startswith("/api/"):
        response = error.get_response()
        response.data = app.json.dumps({"error": error.description})
        response.content_type = "application/json"
        return response
    return error


@app.after_request
def prevent_private_caching(response):
    if request.endpoint == "static":
        # URL 上带 asset_url() 的版本串，文件一改版本就变，可以长期缓存。
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response
    if request.endpoint not in ("health", "webhook"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


def access_page(view, **data):
    return render_template("dashboard.html", access_view=view, **data)


def normalized_email(value):
    email = (value or "").strip().casefold()
    return email if len(email) <= 254 and re.fullmatch(r"[^\s@]+@[^\s@]+", email) else None


def password_problem(password):
    return None if isinstance(password, str) and 12 <= len(password) <= 128 else "密码需为 12–128 个字符"


def create_local_user(email, password):
    with db() as c:
        created = c.execute("INSERT INTO users (email,password_hash) VALUES (?,?) ON CONFLICT(email) DO NOTHING",
                            (email, generate_password_hash(password)))
        return c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone() if created.rowcount else None


def start_session(identity):
    session.clear()
    session.permanent = True
    session.update(identity)
    csrf_token()


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if g.dashboard_admin or g.user:
            return redirect(url_for("dashboard"))
        return access_page("login")
    account = request.form.get("account", "").strip()
    password = request.form.get("password", "")
    identity = None
    if len(password) <= 128:
        if account == "admin" and matching_token(password, DASHBOARD_ADMIN_PASSWORD):
            identity = {"admin": admin_session_signature()}
        elif email := normalized_email(account):
            with db() as c:
                user = c.execute("SELECT * FROM users WHERE email=? AND enabled=1", (email,)).fetchone()
            if user and check_password_hash(user["password_hash"], password):
                identity = {"user_id": user["id"], "version": user["session_version"]}
    if identity is None:
        return access_page("login", error="账号或密码不正确"), 401
    start_session(identity)
    return redirect(url_for("dashboard"), code=303)


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "GET":
        if g.dashboard_admin or g.user:
            return redirect(url_for("dashboard"))
        return access_page("register")
    email = normalized_email(request.form.get("email"))
    password = request.form.get("password", "")
    entered = request.form.get("email", "").strip()[:254]
    if not email:
        return access_page("register", error="请填写有效的邮箱地址", email=entered), 400
    problem = password_problem(password)
    if problem:
        return access_page("register", error=problem, email=email), 400
    if not matching_token(request.form.get("confirm", ""), password):
        return access_page("register", error="两次输入的密码不一致", email=email), 400
    user = create_local_user(email, password)
    if user is None:
        return access_page("register", error="该邮箱已注册，可以直接登录", email=email), 409
    start_session({"user_id": user["id"], "version": user["session_version"]})
    return redirect(url_for("dashboard"), code=303)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"), code=303)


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
        conn.execute("PRAGMA foreign_keys=ON")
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
        version = c.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            migrate_repository_ids(c)
        if version < 2:
            migrate_branch_access(c)
            c.execute("PRAGMA user_version = 2")


def migrate_branch_access(c):
    # sqlite3.executescript would commit the open migration transaction.
    schema = """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)), session_version INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE project_members (
            project_id TEXT NOT NULL REFERENCES projects(id), user_id INTEGER NOT NULL REFERENCES users(id),
            role TEXT NOT NULL CHECK(role IN ('manager', 'developer')), PRIMARY KEY(project_id, user_id)
        );
        CREATE INDEX idx_project_members_user ON project_members(user_id, project_id);
        CREATE TABLE join_requests (
            project_id TEXT NOT NULL REFERENCES projects(id), user_id INTEGER NOT NULL REFERENCES users(id),
            status TEXT NOT NULL CHECK(status IN ('pending', 'approved', 'rejected')),
            reviewed_by INTEGER REFERENCES users(id), updated_at TEXT NOT NULL, PRIMARY KEY(project_id, user_id)
        );
        CREATE TABLE branches (
            id INTEGER PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), name TEXT NOT NULL,
            head_sha TEXT, synced_sha TEXT, deleted_at TEXT, webhook_revision INTEGER NOT NULL DEFAULT 0,
            UNIQUE(project_id, id)
        );
        CREATE UNIQUE INDEX idx_branches_active ON branches(project_id, name) WHERE deleted_at IS NULL;
        CREATE TABLE branch_commits (
            branch_id INTEGER NOT NULL REFERENCES branches(id), commit_id TEXT NOT NULL REFERENCES commits(id),
            PRIMARY KEY(branch_id, commit_id)
        );
        CREATE INDEX idx_branch_commits_commit ON branch_commits(commit_id, branch_id);
        CREATE TABLE branch_grants (
            project_id TEXT NOT NULL, user_id INTEGER NOT NULL, branch_id INTEGER NOT NULL,
            PRIMARY KEY(user_id, branch_id),
            FOREIGN KEY(project_id, user_id) REFERENCES project_members(project_id, user_id) ON DELETE CASCADE,
            FOREIGN KEY(project_id, branch_id) REFERENCES branches(project_id, id)
        );
        CREATE INDEX idx_branch_grants_branch ON branch_grants(branch_id);
        ALTER TABLE push_events ADD COLUMN branch_id INTEGER REFERENCES branches(id);
        CREATE INDEX idx_push_branch ON push_events(branch_id, id);
    """
    for statement in schema.strip().rstrip(";").split(";"):
        c.execute(statement)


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
# Provider 适配类共用平台分页与数据结构。
# 配置从 providers.json 读; 不存在则回退 .env 单 GitLab 实例 (旧部署零改动).


class Provider:
    """平台适配基类，统一仓库、分支和提交数据。"""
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
        previous = None
        for page in count(1):
            if max_pages is not None and page > max_pages:
                break
            params["page"] = page
            data = self._get(path, params)
            if not isinstance(data, list):
                raise ValueError("分页接口未返回列表")
            if not data:
                break
            if data == previous:
                raise ValueError("分页接口重复返回同一页")
            out.extend(data)
            if len(data) < per_page:
                break
            previous = data
        return out

    def list_branches(self, remote_id):
        return self._branch_heads(f"/repos/{remote_id}/branches")

    def _branch_heads(self, path):
        heads = {}
        for branch in self._paginate(path, max_pages=None):
            name, commit = branch["name"], branch["commit"]
            sha = commit.get("sha") or commit.get("id")
            if not name or not sha or name in heads:
                raise ValueError("分支分页包含无效或重复记录")
            heads[name] = sha
        return heads

    def list_projects(self): ...           # -> [{remote_id, name, full_path, web_url, default_branch, visibility, last_activity_at}]

    def list_commits(self, remote_id, per_page=20, ref_name=None, page=1):
        params = {"per_page": per_page, "page": page}
        if ref_name:
            params["sha"] = ref_name
        out = []
        for cm in self._get(f"/repos/{remote_id}/commits", params):
            commit = cm.get("commit") or {}
            author = commit.get("author") or {}
            out.append({
                "sha": cm.get("sha"),
                "parents": [parent["sha"] for parent in cm["parents"]] if "parents" in cm else None,
                "title": (commit.get("message") or "").split("\n", 1)[0][:200],
                "message": commit.get("message"),
                "author_name": author.get("name"),
                "author_email": author.get("email"),
                "authored_date": author.get("date"),
                "committed_date": (commit.get("committer") or {}).get("date"),
                "web_url": cm.get("html_url"),
                "additions": None,
                "deletions": None,
            })
        return out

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

    def list_branches(self, remote_id):
        return self._branch_heads(f"/api/v4/projects/{remote_id}/repository/branches")

    def list_commits(self, remote_id, per_page=20, ref_name=None, page=1):
        params = {"per_page": per_page, "page": page}
        if ref_name:
            params["ref_name"] = ref_name
        cs = self._get(f"/api/v4/projects/{remote_id}/repository/commits", params)
        out = []
        for cm in cs:
            stats = cm.get("stats") or {}
            out.append({
                "sha": cm.get("id"),
                "parents": cm.get("parent_ids"),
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
        if any(parsed[k] is not None and not isinstance(parsed[k], str) for k in ("ref", "before", "after")):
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


def archive_branch(c, branch_id):
    c.execute("UPDATE branches SET deleted_at=? WHERE id=?", (now_iso(), branch_id))
    c.execute("DELETE FROM branch_grants WHERE branch_id=?", (branch_id,))


def zero_sha(value):
    return isinstance(value, str) and len(value) in (40, 64) and not value.strip("0")


def record_push_branch(c, project_id, ev, revision):
    ref = ev.get("ref") or ""
    if not ref.startswith("refs/heads/") or ref == "refs/heads/":
        return None
    name = ref.removeprefix("refs/heads/")
    before, after = ev.get("before"), ev.get("after")
    active = c.execute("SELECT id, head_sha FROM branches WHERE project_id=? AND name=? AND deleted_at IS NULL",
                       (project_id, name)).fetchone()
    if active and zero_sha(before) and after and not zero_sha(after):
        archive_branch(c, active["id"])
        active = None
    if active:
        branch_id = active["id"]
        c.execute("UPDATE branches SET webhook_revision=? WHERE id=?", (revision, branch_id))
        if before and active["head_sha"] and not zero_sha(before) and not zero_sha(after):
            if active["head_sha"] not in (before, after):
                # 旧投递或中间有缺失事件。保留推送，由轮询确认提交归属。
                return None
    else:
        branch_id = c.execute(
            "INSERT INTO branches (project_id,name,webhook_revision) VALUES (?,?,?)",
            (project_id, name, revision)).lastrowid
    if zero_sha(after):
        archive_branch(c, branch_id)
    elif after:
        c.execute("UPDATE branches SET head_sha=? WHERE id=?", (after, branch_id))
    return branch_id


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
        c.execute("""INSERT OR IGNORE INTO projects (id, name, path_with_namespace, web_url,
                      platform, provider_instance, remote_id) VALUES (?,?,?,?,?,?,?)""",
                  (proj_id, ev.get("project_name"), ev.get("project_name"), ev.get("project_web_url"),
                   plat, inst, ev["project_remote_id"]))
        branch_id = record_push_branch(c, proj_id, ev, inserted.lastrowid)
        if branch_id is not None:
            c.execute("UPDATE push_events SET branch_id=? WHERE id=?", (branch_id, inserted.lastrowid))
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
            if branch_id is not None and not zero_sha(ev.get("after")):
                c.execute("INSERT OR IGNORE INTO branch_commits VALUES (?,?)", (branch_id, cid))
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
                    """INSERT INTO projects
                       (id, name, path_with_namespace, web_url, default_branch,
                        visibility, last_activity_at, fetched_at,
                        platform, provider_instance, remote_id)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET
                         name=excluded.name, path_with_namespace=excluded.path_with_namespace,
                         web_url=excluded.web_url, default_branch=excluded.default_branch,
                         visibility=excluded.visibility, last_activity_at=excluded.last_activity_at,
                         fetched_at=excluded.fetched_at, platform=excluded.platform,
                         provider_instance=excluded.provider_instance, remote_id=excluded.remote_id""",
                    (gid, p["name"], p["full_path"], p["web_url"],
                     p["default_branch"], p["visibility"], p["last_activity_at"],
                     fetched, plat, inst, p["remote_id"]))
        log.info("同步 %s/%s: %d 个项目", plat, inst, len(projects))
        sync_recent_commits(provider, projects, per_project=20)
        diff_requested.set()
        scan_changed_projects(provider, fetched)
    except Exception as e:
        log.error("同步 %s/%s 失败: %s", plat, inst, e)


def branch_webhook_revision(c, project_id):
    return c.execute("SELECT COALESCE(MAX(webhook_revision),0) FROM branches WHERE project_id=?",
                     (project_id,)).fetchone()[0]


def reconcile_branches(project_id, heads, revision):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if branch_webhook_revision(c, project_id) != revision:
            return []
        active = {b["name"]: b for b in c.execute(
            "SELECT id, name, synced_sha FROM branches WHERE project_id=? AND deleted_at IS NULL", (project_id,))}
        for name in active.keys() - heads.keys():
            archive_branch(c, active[name]["id"])
        pending = []
        for name, head in heads.items():
            branch = active.get(name)
            if branch is None:
                branch_id = c.execute("INSERT INTO branches (project_id,name,head_sha) VALUES (?,?,?)",
                                      (project_id, name, head)).lastrowid
                pending.append((branch_id, name, head, None))
            else:
                c.execute("UPDATE branches SET head_sha=? WHERE id=? AND head_sha IS NOT ?",
                          (head, branch["id"], head))
                if branch["synced_sha"] != head:
                    pending.append((branch["id"], name, head, branch["synced_sha"]))
        return pending


def read_branch_commits(provider, remote_id, head, previous, first_page_size):
    if previous is None:
        commits = provider.list_commits(remote_id, per_page=first_page_size, ref_name=head)
        if not commits or commits[0]["sha"] != head or any(not cm["sha"] for cm in commits):
            raise ValueError("提交列表与分支头不一致")
        return commits

    # 合并提交的另一条父链可能排在旧分支头之后。
    pending = {head}
    seen = {previous}
    buffered = {}
    result = []
    for page in count(1):
        batch = provider.list_commits(remote_id, per_page=100, ref_name=head, page=page)
        if not any(cm["sha"] and cm["sha"] not in seen and cm["sha"] not in buffered for cm in batch):
            raise ValueError("分支提交分页不完整")
        buffered.update((cm["sha"], cm) for cm in batch if cm["sha"] and cm["sha"] not in seen)
        while ready := pending.intersection(buffered):
            seen.update(ready)
            pending.difference_update(ready)
            for sha in ready:
                cm = buffered.pop(sha)
                if cm["parents"] is None:
                    raise ValueError("提交缺少父节点")
                result.append(cm)
                pending.update(parent for parent in cm["parents"] if parent not in seen)
        if not pending:
            return result


def sync_recent_commits(provider, projects, per_project=20):
    inst, plat = provider.instance_name, provider.platform
    for p in projects:
        gid = _gid(plat, inst, p["remote_id"])
        try:
            with db() as c:
                revision = branch_webhook_revision(c, gid)
            heads = provider.list_branches(p["remote_id"])
            branches = reconcile_branches(gid, heads, revision)
        except Exception as e:
            log.warning("拉取分支失败 %s: %s", gid, e)
            continue
        for branch_id, name, head, previous in branches:
            try:
                commits = read_branch_commits(provider, p["remote_id"], head, previous, per_project)
                save_branch_commits(provider, p, gid, branch_id, head, commits)
            except Exception as e:
                log.warning("拉取提交失败 %s %s: %s", gid, name, e)
    log.info("同步 %s/%s 的分支提交", plat, inst)


def save_branch_commits(provider, p, gid, branch_id, head, commits):
    fetched = now_iso()
    plat, inst = provider.platform, provider.instance_name
    with db() as c:
        updated = c.execute("UPDATE branches SET synced_sha=? WHERE id=? AND head_sha=? AND deleted_at IS NULL",
                            (head, branch_id, head))
        if updated.rowcount:
            for cm in commits:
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
                c.execute("INSERT OR IGNORE INTO branch_commits VALUES (?,?)", (branch_id, cid))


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
#  项目成员和分支授权
# --------------------------------------------------------------------------- #
def manager_access(project_column):
    if g.dashboard_admin:
        return "1", ()
    return (f"EXISTS (SELECT 1 FROM project_members m WHERE m.project_id={project_column} "
            "AND m.user_id=? AND m.role='manager')", (g.user["id"],))


def developer_branch_access(branch_alias):
    if g.dashboard_admin:
        return "0", ()
    return (f"{branch_alias}.deleted_at IS NULL AND EXISTS (SELECT 1 FROM branch_grants a "
            f"WHERE a.project_id={branch_alias}.project_id AND a.branch_id={branch_alias}.id AND a.user_id=?)",
            (g.user["id"],))


def whole_project_access(c, project_id):
    where, params = manager_access("p.id")
    return c.execute(f"SELECT p.* FROM projects p WHERE p.id=? AND {where}", (project_id, *params)).fetchone()


def require_id(value):
    if value is None or not 0 < value < 2**63:
        abort(400, description="选择无效")
    return value


@app.route("/manage/accounts", methods=["GET", "POST"])
def site_accounts():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            email = normalized_email(request.form.get("email"))
            password = request.form.get("password", "")
            if not email or password_problem(password):
                abort(400, description="请填写有效邮箱和 12–128 字符的密码")
            flash("账号已创建" if create_local_user(email, password) else "该邮箱已有账号")
        elif action in ("enable", "disable"):
            user_id = require_id(request.form.get("user_id", type=int))
            enabled = int(action == "enable")
            with db() as c:
                c.execute("UPDATE users SET enabled=?, session_version=session_version+1 WHERE id=? AND enabled!=?",
                          (enabled, user_id, enabled))
            flash("账号状态已更新")
        else:
            abort(400)
        return redirect(url_for("site_accounts"), code=303)
    with db() as c:
        accounts = c.execute("SELECT id, email, enabled FROM users ORDER BY email").fetchall()
    return access_page("accounts", accounts=accounts)


@app.route("/projects/<path:project_id>/members", methods=["GET", "POST"])
def project_members(project_id):
    with db() as c:
        if request.method == "POST":
            c.execute("BEGIN IMMEDIATE")
        project = whole_project_access(c, project_id)
        if project is None:
            abort(404)
        if request.method == "POST":
            change_project_members(c, project_id)
            return redirect(url_for("project_members", project_id=project_id), code=303)
        members = c.execute("""SELECT u.id, u.email, u.enabled, m.role FROM project_members m
                               JOIN users u ON u.id=m.user_id WHERE m.project_id=? ORDER BY m.role DESC,u.email""",
                            (project_id,)).fetchall()
        branches = c.execute("SELECT id, name FROM branches WHERE project_id=? AND deleted_at IS NULL ORDER BY name",
                             (project_id,)).fetchall()
        assigned = {(r["user_id"], r["branch_id"]) for r in c.execute(
            "SELECT user_id, branch_id FROM branch_grants WHERE project_id=?", (project_id,))}
        pending = c.execute("""SELECT u.id, u.email FROM join_requests j JOIN users u ON j.user_id=u.id
                               WHERE j.project_id=? AND j.status='pending' AND u.enabled=1 ORDER BY j.updated_at""",
                            (project_id,)).fetchall()
        accounts = c.execute("SELECT id,email FROM users WHERE enabled=1 ORDER BY email").fetchall() if g.dashboard_admin else []
    return access_page("members", project=project, members=members, branches=branches, assigned=assigned,
                       pending=pending, accounts=accounts)


def add_developer(c, project_id, user_id):
    c.execute("INSERT INTO project_members VALUES (?,?,'developer') ON CONFLICT(project_id,user_id) DO NOTHING",
              (project_id, user_id))
    c.execute("""UPDATE join_requests SET status='approved', reviewed_by=?, updated_at=?
                 WHERE project_id=? AND user_id=? AND status='pending'""",
              (None if g.dashboard_admin else g.user["id"], now_iso(), project_id, user_id))


def change_project_members(c, project_id):
    action = request.form.get("action")
    if action == "add":
        email = normalized_email(request.form.get("email"))
        user = c.execute("SELECT id FROM users WHERE email=? AND enabled=1", (email,)).fetchone()
        if user is None:
            abort(400, description="没有可添加的账号，请检查邮箱")
        add_developer(c, project_id, user["id"])
        flash("开发者已加入")
        return
    user_id = require_id(request.form.get("user_id", type=int))
    if action == "manager":
        if not g.dashboard_admin:
            abort(403)
        if not c.execute("SELECT 1 FROM users WHERE id=? AND enabled=1", (user_id,)).fetchone():
            abort(400, description="无法选择该账号")
        c.execute("DELETE FROM branch_grants WHERE project_id=? AND user_id=?", (project_id, user_id))
        c.execute("""INSERT INTO project_members VALUES (?,?,'manager')
                     ON CONFLICT(project_id,user_id) DO UPDATE SET role='manager'""", (project_id, user_id))
        c.execute("DELETE FROM join_requests WHERE project_id=? AND user_id=?", (project_id, user_id))
        flash("项目管理人已更新")
        return
    if action in ("approve", "reject"):
        applicant = c.execute("""SELECT j.status FROM join_requests j JOIN users u ON j.user_id=u.id
                                  WHERE j.project_id=? AND j.user_id=? AND u.enabled=1""",
                              (project_id, user_id)).fetchone()
        if applicant is None:
            abort(404)
        if applicant["status"] == "pending":
            if action == "approve":
                add_developer(c, project_id, user_id)
            else:
                c.execute("UPDATE join_requests SET status='rejected', reviewed_by=?, updated_at=? WHERE project_id=? AND user_id=?",
                          (None if g.dashboard_admin else g.user["id"], now_iso(), project_id, user_id))
        flash("入组申请已处理")
        return
    member = c.execute("SELECT role FROM project_members WHERE project_id=? AND user_id=?", (project_id, user_id)).fetchone()
    if member is None:
        abort(404)
    if action == "remove" and (g.dashboard_admin or member["role"] == "developer"):
        c.execute("DELETE FROM project_members WHERE project_id=? AND user_id=?", (project_id, user_id))
        c.execute("DELETE FROM join_requests WHERE project_id=? AND user_id=?", (project_id, user_id))
        flash("成员已移除")
    elif action == "grant" and member["role"] == "developer":
        raw = request.form.getlist("branch_id")
        try:
            selected = {require_id(int(branch_id)) for branch_id in raw}
        except ValueError:
            abort(400, description="分支选择无效")
        active = {row["id"] for row in c.execute(
            "SELECT id FROM branches WHERE project_id=? AND deleted_at IS NULL", (project_id,))}
        if not selected <= active:
            abort(400, description="分支已变更，请刷新后重选")
        c.execute("DELETE FROM branch_grants WHERE project_id=? AND user_id=?", (project_id, user_id))
        c.executemany("INSERT INTO branch_grants VALUES (?,?,?)", ((project_id, user_id, b) for b in selected))
        flash("分支权限已保存")
    else:
        abort(403)


JOINABLE_PROJECTS = """SELECT p.id, COALESCE(p.name, p.path_with_namespace, p.id) name FROM projects p
                       JOIN project_members m ON m.project_id=p.id JOIN users u ON u.id=m.user_id
                       WHERE u.email=? AND u.enabled=1 AND m.role='manager'"""


@app.route("/join", methods=["GET", "POST"])
def join_project():
    if g.dashboard_admin:
        abort(403)
    user_id = g.user["id"]
    if request.method == "POST":
        email = normalized_email(request.form.get("manager"))
        project_id = request.form.get("project_id", "")
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute(JOINABLE_PROJECTS + " AND p.id=?", (email, project_id)).fetchone():
                abort(404)
            if not c.execute("SELECT 1 FROM project_members WHERE project_id=? AND user_id=?", (project_id, user_id)).fetchone():
                c.execute("""INSERT INTO join_requests (project_id,user_id,status,updated_at) VALUES (?,?,'pending',?)
                             ON CONFLICT(project_id,user_id) DO UPDATE SET status='pending', reviewed_by=NULL,
                             updated_at=excluded.updated_at WHERE join_requests.status='rejected'""",
                          (project_id, user_id, now_iso()))
        flash("入组申请已记录，可在下方查看状态")
        return redirect(url_for("join_project"), code=303)
    entered_email = request.args.get("manager", "")[:254]
    with db() as c:
        matches = c.execute(JOINABLE_PROJECTS + " ORDER BY name", (normalized_email(entered_email),)).fetchall()
        applications = c.execute("""SELECT COALESCE(p.name,p.path_with_namespace,p.id) name, j.status
                                    FROM join_requests j JOIN projects p ON p.id=j.project_id WHERE j.user_id=?
                                    ORDER BY j.updated_at DESC""", (user_id,)).fetchall()
    return access_page("join", entered_email=entered_email, matches=matches, applications=applications)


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


def requested_branch():
    raw = request.args.get("branch")
    if raw in (None, ""):
        return None
    return require_id(request.args.get("branch", type=int))


def visible_data(kind, alias, branch_id=None):
    project = f"{alias}.{'id' if kind == 'project' else 'project_id'}"
    manager, manager_params = manager_access(project)
    if kind == "summary":
        return ("0", ()) if branch_id is not None else (manager, manager_params)
    if g.dashboard_admin and branch_id is None:
        return "1", ()

    relation = "1"
    if kind in ("commit", "diff"):
        key = f"{alias}.{'id' if kind == 'commit' else 'commit_id'}"
        relation = f"EXISTS (SELECT 1 FROM branch_commits bc WHERE bc.branch_id=b.id AND bc.commit_id={key})"
    elif kind == "push":
        relation = f"b.id={alias}.branch_id"
    developer, developer_params = developer_branch_access("b")
    if branch_id is None:
        return (f"({manager} OR EXISTS (SELECT 1 FROM branches b WHERE b.project_id={project} "
                f"AND {relation} AND {developer}))", (*manager_params, *developer_params))

    manager_relation = relation
    if kind == "push":
        manager_relation += f" OR ({alias}.branch_id IS NULL AND {alias}.ref='refs/heads/' || b.name)"
    return (f"EXISTS (SELECT 1 FROM branches b WHERE b.project_id={project} AND b.id=? "
            f"AND (({manager} AND ({manager_relation})) OR ({developer} AND {relation})))",
            (branch_id, *manager_params, *developer_params))


def data_filter(kind, alias):
    allowed, params = visible_data(kind, alias, requested_branch())
    provider, provider_params = provider_filter(f"{alias}.")
    project = request.args.get("project")
    if project:
        column = "id" if kind == "project" else "project_id"
        return f"{allowed} AND {provider} AND {alias}.{column}=?", (*params, *provider_params, project)
    return f"{allowed} AND {provider}", (*params, *provider_params)


COMMIT_CHANGES = """SELECT c.id commit_id, c.project_id, c.project_name, c.author_name, c.author_email, c.title,
                           c.platform, c.provider_instance, c.committed_date, c.authored_date, c.fetched_at,
                           d.files_changed, d.total_additions, d.total_deletions, d.diff_detail
                    FROM commits c LEFT JOIN commit_diffs d ON d.commit_id=c.id
                    UNION ALL
                    SELECT d.commit_id, d.project_id, p.path_with_namespace, d.author_name, d.author_email, d.title,
                           d.platform, d.provider_instance, NULL, NULL, d.fetched_at,
                           d.files_changed, d.total_additions, d.total_deletions, d.diff_detail
                    FROM commit_diffs d LEFT JOIN projects p ON p.id=d.project_id
                    WHERE NOT EXISTS (SELECT 1 FROM commits c WHERE c.id=d.commit_id)"""


@app.route("/")
def dashboard():
    branch_id = requested_branch()
    project_scope = request.args.get("project", "")
    provider_where, provider_params = provider_filter("p.")
    project_access, project_access_params = visible_data("project", "p")
    manages, manages_params = manager_access("p.id")
    push_where, push_params = data_filter("push", "e")
    project_where, project_params = data_filter("project", "p")
    summary_where, summary_params = data_filter("summary", "s")
    diff_where, diff_params = data_filter("diff", "d")
    commit_where, commit_params = data_filter("commit", "c")
    branch_manager, branch_manager_params = manager_access("b.project_id")
    branch_developer, branch_developer_params = developer_branch_access("b")
    pages = {}

    def page(c, name, sql, params, size):
        number = max(1, min(request.args.get(name, 1, type=int), 10**12))
        rows = c.execute(sql + " LIMIT ? OFFSET ?", (*params, size + 1, (number - 1) * size)).fetchall()
        pages[name] = {"number": number, "more": len(rows) > size}
        return rows[:size]

    with db() as c:
        project_choices = c.execute(f"""SELECT p.id, COALESCE(p.path_with_namespace,p.name,p.id) name FROM projects p
                  WHERE {project_access} AND {provider_where} ORDER BY name, p.id""",
                  (*project_access_params, *provider_params)).fetchall()
        branch_choices = c.execute(f"""SELECT b.id,b.name,b.deleted_at FROM branches b
                  JOIN projects p ON p.id=b.project_id WHERE b.project_id=? AND {provider_where}
                  AND ({branch_manager} OR ({branch_developer})) ORDER BY b.deleted_at IS NOT NULL,b.name,b.id DESC""",
                  (project_scope, *provider_params, *branch_manager_params, *branch_developer_params)).fetchall()
        instances = {(r[0], r[1]) for r in c.execute(f"SELECT DISTINCT p.platform,p.provider_instance FROM projects p "
                                                   f"WHERE {project_access}", project_access_params)}
        show_summary = branch_id is None and (g.dashboard_admin or c.execute(
            f"SELECT 1 FROM projects p WHERE {manages} AND {project_where} LIMIT 1",
            (*manages_params, *project_params)).fetchone() is not None)
        needs_project = bool(g.user) and not c.execute(
            "SELECT 1 FROM project_members WHERE user_id=? LIMIT 1", (g.user["id"],)).fetchone()
        pushes = page(c, "pushes", f"SELECT e.* FROM push_events e WHERE {push_where} ORDER BY e.id DESC", push_params, 50)
        projects = page(c, "projects", f"SELECT p.*, ({manages}) AS can_manage FROM projects p WHERE {project_where} "
                        "ORDER BY p.last_activity_at DESC, p.id", (*manages_params, *project_params), 300)
        summaries = page(c, "summaries", f"SELECT s.* FROM code_summary s WHERE {summary_where} "
                         "ORDER BY s.total_files DESC, s.project_id", summary_params, 200)
        diffs = page(c, "diffs", f"WITH changes AS ({COMMIT_CHANGES}) SELECT d.* FROM changes d WHERE {diff_where} "
                     "ORDER BY COALESCE(d.committed_date,d.fetched_at) DESC,d.commit_id", diff_params, 50)
        top = c.execute(f"""SELECT MAX(c.author_name) author_name, c.author_email, COUNT(*) cnt
               FROM commits c WHERE {commit_where} AND c.author_email IS NOT NULL AND c.author_email != ''
               GROUP BY c.author_email ORDER BY cnt DESC, c.author_email LIMIT 10""", commit_params).fetchall()
        ch = c.execute(f"""SELECT date(c.committed_date) d, COUNT(*) n FROM commits c
               WHERE {commit_where} AND date(c.committed_date) >= date('now','-39 days')
               GROUP BY date(c.committed_date) ORDER BY d""", commit_params).fetchall()
        lang_counts = {}
        lrows = c.execute(f"SELECT s.extensions_json FROM code_summary s WHERE {summary_where} "
                          "AND s.extensions_json IS NOT NULL", summary_params)
        for row in lrows:
            try:
                items = json.loads(row["extensions_json"]).items()
            except (ValueError, AttributeError):
                continue
            for ext, cnt in items:
                if isinstance(cnt, int) and cnt > 0:
                    lang_counts[ext] = lang_counts.get(ext, 0) + cnt
        counts = {
            "projects": c.execute(f"SELECT COUNT(*) FROM projects p WHERE {project_where}", project_params).fetchone()[0],
            "scanned": c.execute(f"SELECT COUNT(*) FROM code_summary s WHERE {summary_where}", summary_params).fetchone()[0],
            "diffs": c.execute(f"SELECT COUNT(*) FROM commit_diffs d WHERE {diff_where}", diff_params).fetchone()[0],
        }
    stats = {
        "commit_history": [[r["d"], r["n"]] for r in ch],
        "langs": sorted(lang_counts.items(), key=lambda x: (-x[1], x[0])),
        "counts": counts,
    }
    tab = request.args.get("tab", "overview")
    if tab not in ("overview", "pushes", "repos", "commits"):
        tab = "overview"
    ai = get_ai_config()
    providers = [p for p in PROVIDERS if g.dashboard_admin or (p.platform, p.instance_name) in instances]
    scope = request.args.get("provider", "")
    boot_payload = {
        "csrf": csrf_token(),
        "scope": {"provider": scope, "project": project_scope, "branch": branch_id or ""},
        "models": [ai["models"], ai["default_model"]],
        "stats": stats,
    }
    return render_template("dashboard.html", providers=providers, pushes=pushes,
                           projects=projects, top=top, summaries=summaries, diffs=diffs,
                           stats=stats, pages=pages, scope=scope,
                           project_choices=project_choices, branch_choices=branch_choices,
                           project_scope=project_scope, branch_scope=branch_id, show_summary=show_summary,
                           needs_project=needs_project, boot_payload=boot_payload,
                           tab=tab, ai_models=ai["models"], ai_default_model=ai["default_model"])


@app.route("/health")
def health():
    return jsonify(ok=True)


@app.route("/api/events")
def api_events():
    where, params = data_filter("push", "e")
    with db() as c:
        rows = c.execute(f"SELECT e.* FROM push_events e WHERE {where} ORDER BY e.id DESC LIMIT 100", params).fetchall()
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
    where, params = data_filter("commit", "c")
    with db() as c:
        total = c.execute(f"SELECT COUNT(DISTINCT c.author_email) FROM commits c WHERE {where} AND c.author_email != ''",
                          params).fetchone()[0]
        rows = c.execute(
            f"""SELECT c.author_email, MAX(c.author_name) author_name, COUNT(*) cnt
               FROM commits c WHERE {where} AND c.author_email != ''
               GROUP BY c.author_email ORDER BY cnt DESC, c.author_email
               LIMIT ? OFFSET ?""",
            (*params, limit, offset)).fetchall()
    items = [{"email": r["author_email"], "name": r["author_name"], "count": r["cnt"]}
            for r in rows]
    return jsonify(items=items, total=total, limit=limit, offset=offset)


@app.route("/api/contributors/commits")
def api_contributor_commits():
    """按 author_email 查该人最近提交(默认 30 天, 每次 20 条)"""
    email = (request.args.get("email") or "").strip()
    try:
        limit = max(1, min(int(request.args.get("limit", 20)), 100))
        offset = max(0, int(request.args.get("offset", 0)))
        days = max(1, min(int(request.args.get("days", 30)), 3650))
    except ValueError:
        return jsonify(error="limit/offset/days 必须为整数"), 400
    where, params = data_filter("commit", "c")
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


def visible_commit(commit_id):
    where, params = data_filter("diff", "d")
    with db() as c:
        row = c.execute(f"WITH changes AS ({COMMIT_CHANGES}) SELECT d.commit_id,d.project_id FROM changes d "
                        f"WHERE {where} AND d.commit_id=?", (*params, commit_id)).fetchone()
        if row is None and commit_id.count(":") == 2:
            platform, instance, sha = commit_id.split(":", 2)
            suffix = ":" + sha
            matches = c.execute(f"""WITH changes AS ({COMMIT_CHANGES})
                SELECT d.commit_id, d.project_id FROM changes d WHERE {where}
                AND d.platform=? AND d.provider_instance=? AND substr(d.commit_id, ?)=? LIMIT 2""",
                (*params, platform, instance, -len(suffix), suffix)).fetchall()
            if len(matches) > 1:
                abort(409, description="该提交属于多个仓库，请从看板选择仓库")
            if matches:
                row = matches[0]
    if row is None:
        abort(404)
    return row


@app.route("/api/commits/<path:commit_id>/diff")
def api_commit_diff(commit_id):
    row = visible_commit(commit_id)
    commit_id = row["commit_id"]
    diff = fetch_full_commit_diff(row["project_id"], commit_id)
    if not diff:
        return jsonify(error="diff 获取失败"), 502
    return jsonify(commit_id=commit_id, project_id=row["project_id"], **diff)


def require_project_context(project_id):
    with db() as c:
        if whole_project_access(c, project_id) is None:
            abort(404)


@app.route("/api/projects/<path:project_id>/context")
def api_project_context(project_id):
    require_project_context(project_id)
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
    if context_type not in (None, "project", "commit") or bool(context_type) != bool(context_id):
        return jsonify(error="审阅对象无效"), 400
    if context_type == "project":
        require_project_context(context_id)
    elif context_type == "commit":
        context_id = visible_commit(context_id)["commit_id"]
    if not cfg["key"]:
        return jsonify(error="未配置 AI 地址或 Key"), 503

    context_text = ""
    try:
        if context_type == "project" and context_id:
            context_text = build_project_context(context_id)
        elif context_type == "commit" and context_id:
            context_text = build_commit_context(context_id)
    except Exception:
        log.exception("构建 AI 上下文失败")
        return jsonify(error="构建 AI 上下文失败"), 502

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
