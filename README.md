# Happy Code Review

> 多平台代码监控 + AI 代码审阅看板。把你的 GitLab / GitHub / Gitee
> 仓库活动(谁推了什么、代码库里有什么、最近提交 diff)聚合到一个网页,
> 并能对任意项目或提交一键发起 AI 代码审阅。

Python + Flask + SQLite,单文件 `app.py`。内网小团队零运维。

---

## 功能一览

### 看板 6 个模块(`/`)

| # | 模块 | 内容 |
|---|---|---|
| ① | 最近推送 | Webhook 实时捕获:谁推了 / 推到哪个分支 / 每次 commit 的 message + 文件增删改 |
| ② | 代码库 | API 轮询同步:项目路径 / 默认分支 / 可见性 / 最后活动 / 平台 |
| ③ | 贡献者提交 | 按贡献者筛选,展开其近 30 天提交,可加载更多 |
| ④ | 代码汇总 | 后台扫描的代码结构:每个项目文件数 / 语言分布 / 扫描时间 |
| ⑤ | 提交扫描 | 实时拉取的提交 diff:增删行 / 变更文件明细,可点开看完整 diff |
| ⑥ | 语言统计 | 全平台聚合的语言(后缀)占比条形图 |

### 交互特性

- **实例筛选**通过导航栏选择具体的 GitLab / GitHub / Gitee 实例。看板先按实例查询，再分页。
- **模块内搜索**:每个模块卡片头右侧带搜索框(下拉框 + 搜索框二合一),
  输入即过滤当前页，结果与所选实例一致。
- **卡片折叠**:点卡片头展开/收起
- **Diff 详情弹窗**:点提交「详情」看完整逐行 diff(增删行高亮)
- **AI 代码审阅**:
  - 每个项目 / 提交旁有「审阅」按钮,一键绑定上下文并打开 AI 对话面板
  - 浮动面板支持多模型切换、多会话历史(本地持久化)、流式输出
  - 项目上下文 = 元信息 + 代码结构 + 文件树 + README + 最近提交
  - 提交上下文 = 元信息 + 完整 message + 完整 diff

### 多平台支持

一个 `providers.json` 配置任意多个实例,自动路由:

| 平台 | 轮询同步 | Webhook 实时 | diff 拉取 |
|---|---|---|---|
| GitLab | ✅ | ✅(X-Gitlab-Token 校验) | ✅ |
| GitHub | ✅ | ✅(HMAC 签名校验) | ✅ |
| Gitee | ✅ | ✅(X-Gitee-Token 校验) | ✅ |

---

## 快速开始

### 1. 安装

```bash
cd gitlab-monitor
pip install -r requirements.txt
```

### 2. 配置 providers

复制示例并填入你的实例:

```bash
cp providers.json.example providers.json
```

`providers.json` 每个实例一项:

```jsonc
[
  {
    "name": "company-gitlab",          // 实例名(看板显示用)
    "platform": "gitlab",              // gitlab | github | gitee
    "api_base": "https://gitlab.example.com",
    "token": "glpat-xxxxxxxxxxxxxxxx", // 只读 token 即可
    "webhook_secret": "随机串",         // 与平台侧 webhook 配置一致
    "enabled": true
  }
]
```

> **向后兼容**:没有 `providers.json` 时,回退读 `.env` 里的单个
> `GITLAB_URL` / `GITLAB_TOKEN` / `WEBHOOK_SECRET`(旧部署不用改)。

### 3. 配置看板登录和 AI 审阅

```bash
cp .env.example .env
```

设置 `DASHBOARD_PASSWORD` 或 `DASHBOARD_ADMIN_PASSWORD` 后才能打开看板。用户名分别为 `viewer` 和 `admin`，请使用不同的强密码。两种账号均可浏览和发起 AI 审阅，只有 `admin` 可以保存 AI 设置和扫描模型。`/webhook` 仍使用平台验签，`/health` 可供直接探测。

AI 审阅可选。上游地址由部署环境的 `AI_BASE_URL` 决定，管理员可在看板调整该地址对应的接口格式和 Key。

| 变量 | 说明 |
|---|---|
| `AI_BASE_URL` | 固定的 OpenAI / Anthropic 兼容接口地址，例如 `https://ai.example.com/v1` |
| `AI_API_KEY` | 上游 API Key，也可由管理员在看板保存 |
| `AI_MODELS` | 模型列表,逗号分隔,看板下拉可切换 |

### 4. 启动

```bash
python app.py
# Running on http://0.0.0.0:5000
```

打开 `http://<本机IP>:5000`,「代码库」「代码汇总」应已自动同步。
配置 webhook 后,「最近推送」「提交扫描」实时出现。

### 5. 配置 Webhook(让推送实时到看板)

在各平台对应位置填:

- **URL**: `http://<monitor内网IP>:5000/webhook`
- **Secret / Token**: 与 `providers.json` 里该实例的 `webhook_secret` **完全一致**
- **Trigger**: 勾选 **Push events**

| 平台 | 配置位置 |
|---|---|
| GitLab | `项目 → Settings → Webhooks`(或 `Admin → System Hooks` 全实例) |
| GitHub | `仓库 → Settings → Webhooks` |
| Gitee | `仓库 → 管理 → WebHooks` |

> webhook 是多平台自动路由的:按请求头(`X-Gitlab-Event` /
> `X-GitHub-Event` / `X-Gitee-Event`)识别来源,用对应 provider 验签 + 解析。

---

## 配置项参考

### `.env`

| 变量 | 默认 | 说明 |
|---|---|---|
| `DASHBOARD_PASSWORD` | — | `viewer` 登录密码，留空禁用此账号 |
| `DASHBOARD_ADMIN_PASSWORD` | — | `admin` 登录密码，留空禁用此账号 |
| `AI_BASE_URL` | — | 固定的 AI 服务地址，旧网页设置中的地址需要填写到这里 |
| `AI_API_KEY` | — | 上游 API Key，网页中已保存的 Key 仅在地址匹配时继续使用 |
| `AI_MODELS` | — | 逗号分隔的模型列表 |
| `PORT` | `5000` | 监听端口 |
| `POLL_MINUTES` | `15` | 轮询间隔(项目多可调大) |
| `DB_PATH` | `gitlab_monitor.db` | SQLite 路径 |
| `VERIFY_SSL` | `true` | 仓库平台 API 是否校验证书。AI 服务始终校验证书 |
| `GITLAB_URL` / `GITLAB_TOKEN` / `WEBHOOK_SECRET` | — | 无 providers.json 时的回退单实例配置 |

### `providers.json`

每项字段:`name` / `platform` / `api_base` / `token` / `webhook_secret` / `enabled`。

---

## HTTP 接口

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/` | 看板 |
| GET | `/health` | 健康检查 |
| POST | `/webhook` | 接收推送(多平台自动路由) |
| GET | `/api/events` | 推送事件列表 |
| GET | `/api/contributors` | 贡献者列表 |
| GET | `/api/contributors/commits?email=&limit=&offset=&days=30` | 贡献者提交 |
| GET | `/api/commits/<commit_id>/diff` | 使用 `{project_id}:{sha}` 获取提交完整 diff |
| POST | `/api/commits/refresh-diffs` | 通知后台补抓 diff，发送 JSON `{}` |
| GET | `/api/ai/models` | 可用 AI 模型 |
| GET/POST | `/api/ai/config` | 管理员读取或保存 AI 设置 |
| POST | `/api/ai/models/scan` | 管理员从固定上游扫描模型 |
| GET | `/api/projects/<id>/context` | 项目 AI 上下文 |
| POST | `/api/ai/chat` | AI 对话(SSE 流式) |

`/`、`/api/events` 和贡献者接口支持 `?provider=平台:实例名`。URL 中带有 `owner/repo` 的项目或提交标识可以整体做 URL 编码。旧的 `平台:实例:SHA` diff 地址在 SHA 仅对应一个仓库时仍可查询。

---

## 代码结构

```
gitlab-monitor/
├── app.py                    # 全部逻辑(路由 + providers + 轮询 + AI)
├── templates/dashboard.html  # 看板(单文件 HTML/CSS/JS)
├── providers.json.example    # 多平台配置示例
├── .env.example              # AI 等配置示例
├── requirements.txt
├── Dockerfile / docker-compose.yml
├── DESIGN.md                 # 链路与设计思路
└── cli_inspect.py            # 命令行排查工具
```

`app.py` 分块:

| 块 | 职责 |
|---|---|
| `Provider` + `GitLab/GitHub/GiteeProvider` | 三平台统一抽象:列表 / 提交 / diff / webhook 验签解析 |
| `webhook()` | 多平台路由 + 验签 + `store_push()` |
| `poll_loop()` / `sync_projects()` / `sync_recent_commits()` | 定时拉存量 |
| `scan_changed_projects()` | 按轮询返回的活动时间扫描新增和变更仓库 |
| `diff_loop()` / `fetch_recent_diffs()` | 串行补抓尚未入库的 diff |
| `build_project_context()` / `build_commit_context()` | 组装 AI 上下文 |
| `ai_stream()` | OpenAI 兼容 SSE 流式 |
| `dashboard()` + API 路由 | 看板与前端数据接口 |

SQLite 保存 `projects`、`push_events`、`commits`、`code_summary` 和 `commit_diffs`。项目 ID 使用 `{platform}:{instance}:{remote_id}`，提交 ID 使用 `{project_id}:{sha}`。

---

## 部署

### Docker

```bash
docker compose up -d --build
docker compose logs -f
```

数据落在 `./data/gitlab_monitor.db`。`providers.json` 和 `.env`
用 volume 或 bind mount 挂进容器。

### systemd

```ini
[Unit]
Description=GitLab Monitor
After=network.target

[Service]
WorkingDirectory=/opt/gitlab-monitor
EnvironmentFile=/opt/gitlab-monitor/.env
ExecStart=/opt/gitlab-monitor/venv/bin/gunicorn -b 0.0.0.0:5000 --workers 1 --threads 4 app:app
Restart=always

[Install]
WantedBy=multi-user.target
```

---

同一 SQLite 数据库应由一个应用进程运行后台任务。Docker 和以上 systemd 示例均配置为一个 Gunicorn worker、四个请求线程。

### 从旧版本升级

停下旧进程并备份 SQLite。给 `.env` 补充看板密码，使用网页 AI 设置的部署也需填写对应的 `AI_BASE_URL`。启动新版本时，应用会把 Gitee 数字项目 ID 和旧提交 ID 迁移为按仓库区分的 ID。迁移保留仍在库中的记录。以前已经被覆盖的仓库归属要靠下一轮同步补齐。需要回滚时恢复升级前的备份。

运行回归测试使用 `python -m unittest discover -s tests -v`。已有 Playwright 和 Chromium 时，同一命令也会检查浏览器中的会话切换。

## 安全注意

- `providers.json` 和 `.env` 已在 `.gitignore`,**别提交真实 token**。
- token 只给只读权限(GitLab `read_api`、GitHub `repo:read` 之类),别用 admin token。
- 每个实例使用不同的 `webhook_secret`。密钥留空时，该实例的 Webhook 请求会被拒绝。
- 通过 HTTPS 反代访问看板，保护 HTTP Basic 登录密码。Webhook 路径沿用各平台的密钥或签名校验。
- SQLite 文件定期备份。

---

## 设计思路

见 [`DESIGN.md`](DESIGN.md)。核心:

> **Webhook 抓增量**(谁推了 / 推了什么,实时推)+
> **API 轮询抓存量**(代码库有什么,定时拉),两路落同一个 SQLite,
> 一个看板合并读。多平台通过 provider 抽象统一,AI 审阅在看板上原地接入。

---

## 友情链接

- [linux.do](https://linux.do)
