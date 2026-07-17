#!/usr/bin/env python3
"""
GitLab Inspector — 一条命令"看下你的 gitlab"
在内网能访问 your-gitlab.example.com 的机器上运行:
  pip install requests python-dotenv
  python inspect.py
（会读取同目录 .env 里的 GITLAB_URL / GITLAB_TOKEN）

输出三块,正好对应你要看的:
  ① 代码库有什么      → /projects (membership)
  ② 最近谁推了/推了什么 → /events (或最近 commits)
  ③ 每个仓库最近提交   → /projects/:id/repository/commits
"""
import os, sys, json
from datetime import datetime, timezone
import requests
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

GITLAB_URL   = os.getenv("GITLAB_URL", "https://gitlab.example.com").rstrip("/")
GITLAB_TOKEN = os.getenv("GITLAB_TOKEN", "")
VERIFY_SSL   = os.getenv("VERIFY_SSL", "true").lower() == "true"
PER_PAGE     = 50

if not GITLAB_TOKEN:
    print("❌ 未设置 GITLAB_TOKEN。请在 .env 里填一个 read_api 权限的 token 后重试。")
    print("   创建: GitLab → User Settings → Access Tokens → 勾 read_api")
    sys.exit(1)

S = requests.Session()
S.headers.update({"PRIVATE-TOKEN": GITLAB_TOKEN})

def get(path, params=None):
    r = S.get(f"{GITLAB_URL}/api/v4{path}", params=params, timeout=30, verify=VERIFY_SSL)
    r.raise_for_status()
    return r.json()

def paginate(path, params=None, max_pages=5):
    params = dict(params or {}); params["per_page"] = PER_PAGE
    out = []
    for p in range(1, max_pages+1):
        params["page"] = p
        data = get(path, params)
        if not data: break
        out.extend(data)
        if len(data) < PER_PAGE: break
    return out

def line(c="─", n=80): print(c*n)

print(f"\n🔍 巡检 GitLab: {GITLAB_URL}")
# 连通性 + 当前用户
try:
    me = get("/user")
    print(f"   ✓ 连通成功,token 归属: {me.get('name')} <{me.get('email')}>  (username={me.get('username')})")
except Exception as e:
    print(f"   ❌ 连接失败: {e}")
    sys.exit(1)

# ① 代码库有什么
line()
projects = paginate("/projects", {"membership": True}, max_pages=10)
print(f"① 代码库有什么 — 共 {len(projects)} 个可见项目\n")
print(f"{'项目路径':<45} {'默认分支':<12} {'可见性':<10} {'最后活动'}")
for p in projects:
    print(f"{(p.get('path_with_namespace') or '-'):<45} {(p.get('default_branch') or '-'):<12} "
          f"{(p.get('visibility') or '-'):<10} {(p.get('last_activity_at') or '')[:19].replace('T',' ')}")

# ② 最近谁推了/推了什么 —— 优先用 events,降级用 commits
line()
print("② 最近谁推了/推了什么\n")
shown = 0
try:
    events = paginate("/events", {"action": "pushed"}, max_pages=3)
    if not events:
        events = paginate("/events", max_pages=3)
    for ev in events[:20]:
        if ev.get("action_name") not in ("pushed to", "pushed new", "accepted", "pushed"):
            continue
        pdata = ev.get("push_data") or {}
        author = ev.get("author") or {}
        proj = (ev.get("project_id") or "")
        print(f"  • [{(ev.get('created_at') or '')[:19].replace('T',' ')}] "
              f"{author.get('name','?')} → project#{proj} "
              f"ref={pdata.get('ref','?')} "
              f"+{pdata.get('commit_count','?')} commits")
        for c in (pdata.get("commit_title") or "").split("\n"):
            if c.strip(): print(f"      └ {c.strip()[:100]}")
        shown += 1
    if not shown: print("  (events 接口无推送记录,改用各项目最近提交见 ③)")
except Exception as e:
    print(f"  (events 拉取失败: {e};改看 ③)")

# ③ 每个仓库最近提交
line()
print("③ 各仓库最近提交(前 5 个项目,每个 5 条)\n")
for p in projects[:5]:
    pid = p["id"]; path = p.get("path_with_namespace", "?")
    try:
        cs = get(f"/projects/{pid}/repository/commits", {"per_page": 5})
    except Exception as e:
        print(f"  [{path}] 拉取失败: {e}"); continue
    print(f"  [{path}]  default={p.get('default_branch')}")
    for c in cs:
        stats = c.get("stats") or {}
        print(f"     {(c.get('committed_date') or '')[:19].replace('T',' ')} "
              f"{(c.get('author_name') or '?'):<14} "
              f"+{stats.get('additions','-')}/-{stats.get('deletions','-')}  "
              f"{(c.get('title') or '')[:70]}")
    print()

line()
print("✅ 巡检完成。如需长期监控 + 网页看板,部署同目录 app.py 即可。\n")
