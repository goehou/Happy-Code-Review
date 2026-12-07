# GitLab 监控系统 — 链路与设计

> 本文只回答两个问题:**数据怎么从 GitLab 一路流到你的看板(链路通)**,
> 以及**为什么这么设计(设计思路)**。部署步骤见 `README.md`。

---

## 第一部分:链路通

你的三个需求,在链路上对应**两条独立的数据通路**,最后汇到同一个看板:

```
                          ┌─────────────────────────────┐
                          │  自建 GitLab 实例             │
                          │  gitlab.example.com      │
                          └──────┬───────────────┬───────┘
                                 │               │
              ① 实时链路          │               │   ② 准实时链路
              (push 发生即推)     │               │   (定时拉,每15分钟)
                                 ▼               ▼
        ┌──────────────────────────┐   ┌──────────────────────────┐
        │  Webhook 出口             │   │  REST API                │
        │  POST /webhook            │   │  GET /projects           │
        │  带 X-Gitlab-Token 校验    │   │  GET /projects/:id/      │
        └─────────────┬─────────────┘   │      repository/commits  │
                      │                  └─────────────┬─────────────┘
                      │                                │
                      ▼                                ▼
        ┌──────────────────────────────────────────────────────────┐
        │              GitLab Monitor (app.py)                      │
        │                                                          │
        │   webhook()        ──校验 secret──► store_push()          │
        │   poll_loop()      ──带 token 拉取──► sync_projects()     │
        │                                   └► sync_recent_commits │
        │                          │                             │  │
        │                          ▼                             ▼  │
        │              ┌────────────────────────────────┐          │
        │              │          SQLite                 │          │
        │              │  push_events / commits / projects│         │
        │              └───────────────┬────────────────┘          │
        │                              ▼                           │
        │                     dashboard() 渲染                     │
        └──────────────────────────────┬───────────────────────────┘
                                       ▼
                                 浏览器看板
              ①最近推送(谁/推了什么)  ②代码库有什么  ③贡献者
```

### 1.1 实时链路:Webhook(push 发生 → 1 秒内到看板)

这一路解决**「谁推了 / 推了什么」**,核心是让 GitLab 主动把推送事件推过来。

| 跳 | 起点 → 终点 | 通的条件 | 载荷 |
|---|---|---|---|
| 1 | GitLab push 发生 → GitLab 内部 | GitLab 自身 | 生成 push event JSON |
| 2 | GitLab → Monitor 的 `/webhook` | **网络可达**:GitLab 能访问 `http://<monitor内网IP>:5000/webhook` | HTTP POST + `X-Gitlab-Token` 头 |
| 3 | 进 Flask → 校验 | `WEBHOOK_SECRET` 与 GitLab 侧一致 | 通过则处理,否则 403 |
| 4 | `store_push()` → SQLite | 本地 | 写入 `push_events` + `commits` 两张表 |
| 5 | `dashboard()` 读表 → 浏览器 | 刷新页面 | 看板第①块 |

**打通这条链路你只做两件事:**
1. 让 GitLab 能访问 monitor 机器的 5000 端口(同网段最省事;跨网段加反代)。
2. 在 GitLab `项目/Webhooks`(或 `Admin/System Hooks` 全实例)填 URL + Secret + 勾 Push events。

> Webhook 是"推"模型,GitLab 主动发,monitor 只需被动接收。所以 **monitor 不需要能反连 GitLab**,这一路对 monitor 的网络要求最小:只要被 GitLab 访问到即可。

### 1.2 准实时链路:API 轮询(定时拉,解决"代码库有什么")

这一路解决**「代码库有什么」**和历史提交补全。Webhook 只能抓"配置之后发生的"推送,看不到**已有仓库清单和历史提交**,所以必须有拉取链路。

| 跳 | 起点 → 终点 | 通的条件 | 载荷 |
|---|---|---|---|
| 1 | Monitor → GitLab API | **网络可达 + token**:monitor 能访问 `gitlab.example.com`,带 `PRIVATE-TOKEN` | GET 请求 |
| 2 | GitLab 鉴权 | token 有 `read_api` 权限 | 返回 JSON |
| 3 | `gl_paginate()` 翻页 | `per_page=100` 循环 | 汇总项目/提交 |
| 4 | `sync_projects()` / `sync_recent_commits()` → SQLite | 本地 | 写 `projects` + `commits` |
| 5 | `dashboard()` 读表 → 浏览器 | 刷新 | 看板第②③块 |

**打通这条链路你要做两件事:**
1. monitor 机器能解析并访问 `gitlab.example.com`(你已确认 VPN 可达,此项满足)。
2. 在 `.env` 填 `GITLAB_TOKEN`(只要 `read_api` 只读权限)。

> 轮询是"拉"模型,monitor 主动连 GitLab。这一路要求 **monitor 能正向访问 GitLab**。和实时链路方向相反,两者互补。

### 1.3 链路自检清单(部署后逐项验证)

每条链路都能独立验证,出问题一眼定位卡在哪一跳:

```
# ① API 链路(拉)—— 能通则②代码库清单会自动出现
curl -s -m 10 --header "PRIVATE-TOKEN: <你的token>" \
  https://gitlab.example.com/api/v4/version
# 期望: {"version":"x.y.z",...}   卡住→网络/token 权限问题

# ② Webhook 链路(推)—— monitor 起来后,健康检查
curl -s http://<monitorIP>:5000/health
# 期望: {"ok":true}

# ③ 端到端—— GitLab Test Push 后,看 monitor 日志应出现
#    "push 入库: <谁> -> <项目> (N commits)"
```

**两条链路可分别独立工作**:只有 token 没 webhook → 看得到代码库和历史提交,但新推送要等下一轮轮询;只有 webhook 没 token → 实时看到推送,但没有代码库清单。**都配齐**才完整。

---

## 第二部分:设计思路

### 2.1 从需求倒推机制(最重要的一步)

先把"你要看的"映射到"GitLab 给的能力",选型就自然出来了:

| 你要看的 | 实时性 | 对应机制 | 为什么 |
|---|---|---|---|
| 谁推了 | 实时 | **Webhook** push 事件 | 推送发生即推送事件,延迟<1s,不用轮询 |
| 推了什么 | 实时 | **Webhook** 的 `commits[]` | 事件载荷里就带 commit message + 文件增删改 |
| 代码库有什么 | 准实时 | **REST API** 轮询 | 仓库清单是存量数据,轮询足够;webhook 抓不到已有项目 |

**结论:Webhook 管"事件流(增量)",API 轮询管"存量(全量)"。** 这是一条分界线:实时增量用推、存量用拉。混用任何一种都覆盖不全——只用轮询会有延迟且压 GitLab,只用 webhook 拿不到历史和清单。

### 2.2 为什么不用其他方案

| 方案 | 否决理由 |
|---|---|
| 纯轮询 `/events` | 有延迟(15min),高频轮询压 GitLab;且 events API 只返回近 7 天,历史留不住 |
| 纯 Webhook | 抓不到配置前的历史;拿不到完整项目清单;GitLab 实例级事件需 system hook 权限 |
| GitLab 自带 Prometheus | 偏运维指标(CI/资源/DB),**不含"谁推了什么"**,业务监控不覆盖 |
| 直接读 GitLab DB | 脆弱、升级即坏、有合规风险,远不如走稳定 API |
| MQ/Kafka 解耦 | 对内网小团队是过度设计;webhook 直接落库足够,流量大再加 |

### 2.3 架构原则:能小不小

1. **单进程 + 单文件 `app.py`**:Webhook 接收、轮询、看板三块在一个 Flask 进程里,后台轮询用 daemon 线程。内网小团队零运维。
2. **SQLite 落库**:零配置、单文件、够并发。压不上来之前不引入 Postgres。
3. **最小权限**:仓库 token 只读，Webhook 校验平台签名或密钥。看板需要登录，只有管理员能配置部署指定的 AI 服务。
4. **两条链路解耦**:webhook 链路挂了不影响轮询,反之亦然;各自独立写库,看板合并读。

> 这些都是有明确天花板的刻意的简化:`# ponytail: 单进程 + 线程轮询,单机内网够用;横向扩展或高吞吐时再拆 worker + MQ`。天花板清晰,升级路径也清晰。

### 2.4 数据模型(3 张表,对应三类信息)

```
projects      代码库有什么     id / 路径 / 默认分支 / 可见性 / 最后活动  ← 轮询链路写
push_events   谁推了+推了什么  谁 / 项目 / 分支 / commit数 / commits JSON ← webhook链路写
commits       提交明细         SHA / 作者 / 标题 / 增删行 / 链接          ← 两条链路都会写(去重)
```

**设计要点:**
- `push_events` 保存事件中的提交快照。Webhook 按平台投递标识去重，缺少标识时使用请求体摘要。入库后立即确认，后台再补抓 diff。
- `commits` 和 `commit_diffs` 使用 `{project_id}:{sha}` 作为标识。同一仓库的 Webhook 与轮询合并同一提交，原仓库和 fork 各自保留归属。
- `commits` 同时记 `additions/deletions`,支持"谁贡献多/谁爱删代码"这类统计(看板第③块)。

### 2.5 演进路径(按需,别一步到位)

当前是"能看"的最小形态。需求长大时,每一步都是**加法,不是重写**:

```
能看(现在)                能告警                      能分析
─────────                 ────────                   ────────
app.py + SQLite    →      store_push() 里加规则  →   SQLite 换 Postgres
网页看板                   推到企业微信/钉钉          接 Grafana 看趋势
                          (推main/含secret/非工作时间)  (每人/每项目提交曲线)
                                                          │
                                                          ▼
                                              全局审计:加 System Hooks
                                              (谁建项目/加key) + 代码扫描
```

- **告警**是性价比最高的下一步:在 `store_push()` 里加几行规则,命中就 POST 到企微/钉钉 webhook。"监控"从"能看"升级成"会喊"。
- **Grafana** 只在要看长期趋势时才上;SQLite 数据源或迁 Postgres,数据模型不变。
- **System Hooks** 需要实例管理员权限,做全局审计(项目增删/key 变更)时才加,普通团队用不上。

### 2.6 一句话总结设计

> **Webhook 抓增量(谁推了/推了什么,实时推),API 轮询抓存量(代码库有什么,定时拉),两路落同一个 SQLite,一个看板合并读。**
> 能小不小,每一步演进都是加法。

---

## 附:链路 vs 思路 速查

| 维度 | 实时链路(Webhook) | 准实时链路(API 轮询) |
|---|---|---|
| 方向 | GitLab → Monitor(推) | Monitor → GitLab(拉) |
| 触发 | push 事件发生 | 定时器(15min) |
| 解决 | 谁推了 / 推了什么 | 代码库有什么 / 历史提交 |
| 网络要求 | GitLab 能访问 monitor | monitor 能访问 GitLab |
| 鉴权 | `WEBHOOK_SECRET` | `PRIVATE-TOKEN`(read_api) |
| 写哪张表 | push_events, commits | projects, commits |
| 失败影响 | 丢实时(可后补) | 清单延迟更新 |
