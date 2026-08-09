#!/usr/bin/env python3
"""
Happy Code Review — 自建 GitLab 监控 + AI 代码审阅
  1. 谁推了代码 / 推了什么     (webhook push 实时)
  2. 代码库有什么              (API 轮询 projects / branches / 最近提交)
  3. 全部代码库代码汇总        (文件树扫描: 文件数 / 语言分布)
  4. 别人 commit 扫描 + diff   (push 实时 + 轮询补全, 增删行 / 文件变更)
  5. AI 审阅                   (项目级 / commit 级, GLM-5.2 / DeepSeek-V4, 流式对话)
"""
import os
import sqlite3
import json
import threading
import time
import logging
from datetime import datetime, timezone

from flask import (Flask, request, jsonify, abort, render_template,
                   Response, stream_with_context)
from dotenv import load_dotenv
import requests

load_dotenv()

POLL_MINUTES   = int(os.getenv("POLL_MINUTES", "15"))
PORT           = int(os.getenv("PORT", "5000"))
DB_PATH        = os.getenv("DB_PATH", "gitlab_monitor.db")
VERIFY_SSL     = os.getenv("VERIFY_SSL", "true").lower() == "true"

# AI 配置(默认值取自 pi 端点 models.json: glm5.2 / gs provider, 同一 baseUrl+key)
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://chat.example.com/v1")
AI_API_KEY  = os.getenv("AI_API_KEY", "")
AI_MODELS   = [m.strip() for m in os.getenv("AI_MODELS", "GLM-5.2,DeepSeek-V4").split(",") if m.strip()]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gitlab-monitor")

app = Flask(__name__)


# --------------------------------------------------------------------------- #
#  数据库
# --------------------------------------------------------------------------- #
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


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
        # 幂等迁移: 给旧库补 platform / provider_instance / remote_id 列
        for tbl in ("projects", "push_events", "commits", "commit_diffs", "code_summary"):
            for col in ("platform", "provider_instance"):
                try:
                    c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} TEXT")
                except Exception:
                    pass
        try:
            c.execute("ALTER TABLE projects ADD COLUMN remote_id TEXT")
        except Exception:
            pass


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
        for page in range(1, max_pages + 1):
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
        items = self._get(f"/api/v4/projects/{remote_id}/repository/tree",
                          {"per_page": 100, "recursive": True})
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
            "remote_id": str(p.get("id")),
            "name": p.get("name"),
            "full_path": p.get("full_name"),
            "web_url": p.get("html_url"),
            "default_branch": p.get("default_branch"),
            "visibility": "private" if p.get("private") else "public",
            "last_activity_at": p.get("pushed_at"),
        } for p in ps]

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
                    instances.append(cls(it["name"], it["api_base"],
                                         it.get("token", ""), it.get("webhook_secret", "")))
        except Exception as e:
            log.error("providers.json 加载失败: %s", e)
    if not instances:
        # 回退: .env 单 GitLab
        gl_url = os.getenv("GITLAB_URL", "https://gitlab.example.com").rstrip("/")
        gl_token = os.getenv("GITLAB_TOKEN", "")
        gl_secret = os.getenv("WEBHOOK_SECRET", "")
        if gl_token:
            instances.append(GitLabProvider("gitlab-default", gl_url, gl_token, gl_secret))
            log.info("未找到 providers.json, 回退 .env 单 GitLab 实例")
        else:
            log.warning("无可用 provider 配置 (既无 providers.json 也无 GITLAB_TOKEN)")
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
    # 多平台自动路由: 按请求头识别 GitLab / GitHub / Gitee, 用对应 provider 验签 + 解析
    raw = request.get_data()
    headers = request.headers
    provider = None
    payload = None
    for p in PROVIDERS:
        if p.platform == "gitlab" and headers.get("X-Gitlab-Event")            or p.platform == "github" and headers.get("X-GitHub-Event")            or p.platform == "gitee" and headers.get("X-Gitee-Event"):
            if p.verify_webhook(headers, raw):
                provider = p
                try:
                    payload = json.loads(raw) if raw else None
                except Exception:
                    payload = None
                break
    if provider is None:
        log.warning("webhook 拒绝: 无匹配 provider 或验签失败")
        abort(403)
    if not payload:
        abort(400)
    parsed = provider.parse_push(payload)
    if parsed:
        store_push(provider, parsed)
    return jsonify(ok=True), 200


def _gid(platform, instance, remote_id):
    """全局 id: {platform}:{instance}:{remote_id}, 避免跨平台 id 冲突"""
    return f"{platform}:{instance}:{remote_id}"


def store_push(provider, ev):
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
        c.execute(
            """INSERT INTO push_events
               (received_at, user_name, user_username, user_email,
                project_id, project_name, project_web_url,
                ref, before, after, total_commits, commits_json,
                platform, provider_instance)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (now_iso(), ev.get("user_name"), ev.get("user_username"),
             ev.get("user_email"), proj_id,
             ev.get("project_name"), ev.get("project_web_url"),
             ev.get("ref"), ev.get("before"), ev.get("after"),
             ev.get("total_commits"), json.dumps(payload, ensure_ascii=False),
             plat, inst))
        for cm in commits:
            cid = _gid(plat, inst, cm.get("sha"))
            c.execute(
                """INSERT OR REPLACE INTO commits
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
    log.info("push 入库: %s -> %s (%d commits)",
             ev.get("user_name"), ev.get("project_name"), len(commits))
    for cm in commits:
        diff = fetch_commit_diff(provider, ev["project_remote_id"], cm.get("sha"))
        store_commit_diff(_gid(plat, inst, cm.get("sha")), proj_id,
                          cm.get("author_name"), cm.get("author_email"),
                          (cm.get("message") or "").split("\n", 1)[0][:200],
                          diff, plat, inst)


# --------------------------------------------------------------------------- #
#  API 轮询 —— 补全"代码库有什么" + 历史"推了什么"
# --------------------------------------------------------------------------- #
def poll_loop():
    time.sleep(5)
    while True:
        try:
            sync_projects()
            fetch_recent_diffs()
        except Exception as e:
            log.error("轮询失败: %s", e)
        time.sleep(POLL_MINUTES * 60)


def sync_projects():
    # 每个 provider 独立线程并行同步, 避免一个慢平台 (如 100+ 项目的 GitLab) 阻塞其他平台
    for provider in PROVIDERS:
        threading.Thread(target=_sync_one_provider, args=(provider,), daemon=True).start()
    # 不 join: 后台跑, 不阻塞 poll_loop sleep; 幂等 (INSERT OR REPLACE + 全局 id) 兜底
    # ponytail: 不加锁防重入, provider 级幂等兜底
    threading.Thread(target=fetch_recent_diffs, daemon=True).start()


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
    except Exception as e:
        log.error("同步 %s/%s 失败: %s", plat, inst, e)


def sync_recent_commits(provider, projects, per_project=20):
    inst, plat = provider.instance_name, provider.platform
    fetched = now_iso()
    for p in projects:
        gid = _gid(plat, inst, p["remote_id"])
        # 除默认分支外, 开发主战场 develop 也抓 (很多团队合入 develop)
        refs = [None]
        if plat == "gitlab":
            refs = ["main", "develop"]
            if p.get("default_branch") and p["default_branch"] not in refs:
                refs.append(p["default_branch"])   # 如 master
        try:
            cs = []
            for ref in refs:
                cs += provider.list_commits(p["remote_id"], per_page=per_project,
                                            ref_name=ref)
        except Exception:
            continue
        with db() as c:
            for cm in cs:
                cid = _gid(plat, inst, cm["sha"])
                c.execute(
                    """INSERT OR REPLACE INTO commits
                       (id, project_id, project_name, author_name, author_email,
                        authored_date, committed_date, title, message, web_url,
                        additions, deletions, fetched_at, platform, provider_instance)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (cid, gid, p["full_path"], cm["author_name"], cm["author_email"],
                     cm["authored_date"], cm["committed_date"], cm["title"],
                     cm["message"], cm["web_url"], cm["additions"], cm["deletions"],
                     fetched, plat, inst))
    log.info("同步 %s/%s 的最近提交", plat, inst)


def scan_project_tree(provider, remote_id):
    """返回 [(path, ext, size), ...] 仅 blob 文件"""
    try:
        items = provider.list_tree(remote_id)
    except Exception:
        return []
    files = []
    for item in items:
        if item.get("type") == "blob":
            _, ext = os.path.splitext(item["name"])
            files.append((item["path"], ext.lower() if ext else "(none)", 0))
    return files


def update_code_summary(provider, project_id, remote_id, project_name):
    files = scan_project_tree(provider, remote_id)
    if not files:
        return
    ext_counts = {}
    for _, ext, _ in files:
        ext_counts[ext] = ext_counts.get(ext, 0) + 1
    with db() as c:
        c.execute(
            """INSERT OR REPLACE INTO code_summary
               (project_id, project_name, total_files, extensions_json, scanned_at,
                platform, provider_instance)
               VALUES (?,?,?,?,?,?,?)""",
            (project_id, project_name, len(files),
             json.dumps(ext_counts, ensure_ascii=False), now_iso(),
             provider.platform, provider.instance_name))
    log.info("代码扫描: %s (%d 个文件, %d 种后缀)", project_name, len(files), len(ext_counts))


def background_file_scanner():
    time.sleep(30)
    while True:
        try:
            with db() as c:
                scanned_ids = set(r["project_id"] for r in
                    c.execute("SELECT project_id FROM code_summary").fetchall())
                all_projects = c.execute(
                    "SELECT id, path_with_namespace, platform, provider_instance, remote_id FROM projects").fetchall()
            for p in all_projects:
                if p["id"] in scanned_ids:
                    continue
                prov = get_provider(p["platform"], p["provider_instance"])
                if not prov or not p["remote_id"]:
                    continue
                update_code_summary(prov, p["id"], p["remote_id"], p["path_with_namespace"])
                time.sleep(1)
            log.info("全量代码扫描完成")
            break
        except Exception as e:
            log.error("文件树扫描失败: %s", e)
            time.sleep(60)


# --------------------------------------------------------------------------- #
#  Commit Diff 抓取 —— 扫描别人 commit 代码
# --------------------------------------------------------------------------- #
# ponytail: 内存缓存完整 diff, 列表展示用截断版, AI 审阅/详情用完整版
_diff_cache = {}


def _resolve_provider_for_commit(commit_id):
    """从全局 commit_id (platform:instance:sha) 反查 provider 与 remote sha"""
    parts = commit_id.split(":", 2)
    if len(parts) != 3:
        return None, commit_id
    plat, inst, sha = parts
    return get_provider(plat, inst), sha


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
    _, sha = _resolve_provider_for_commit(commit_id)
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
    with db() as c:
        pending = c.execute(
            """SELECT c.id, c.project_id, c.author_name, c.author_email, c.title,
                  c.platform, c.provider_instance
               FROM commits c LEFT JOIN commit_diffs d ON c.id = d.commit_id
               WHERE d.commit_id IS NULL
               ORDER BY c.committed_date DESC
               LIMIT 100""").fetchall()
    for row in pending:
        provider, remote_id = _resolve_provider_for_project(row["project_id"])
        _, sha = _resolve_provider_for_commit(row["id"])
        if not provider:
            continue
        diff = fetch_commit_diff(provider, remote_id, sha)
        store_commit_diff(row["id"], row["project_id"],
                          row["author_name"], row["author_email"],
                          row["title"], diff,
                          row["platform"], row["provider_instance"])
        time.sleep(0.5)
    if pending:
        log.info("补全了 %d 个 commit 的 diff", len(pending))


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
        return f"项目 {project_id} 不存在"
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
    """读 AI 配置: 优先 DB settings, 回退 env 默认值."""
    base = {"url": AI_BASE_URL, "format": "openai", "key": AI_API_KEY,
            "models": AI_MODELS,
            "default_model": AI_MODELS[0] if AI_MODELS else ""}
    try:
        with db() as c:
            row = c.execute("SELECT value FROM settings WHERE key='ai_config'").fetchone()
        if row:
            cfg = json.loads(row["value"])
            for k in ("url", "format", "key"):
                if cfg.get(k):
                    base[k] = cfg[k]
            if cfg.get("models"):
                base["models"] = cfg["models"]
                base["default_model"] = cfg.get("default_model") or cfg["models"][0]
    except Exception as e:
        log.warning("读取 AI 配置失败, 用 env 默认: %s", e)
    return base


def save_ai_config(cfg):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('ai_config', ?)",
                  (json.dumps(cfg, ensure_ascii=False),))


def scan_ai_models(url, key, fmt):
    """拉上游 /models 列表. openai: Bearer; anthropic: x-api-key + version."""
    url = (url or "").rstrip("/")
    headers = {"Content-Type": "application/json"}
    if fmt == "anthropic":
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
    else:
        headers["Authorization"] = f"Bearer {key}"
    r = requests.get(f"{url}/models", headers=headers, timeout=20, verify=VERIFY_SSL)
    r.raise_for_status()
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
        yield f"data: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"


def _openai_stream(url, key, messages, model):
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    payload = {"model": model, "messages": messages, "stream": True}
    with requests.post(f"{url}/chat/completions", headers=headers, json=payload,
                       stream=True, timeout=120, verify=VERIFY_SSL) as r:
        r.raise_for_status()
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
                       stream=True, timeout=120, verify=VERIFY_SSL) as r:
        r.raise_for_status()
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


@app.route("/")
def dashboard():
    with db() as c:
        pushes = c.execute(
            "SELECT * FROM push_events ORDER BY id DESC LIMIT 50").fetchall()
        projects = c.execute(
            "SELECT * FROM projects ORDER BY last_activity_at DESC LIMIT 300").fetchall()
        top = c.execute(
            """SELECT author_name, author_email, COUNT(*) cnt
               FROM commits WHERE author_email IS NOT NULL
               GROUP BY author_email ORDER BY cnt DESC LIMIT 10""").fetchall()
        summaries = c.execute(
            "SELECT s.* FROM code_summary s ORDER BY s.total_files DESC LIMIT 200").fetchall()
        # ⑤ 时间修复: 用 commit 真实时间 committed_date, 而非抓取时间 fetched_at
        diffs = c.execute(
            """SELECT d.*, c.project_name, c.committed_date, c.authored_date
               FROM commit_diffs d
               LEFT JOIN commits c ON d.commit_id = c.id
               ORDER BY COALESCE(c.committed_date, d.fetched_at) DESC
               LIMIT 50""").fetchall()
        # 按平台聚合图表/统计数据: '' = 全部, 其余为各 provider 平台
        platforms = [""] + [p.platform for p in PROVIDERS]
        stats_by_platform = {}
        for plat in platforms:
            pf = "AND platform=?" if plat else ""
            pp = (plat,) if plat else ()
            ch = c.execute(
                "SELECT date(committed_date) d, COUNT(*) n FROM commits "
                "WHERE committed_date IS NOT NULL "
                "AND date(committed_date) >= date('now','-39 days') "
                + pf + " GROUP BY date(committed_date) ORDER BY d", pp).fetchall()
            lrows = c.execute(
                "SELECT extensions_json FROM code_summary "
                "WHERE extensions_json IS NOT NULL " + pf, pp).fetchall()
            lsum = {}
            for row in lrows:
                try:
                    d = json.loads(row["extensions_json"])
                except Exception:
                    continue
                for ext, cnt in d.items():
                    lsum[ext] = lsum.get(ext, 0) + cnt
            lsorted = sorted(lsum.items(), key=lambda x: -x[1])
            wpf = "WHERE platform=?" if plat else ""
            counts = {
                "projects": c.execute("SELECT COUNT(*) FROM projects " + wpf, pp).fetchone()[0],
                "scanned": c.execute("SELECT COUNT(*) FROM code_summary " + wpf, pp).fetchone()[0],
                "diffs": c.execute("SELECT COUNT(*) FROM commit_diffs " + wpf, pp).fetchone()[0],
                "top_cnt": c.execute(
                    "SELECT MAX(cnt) FROM (SELECT COUNT(*) cnt FROM commits "
                    "WHERE author_email IS NOT NULL " + pf + " GROUP BY author_email)", pp).fetchone()[0] or 0,
                "lang_count": len(lsorted),
            }
            stats_by_platform[plat] = {
                "commit_history": [[r["d"], r["n"]] for r in ch],
                "langs": lsorted,
                "counts": counts,
            }
    lang_summary = stats_by_platform[""]["langs"]
    return render_template(
        "dashboard.html", providers=PROVIDERS, poll=POLL_MINUTES,
        pushes=pushes, projects=projects, top=top,
        summaries=summaries, diffs=diffs, lang_summary=lang_summary,
        stats_by_platform=stats_by_platform, ai_models=AI_MODELS)


@app.route("/health")
def health():
    return jsonify(ok=True, providers=[{"platform": p.platform, "instance": p.instance_name} for p in PROVIDERS],
                   ai_models=AI_MODELS)


@app.route("/api/events")
def api_events():
    with db() as c:
        rows = c.execute(
            "SELECT * FROM push_events ORDER BY id DESC LIMIT 100").fetchall()
    return jsonify([dict(r) for r in rows])


# --------------------------------------------------------------------------- #
#  提交 diff 刷新 API —— 手动触发补全最新 diff
# --------------------------------------------------------------------------- #
@app.route("/api/commits/refresh-diffs", methods=["POST"])
def api_refresh_diffs():
    """后台触发 fetch_recent_diffs(), 立即返回"""
    threading.Thread(target=fetch_recent_diffs, daemon=True).start()
    return jsonify(ok=True, msg="刷新已在后台启动")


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
    with db() as c:
        total = c.execute(
            "SELECT COUNT(DISTINCT author_email) FROM commits WHERE author_email IS NOT NULL"
        ).fetchone()[0]
        rows = c.execute(
            """SELECT author_email, MAX(author_name) author_name, COUNT(*) cnt
               FROM commits WHERE author_email IS NOT NULL
               GROUP BY author_email ORDER BY cnt DESC
               LIMIT ? OFFSET ?""",
            (limit, offset)).fetchall()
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
        days = int(request.args.get("days", 30))
    except ValueError:
        return jsonify(error="limit/offset/days 必须为整数"), 400
    if not email:
        return jsonify(email="", name="", items=[], total=0, limit=limit, offset=offset)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with db() as c:
        total = c.execute(
            "SELECT COUNT(*) FROM commits WHERE author_email=? AND committed_date >= ?",
            (email, cutoff)).fetchone()[0]
        name_row = c.execute(
            "SELECT author_name FROM commits WHERE author_email=? "
            "ORDER BY committed_date DESC LIMIT 1", (email,)).fetchone()
        rows = c.execute(
            """SELECT c.id, c.title, c.project_name, c.project_id,
                      c.committed_date, d.total_additions, d.total_deletions,
                      d.files_changed
               FROM commits c
               LEFT JOIN commit_diffs d ON c.id = d.commit_id
               WHERE c.author_email=? AND c.committed_date >= ?
               ORDER BY c.committed_date DESC
               LIMIT ? OFFSET ?""",
            (email, cutoff, limit, offset)).fetchall()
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
    """保存 URL / Key / Format. key 空串则保持旧值 (前端不回填明文 key)"""
    body = request.get_json(silent=True) or {}
    cfg = get_ai_config()
    url = (body.get("url") or "").strip()
    fmt = (body.get("format") or "").strip()
    key = body.get("key") or ""
    if url:
        cfg["url"] = url
    if fmt in ("openai", "anthropic"):
        cfg["format"] = fmt
    if key:
        cfg["key"] = key
    save_ai_config(cfg)
    return jsonify(ok=True)


@app.route("/api/ai/models/scan", methods=["POST"])
def api_ai_models_scan():
    """用表单里的 url/key/format 拉上游 /models, 命中则连同配置一起落库"""
    body = request.get_json(silent=True) or {}
    cfg = get_ai_config()
    url = (body.get("url") or cfg["url"]).strip()
    fmt = (body.get("format") or cfg["format"]).strip()
    key = body.get("key") or cfg["key"]
    if not url or not key:
        return jsonify(error="未配置 URL 或 Key"), 400
    try:
        models = scan_ai_models(url, key, fmt)
    except Exception as e:
        return jsonify(error=f"扫描失败: {e}"), 502
    if not models:
        return jsonify(error="未扫描到任何模型, 检查 URL / 格式 / Key 是否匹配"), 502
    cfg.update({"url": url, "format": fmt, "models": models, "default_model": models[0]})
    if body.get("key"):
        cfg["key"] = body["key"]
    save_ai_config(cfg)
    log.info("AI 模型扫描: %s 命中 %d 个 (%s)", url, len(models), fmt)
    return jsonify(models=models, default=models[0])


@app.route("/api/commits/<commit_id>/diff")
def api_commit_diff(commit_id):
    """完整 diff(前端详情弹窗用, 带内存缓存)"""
    with db() as c:
        row = c.execute("SELECT project_id FROM commits WHERE id=?", (commit_id,)).fetchone()
        if not row:
            row = c.execute("SELECT project_id FROM commit_diffs WHERE commit_id=?", (commit_id,)).fetchone()
    if not row:
        return jsonify(error="commit 不存在"), 404
    diff = fetch_full_commit_diff(row["project_id"], commit_id)
    if not diff:
        return jsonify(error="diff 获取失败"), 502
    return jsonify(commit_id=commit_id, project_id=row["project_id"], **diff)


@app.route("/api/projects/<int:project_id>/context")
def api_project_context(project_id):
    """预览将发送给 AI 的项目上下文"""
    return jsonify(project_id=project_id, context=build_project_context(project_id))


@app.route("/api/ai/chat", methods=["POST"])
def api_ai_chat():
    body = request.get_json(silent=True) or {}
    cfg = get_ai_config()
    models = cfg["models"]
    model = body.get("model") or (models[0] if models else "")
    if models and model not in models:
        model = models[0]
    context_type = body.get("context_type")
    context_id = body.get("context_id")
    user_msg = (body.get("message") or "").strip()
    history = body.get("history", []) or []
    if not user_msg:
        return jsonify(error="message 不能为空"), 400
    if not cfg.get("key"):
        return jsonify(error="未配置 AI Key, 请在 AI 设置里配置"), 503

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
        if h.get("role") in ("user", "assistant") and h.get("content"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_msg})

    log.info("AI 审阅: model=%s context=%s/%s", model, context_type, context_id)
    return Response(stream_with_context(ai_stream(messages, model, cfg)),
                    mimetype="text/event-stream")


# --------------------------------------------------------------------------- #
# 启动初始化: gunicorn (app:app) 和 python app.py 都会走到这里
# ponytail: 建 table + 起轮询线程放模块级; gunicorn 多 worker 会各自起一份, provider 级幂等兜底重复拉取
init_db()
if PROVIDERS:
    threading.Thread(target=poll_loop, daemon=True).start()
    threading.Thread(target=background_file_scanner, daemon=True).start()
else:
    log.warning("无可用 provider (配 providers.json 或 .env 的 GITLAB_TOKEN), 仅 webhook 模式")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, threaded=True)
