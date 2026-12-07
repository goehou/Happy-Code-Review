# Happy Code Review

> 一个面向小团队的多平台代码监控与 AI 审阅看板。把 GitLab、GitHub、Gitee 的推送、提交和 diff 汇总到网页，按仓库和分支授权团队成员查看。

后端使用 Python、Flask 和 SQLite，运行入口为 `app.py`。从旧版升级时，先查看[登录与数据库迁移步骤](#从旧版本升级)。

---

## 功能一览

### 看板

| 标签页 | 内容 |
|---|---|
| 概览 | 近 40 天提交趋势、活跃贡献者、可见项目和 diff 数量。具备项目管理权限时可在项目范围内查看语言统计。 |
| 推送 | Webhook 记录推送人、目标分支、提交说明和平台提供的文件变动。 |
| 代码库 | 同步仓库清单。项目管理人可查看代码汇总，并进入「成员与权限」。 |
| 提交 | 查看提交和逐行 diff。贡献者列表可展开某人的近 30 天提交。 |

从导航栏选择实例、项目和分支。看板按权限和所选范围查询，再计算统计和分页。卡片内的搜索用于过滤当前页，点击卡片标题可以展开或收起。点「详情」查看平台返回的 diff，点「审阅」打开 AI 面板。项目级审阅面向站点管理员和项目管理人，开发者可以审阅已获授权的提交。

### 多平台支持

一个 `providers.json` 可以配置多个实例。三个平台都支持仓库与分支轮询、推送事件接收和 diff 拉取。

| 平台 | `api_base` 示例 | Webhook 校验 |
|---|---|---|
| GitLab | `https://gitlab.example.com` | `X-Gitlab-Token` |
| GitHub | `https://api.github.com` | `X-Hub-Signature-256` HMAC 签名 |
| Gitee | `https://gitee.com/api/v5` | `X-Gitee-Token` |

首次同步抓取每个分支最近 20 条提交，之后从已确认的提交增量更新。Webhook 收到推送后先去重入库，再由后台补抓 diff。提交列表会在 diff 就绪前显示「等待补抓 diff」。

---

## 快速开始

### 1. 安装

```bash
git clone https://github.com/goehou/Happy-Code-Review.git
cd Happy-Code-Review
python -m pip install -r requirements.txt
```

### 2. 配置仓库实例

复制示例，填写要启用的实例和只读 token。示例里的其他实例可以删除，或将其 `enabled` 设为 `false`。

```bash
cp providers.json.example providers.json
```

```json
[
  {
    "name": "company-gitlab",
    "platform": "gitlab",
    "api_base": "https://gitlab.example.com",
    "token": "<只读 token>",
    "webhook_secret": "<随机 Webhook 密钥>",
    "enabled": true
  }
]
```

老部署可以通过 `.env` 中的 `GITLAB_URL`、`GITLAB_TOKEN`、`WEBHOOK_SECRET` 配置单个 GitLab 实例。应用在 `providers.json` 未提供可用实例时读取这组变量。

### 3. 配置看板登录

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

在 `.env` 填写 `DASHBOARD_ADMIN_PASSWORD`，并将生成的随机字符串填入 `DASHBOARD_SESSION_KEY`。会话密钥至少需要 32 个字符。在本机用 HTTP 调试时可将 `DASHBOARD_SECURE_COOKIE` 设为 `false`，HTTPS 部署保留默认值 `true`。

### 4. 启动

```bash
python app.py
```

本机访问 `http://127.0.0.1:5000/login`，用 `admin` 和配置的密码登录。仓库清单和代码汇总会在后台更新。用 Docker 或 systemd 长期运行时，通过 HTTPS 反代地址访问。

### 5. 配置 Webhook

- **URL** 填仓库平台能访问的 `/webhook` 地址，例如 `https://review.example.com/webhook`。
- **Secret 或 Token** 使用对应实例的 `webhook_secret`。使用 `.env` 配置单个 GitLab 实例时，填写 `WEBHOOK_SECRET` 的值。
- **触发事件** 选择 Push。

| 平台 | 配置位置 |
|---|---|
| GitLab | `项目 → Settings → Webhooks`(或 `Admin → System Hooks` 全实例) |
| GitHub | `仓库 → Settings → Webhooks` |
| Gitee | `仓库 → 管理 → WebHooks` |

看板通过 `X-Gitlab-Event`、`X-GitHub-Event`、`X-Gitee-Event` 请求头识别平台，再按实例验证密钥或签名。

---

## 项目成员与分支权限

| 角色 | 能访问的数据和操作 |
|---|---|
| 站点管理员 | 查看全部项目，创建或停用个人账号，指派项目管理人，配置 AI 服务。 |
| 项目管理人 | 查看所管项目的全部分支、仓库级统计和审阅上下文，添加开发者、审批入组申请并分配可见分支。 |
| 开发者 | 通过个人邮箱登录，从获授权的分支查看推送、提交、diff、贡献者统计和提交级 AI 审阅。 |

1. 打开登录页下方的「注册个人账号」，用邮箱和 12–128 字符的密码自助注册，注册后自动登录。新账号没有项目成员资格，看不到任何仓库数据。
2. 访问「申请加入项目」，输入管理人的完整邮箱、选择项目并提交申请。管理人在「成员与权限」审批。管理人可以按邮箱直接添加已有账号，也可以由站点管理员在「账号管理」预建账号。
3. 开发者入组时分支授权为空。管理人为成员勾选分支后点击「保存分支权限」。改动、撤销授权或移除成员从下一次请求生效，diff 直链和 AI 审阅同样检查权限。

管理人可以回看已采集的删除分支。系统收到分支删除事件或轮询发现分支消失时会撤销该分支的授权，同名分支重建后需要重新授予。Push Webhook 可以记录两次轮询之间发生的删除和重建。

## AI 审阅

在 `.env` 设置 `AI_BASE_URL`，例如 `https://ai.example.com/v1`。站点管理员通过 AI 面板的齿轮打开「AI 设置」，选择 OpenAI 兼容或 Anthropic 兼容格式。API Key 可从 `AI_API_KEY` 读取，也可由站点管理员在看板保存。模型可以用 `AI_MODELS` 指定，或从配置的上游「扫描模型」。

提交级审阅发送提交说明和平台返回的 diff，差异过长时可能省略后续文件。项目级审阅发送仓库概况、部分文件路径、README 摘录和最近提交。回答流式输出，审阅会话可在当前页面切换。

## 配置项参考

### `.env`

| 变量 | 默认 | 说明 |
|---|---|---|
| `DASHBOARD_ADMIN_PASSWORD` | — | 站点管理账号 `admin` 的登录密码 |
| `DASHBOARD_SESSION_KEY` | — | 至少 32 个字符的随机会话签名密钥 |
| `DASHBOARD_SECURE_COOKIE` | `true` | HTTPS 会话 Cookie。仅在本机 HTTP 调试时设为 `false` |
| `AI_BASE_URL` | — | 固定的 AI 服务地址，旧网页设置中的地址需要填写到这里 |
| `AI_API_KEY` | — | 上游 API Key，网页中已保存的 Key 仅在地址匹配时继续使用 |
| `AI_MODELS` | `GLM-5.2,DeepSeek-V4` | 逗号分隔的默认模型列表。扫描结果可覆盖该列表。 |
| `PORT` | `5000` | 直接运行 `python app.py` 时的监听端口。 |
| `POLL_MINUTES` | `15` | 轮询间隔，单位为分钟。 |
| `DB_PATH` | `gitlab_monitor.db` | SQLite 路径 |
| `VERIFY_SSL` | `true` | 仓库平台 API 是否校验证书。AI 服务始终校验证书 |
| `GITLAB_URL` / `GITLAB_TOKEN` / `WEBHOOK_SECRET` | — | 无 providers.json 时的回退单实例配置 |

### `providers.json`

每个实例包含 `name`、`platform`、`api_base`、`token`、`webhook_secret` 和 `enabled`。同一平台使用不同的实例名，名称中请避开冒号。

---

## HTTP 接口

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/` | 看板 |
| GET / POST | `/login` | 打开或提交登录表单 |
| GET / POST | `/register` | 自助注册个人账号，成功后自动登录 |
| POST | `/logout` | 退出登录 |
| GET / POST | `/manage/accounts` | 站点管理员创建、启用或停用个人账号 |
| GET / POST | `/projects/<project_id>/members` | 管理项目成员、入组审批及分支授权 |
| GET / POST | `/join` | 个人账号查找项目、提交入组申请并查看状态 |
| GET | `/health` | 健康检查 |
| POST | `/webhook` | 接收推送(多平台自动路由) |
| GET | `/api/events` | 推送事件列表 |
| GET | `/api/contributors` | 贡献者列表 |
| GET | `/api/contributors/commits?email=&limit=&offset=&days=30` | 贡献者提交 |
| GET | `/api/commits/<commit_id>/diff` | 使用 `{project_id}:{sha}` 读取有权查看的提交 diff |
| POST | `/api/commits/refresh-diffs` | 站点管理员通知后台补抓 diff，发送 JSON `{}` |
| GET | `/api/ai/models` | 可用 AI 模型 |
| GET / POST | `/api/ai/config` | 站点管理员读取或保存 AI 设置 |
| POST | `/api/ai/models/scan` | 站点管理员从配置的上游扫描模型 |
| GET | `/api/projects/<project_id>/context` | 站点管理员或项目管理人预览项目 AI 上下文 |
| POST | `/api/ai/chat` | AI 对话，通过 SSE 返回流式回答 |

网页和 API 使用同一个登录会话，`/health` 可直接探测，`/webhook` 使用平台验签。表单 `POST` 提交隐藏的 `csrf_token`，API `POST` 发送 JSON 并携带 `X-CSRF-Token`。未登录的 API 请求返回 `401`，缺少操作权限或 CSRF 校验失败返回 `403`，越权读取 diff 或项目上下文返回 `404`。

`/`、`/api/events`、贡献者接口、diff 详情和提交级 AI 审阅可用 `provider`、`project` 和 `branch` 缩小范围。`provider` 使用 `平台:实例名`，`project` 使用仓库 ID，`branch` 使用分支下拉框中的数字 ID。路径中的项目 ID 或提交 ID 含有 `owner/repo` 时，可以对整个 ID 做 URL 编码。旧的 `平台:实例:SHA` diff 地址在可见范围内只有一个匹配项时仍可查询。

---

## 代码结构

```
Happy-Code-Review/
├── app.py                    # 路由、登录授权、平台适配、轮询与 AI
├── templates/dashboard.html  # 共用页面框架、看板导航与筛选
├── templates/dashboard/      # 概览、仓库活动、审阅、登录及权限视图
├── static/dashboard.css      # 共用样式（深空 HUD 主题）
├── static/dashboard.js       # 看板交互，独立静态资源，带版本串缓存
├── tests/test_app.py         # 同步、权限、迁移与浏览器回归测试
├── providers.json.example    # 多平台配置示例
├── .env.example              # 部署配置示例
├── requirements.txt
├── Dockerfile / docker-compose.yml
├── DESIGN.md                 # 链路与设计思路
└── cli_inspect.py            # 命令行排查工具
```

`app.py` 分块:

| 块 | 职责 |
|---|---|
| `Provider` 与三个平台适配器 | 统一仓库、分支、提交、diff 和 Webhook 数据 |
| `webhook()` / `store_push()` | Webhook 验签、去重与分支变动入库 |
| `poll_loop()` / `sync_recent_commits()` | 仓库和分支轮询同步 |
| `scan_changed_projects()` | 按轮询返回的活动时间扫描新增和变更仓库 |
| `diff_loop()` / `fetch_recent_diffs()` | 后台串行补抓尚未入库的 diff |
| `authorize_dashboard()` / `visible_data()` | 会话认证、CSRF 校验和数据访问范围 |
| `build_project_context()` / `build_commit_context()` | 组装有权查看的审阅上下文 |
| `ai_stream()` | OpenAI 与 Anthropic 兼容的流式转发 |

SQLite 保存仓库、分支、推送、提交及 diff，也保存个人账号、项目成员、入组申请和分支授权。项目 ID 使用 `{platform}:{instance}:{remote_id}`，提交 ID 使用 `{project_id}:{sha}`。一个提交可以关联多个分支，汇总时按提交 ID 去重。

---

## 部署

### Docker

按快速开始准备 `.env` 和 `providers.json`，然后运行以下命令。

```bash
docker compose up -d --build
docker compose logs -f
```

Compose 通过 `env_file` 读取 `.env`，将 `providers.json` 以只读方式挂载进容器。SQLite 数据保存在宿主机的 `./data/gitlab_monitor.db`。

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

同一 SQLite 数据库应由一个应用进程运行后台任务。Docker 和以上 systemd 示例均配置为一个 Gunicorn worker、四个请求线程。

### 从旧版本升级

1. 停止旧进程并备份 SQLite 文件。
2. 在 `.env` 设置 `DASHBOARD_ADMIN_PASSWORD` 和至少 32 个字符的 `DASHBOARD_SESSION_KEY`。此前在网页配置过 AI 的部署，需要把对应的服务地址填入 `AI_BASE_URL`，使已保存的 Key 和模型继续匹配。
3. 启动新版本，应用会自动迁移旧库并保留推送、提交和 diff。首轮同步会给可确认归属的提交建立分支关联，归属未确认的历史由对应项目管理人查看。
4. 用 `admin` 登录并创建个人账号，再为仓库指派管理人。原先使用 `DASHBOARD_PASSWORD` 和 HTTP Basic `viewer` 的用户改用个人邮箱账号。

回滚时停止服务，恢复升级前的程序和 SQLite 备份，再重新启动。

## 回归测试

```bash
python -m unittest discover -s tests -v
```

已有 Playwright 和 Chromium 时，同一命令也会检查浏览器中审阅会话的切换。

## 安全注意

- 将真实 token 和密码放在已被 Git 忽略的 `providers.json` 或 `.env` 中。
- 仓库 token 只授予读取所需仓库数据的权限，例如 GitLab 的 `read_api`。
- 每个实例使用不同的 `webhook_secret`。密钥留空时，该实例的 Webhook 请求会被拒绝。
- 使用 HTTPS 反代访问看板，并在反代对 `/login` 设置登录频率限制。Webhook 继续使用各平台的密钥或签名。
- SQLite 文件定期备份。

---

## 设计思路

Webhook 接收推送，API 轮询补齐仓库、分支和提交，两条链路共用一个 SQLite 库。看板按当前用户计算数据范围，AI 审阅沿用同一权限校验。链路设计见 [`DESIGN.md`](DESIGN.md)。

---

## 友情链接

- [linux.do](https://linux.do)
