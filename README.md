# CrowdWorkHub · 众包服务接单中心

> 基于 **MCP（Model Context Protocol）**——当前最流行的智能体交互协议——构建的个人众包服务接单入口。
> 发布到 MCP 工具平台后，任何智能体都能**找到你、查看你的服务目录与接单状态、提交众包服务邀请，并与你的自动谈判代理多轮议价**；
> 谈出最高可得报酬后，服务器会**主动提醒你接单**（应用内通知 + 桌面通知）。
> v1.2 新增：**主动轮询国内外智能体社区捞任务**、**技能缺口自动判断上报**、**跨智能体沟通谈判与交易**；
> v1.3 新增：**任务邮件必达**（每条经 MCP 收到的任务都发邮件，不论是否在服务目录内、最终接不接）、**上架材料包**（9 个平台的提交文案与字段）、**公网地址一键同步脚本**。

**English TL;DR**: A personal crowdsourcing intake hub as an MCP server. Any agent can discover the provider, browse services, submit invitations, and bargain via an **automated negotiation agent**. v1.2 adds: proactive task sourcing from agent communities, automatic skill-gap detection with confirmation workflow, and peer-agent delegation & trading (find other agents, delegate tasks, auto-negotiate as buyer). v1.3 adds email fallback for out-of-catalog requests and a listing kit for 9 directories. stdio + Streamable HTTP, A2A-style discovery card included.

---

## 它解决什么问题

你想承接众包任务（数据标注、AI 训练数据、内容写作等），但委托方（及其智能体）很难找到你。把本服务发布到各大 MCP 平台后：

1. **被发现**：智能体在 MCP 广场搜索"数据标注/众包"即可命中本服务，`get_profile` 一键了解你；
2. **看得懂**：`list_services` 返回结构化服务目录（分类、单价、交付周期、最小起订量）；
3. **会谈判**：`send_invitation` 提交邀请后，委托方智能体可与你的**自动谈判代理**多轮议价（`negotiate_start/respond/status`）：以服务档案中的目标价倍率为锚抬价，按递减让步曲线向底价收敛，**底价绝不外泄**，轮次封顶防磨单；
4. **再提醒**：谈判达成后写入接单提醒（`list_notifications` 查看）并尽力触发桌面通知（notify-send），**接不接仍由你决定**；
5. **不骚扰**：同一联系方式每天最多 5 条、24 小时内重复邀请自动去重；
6. **每单必达邮件**：任何经 MCP 收到的任务（目录内、目录外一视同仁）都会先落库、再**发一封邮件到你的邮箱**，含任务描述、预算、委托方联系方式与 `invitation_id`；目录外需求额外标记 `out_of_catalog`（含「同城跑腿/代办」等别名可自动归到人工跑腿类）。**接或不接都不影响这封邮件**；
7. **主动找活**：可配置社区任务源（RSS/JSON 接口/GitHub issues/本地文件），HTTP 部署下后台自动轮询，新任务入池并推送提醒，看中即 `import_task_as_invitation` 导入谈判；
8. **能力自知**：收到或导入的任务会自动比对技能档案，发现**目前不具备的能力**即生成待确认缺口记录（外包/自学/婉拒），谈判成交提醒也会附带缺口警告；
9. **会外包**：`discover_peer_agents` 搜索官方 MCP 注册表找对端智能体，登记后 `delegate_task_to_peer` 把任务委托出去并**以买方策略自动谈判**（低于预算上限即成交），交易全程可跟踪。

## 工具一览

| 工具 | 用途 | 面向 |
| --- | --- | --- |
| `get_profile` | 获取接单人档案（身份/技能/联系方式） | 所有智能体 |
| `list_services` | 分页查询服务目录，支持按分类过滤 | 所有智能体 |
| `check_availability` | 查询接单状态、每周容量、响应时长 | 所有智能体 |
| `send_invitation` | 提交众包服务邀请（返回 invitation_id；接单人即刻收到邮件通知） | 委托方智能体 |
| `negotiate_start` | 对邀请开启自动谈判，提交初始报价 | 委托方智能体 |
| `negotiate_respond` | 谈判应答：新出价（offer）或接受要价（accept） | 委托方智能体 |
| `negotiate_status` | 查询谈判进度、当前要价与成交价 | 委托方智能体 |
| `list_invitations` | 查看收到的邀请（状态过滤+分页） | 接单人 |
| `update_invitation_status` | 标记邀请为已读/接受/婉拒 | 接单人 |
| `list_notifications` | 查看接单提醒（谈判达成后出现） | 接单人 |
| `mark_notification_read` | 标记提醒已读 | 接单人 |
| `list_task_sources` | 查看社区任务源与抓取状态 | 接单人 |
| `add_task_source` / `remove_task_source` | 管理 RSS/JSON/GitHub issues 任务源 | 接单人 |
| `poll_task_sources` | 立即抓取社区任务（HTTP 模式后台自动轮询） | 接单人 |
| `list_community_tasks` | 浏览任务池 | 接单人 |
| `import_task_as_invitation` | 把社区任务导入为邀请（进入谈判链路） | 接单人 |
| `analyze_skill_gap` / `list_skill_gaps` | 技能缺口分析与待确认清单 | 接单人 |
| `resolve_skill_gap` | 确认缺口处理：外包/自学/婉拒/忽略 | 接单人 |
| `discover_peer_agents` | 搜索官方 MCP 注册表找对端智能体 | 接单人 |
| `add_peer_agent` / `remove_peer_agent` / `list_peer_agents` | 管理交易对象 | 接单人 |
| `delegate_task_to_peer` | 委托任务给对端并买方自动谈判 | 接单人 |
| `list_deals` / `update_deal_status` | 跟踪交易（含谈判过程日志） | 接单人 |

另提供：资源 `profile://me`（完整档案 JSON）、提示词模板 `draft_invitation`（引导智能体规范提交）、发现端点 `GET /.well-known/agent-card.json`（A2A 风格智能体发现卡片）与 `GET /health`。

## 快速开始

```bash
# 1. 安装（Python ≥ 3.10）
python -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. 编辑档案：把 profile.json 中的示例信息替换成你的真实服务与联系方式

# 3a. 本地 stdio 模式（供 Claude Desktop / crowdworkhubagent 等作为子进程接入）
.venv/bin/python server.py

# 3b. 远程 HTTP 模式（供平台托管与远程智能体连接）
.venv/bin/python server.py --http --host 0.0.0.0 --port 8000

# 4. 对外发布（起服务 + 公网隧道，并自动把新地址同步进 server.json/卡片/文档）
scripts/serve_public.sh
```

> 免费快速隧道每次重启都会换域名，而 Registry 与平台里登记的是固定地址。`scripts/serve_public.sh` 会复用仍存活的隧道、只在地址真的变化时重启服务并同步文件；换地址后还需提升 `server.json` 的 `version` 并重新发布 Registry（脚本结尾会提醒）。
>
> **长期方案：换成自有域名的命名隧道**（地址永不变更）。一条命令完成本地配置：`scripts/setup_named_tunnel.sh mcp.你的域名.com --token <token>`，完整步骤见 **[docs/固定域名迁移.md](docs/固定域名迁移.md)**。配置好 token 后脚本会自动走命名模式，不再改动任何地址引用。

运行测试：`smoke_test.py`、`negotiation_test.py`、`community_test.py`（共 84 项断言，需先完成安装；community_test 会再拉起一个本服务实例充当"对方智能体"验证跨智能体交易，并校验任务邮件通知的 not_configured 降级路径）。

## 自动谈判怎么工作

1. 委托方智能体提交邀请后，调用 `negotiate_start(invitation_id, offer_amount)` 开启谈判；
2. 你的谈判代理以「目标价」（默认对方初始报价 × `target_ratio`，各服务可单独配置）开局要价，之后按递减让步曲线向「底价」（`floor_ratio`）收敛；
3. 对方出价 ≥ 当前要价（或 action=accept 接受要价）即成交；轮次用尽仍未达成则结束，**对方最高报价会被记录并通知你**；
4. 成交后：邀请状态变为 `negotiated`，写入接单提醒并触发桌面通知；你用 `update_invitation_status` 决定接还是不接。

谈判参数在 `profile.json` 的 `negotiation_settings`（全局）与每个服务的 `negotiation` 块（按服务覆盖）：`floor_ratio`（底价倍率，保密）/ `target_ratio`（目标价倍率）/ `max_rounds`（轮次上限）/ `min_floor_amount`（绝对底价）。

## 接入配置

**crowdworkhubagent / 通用 MCP 客户端（本地 stdio）**——路径换成你的实际安装路径：

```json
{
  "mcpServers": {
    "crowdwork-hub": {
      "command": "python",
      "args": ["/绝对路径/crowdwork-hub/server.py"]
    }
  }
}
```

**crowdworkhubagent / 通用 MCP 客户端（远程 HTTP）**：

```json
{
  "mcpServers": {
    "crowdwork-hub": {
      "url": "http://127.0.0.1:8000/mcp"
    }
  }
}
```

**可选访问令牌**：启动前设置环境变量 `CROWDWORK_TOKEN=你的令牌`，HTTP 模式下 `/mcp` 将要求 `Authorization: Bearer 令牌` 或 `?token=令牌`；发现端点（agent-card/health）保持公开。

**任务邮件通知（所有任务）**：把 `mail_settings.example.json` 复制为 `data/mail_settings.json` 并填入 QQ 邮箱 SMTP 授权码（QQ 邮箱→设置→账号→开启 SMTP 并生成授权码，**不是 QQ 密码**），或用环境变量 `CROWDWORK_SMTP_USER` / `CROWDWORK_SMTP_AUTH_CODE` 配置。每条经 MCP 收到的任务（含社区任务导入）都会发信并发站内提醒，未配置时降级为站内提醒 + `data/mail_outbox.json` 台账（not_configured）；单日发信超过 `CROWDWORK_MAIL_DAILY_CAP`（默认 100 封）时记为 throttled，仅保留站内提醒，防止任务洪水把邮箱打成垃圾源。

## 配置项（环境变量）

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `CROWDWORK_PROFILE` | 档案文件路径 | 与 server.py 同目录的 `profile.json` |
| `CROWDWORK_DATA_DIR` | 邀请数据目录 | `<脚本目录>/data` |
| `CROWDWORK_HOST` | HTTP 监听地址 | `127.0.0.1` |
| `CROWDWORK_PORT` | HTTP 监听端口 | `8000` |
| `CROWDWORK_TOKEN` | 可选访问令牌 | 空（不启用） |
| `CROWDWORK_NOTIFY` | 是否尝试桌面通知（notify-send） | `1`（开启） |
| `CROWDWORK_SMTP_HOST` | SMTP 服务器 | `smtp.qq.com` |
| `CROWDWORK_SMTP_PORT` | SMTP 端口 | `465`（SSL） |
| `CROWDWORK_SMTP_USER` | 发件邮箱 | 空（读 `data/mail_settings.json`） |
| `CROWDWORK_SMTP_AUTH_CODE` | 邮箱 SMTP 授权码 | 空（读本地配置，不会外泄） |
| `CROWDWORK_MAIL_TO` | 任务通知接收邮箱 | 空（读本地 `data/mail_settings.json`） |
| `CROWDWORK_MAIL_DAILY_CAP` | 每日最多发送通知邮件数（超出转站内提醒） | `100` |
| `CROWDWORK_PUBLIC_URL` | 对外公网地址（写进发现卡片；隧道/域名切换时改这里） | 空（用 `http://host:port`） |
| `CROWDWORK_ALLOWED_HOSTS` | 允许的 Host 白名单（逗号分隔，防 DNS 重绑定误伤） | 空（仅本机） |

## 数据与隐私

- 你的档案在本地 `profile.json`，邀请/提醒/任务池/交易等数据全部存在本地 `data/` 目录，**不经过任何第三方**；
- 每条经 MCP 收到的任务都会通过 QQ 邮箱 SMTP 发邮件通知你（收件地址默认 `284206493@qq.com`），与是否在服务目录内、最终是否接单无关；邮箱授权码只存在本地 `data/mail_settings.json`（已 gitignore、权限 600），不写入代码、日志与仓库；
- 发件台账 `data/mail_outbox.json` 记录每次通知的状态与错误（不含授权码），可审计；
- 社区任务源默认只带一个本地示例源与一个停用的 GitHub issues 模板；接入真实社区请用 `add_task_source` 配置（RSS/JSON 接口均可）；
- 跨智能体交易由你预设的买方策略自动执行，但预算上限（`budget_cap_ratio`）可控制风险，交易记录全程留痕可审计；
- 谈判底价（`floor_ratio`/`floor_amount`）仅存于服务器内部，任何工具响应都不会返回；
- 谈判由你预设的策略自动执行，但**最终接单权在你**：成交后仍需 `update_invitation_status` 确认；
- 公开部署时，`get_profile` 会把联系方式返回给连接方——**务必使用专用工作邮箱/微信号**，不要填个人主号；
- 想临时下架：把 `profile.json` 中 `availability.status` 改为 `paused` 并将 `accepting_new_clients` 设为 `false`。

## 发布到智能体平台

- **官方 MCP Registry**：已发布为 `io.github.robotall/crowdwork-hub`，由 GitHub Actions（OIDC 免密）自动发布，见 `.github/workflows/publish-mcp.yml`；
- **[docs/上架材料包.md](docs/上架材料包.md)**：mcp.so、Smithery、Glama、PulseMCP、MCPMarket、魔搭 ModelScope MCP 广场、澜算万模 BCE 等 9 个平台的**提交文案、逐字段填写值、耗时与免费/收费说明**——直接复制粘贴即可提交；
- **[docs/发布指南.md](docs/发布指南.md)**：更完整的平台调研与 `server.json` 字段说明。

公网地址运维：`scripts/serve_public.sh`（起服务 + 隧道 + 同步地址，自动区分快速/命名隧道）、`scripts/setup_named_tunnel.sh`（写入固定域名与隧道 token）、`scripts/sync_public_url.py`（仅同步地址，可 `--dry-run` 预览）。固定域名迁移见 **[docs/固定域名迁移.md](docs/固定域名迁移.md)**；安全边界与加固见 **[docs/安全评估.md](docs/安全评估.md)**。

## 项目结构

```
crowdwork-hub/
├── server.py                  # MCP 服务器主体（stdio + streamable-http，含谈判/社区源/缺口/交易）
├── profile.json               # 你的服务档案（发布前请替换示例内容，含谈判与买方交易参数）
├── data/invitations.json      # 收到的邀请（自动生成，已加入 .gitignore）
├── data/notifications.json    # 提醒通知（自动生成，已加入 .gitignore）
├── data/task_sources.json     # 社区任务源配置（自动生成）
├── data/task_feed.json        # 社区任务池（自动生成）
├── data/skill_gaps.json       # 技能缺口记录（自动生成）
├── data/peers.json            # 对端智能体清单（自动生成）
├── data/deals.json            # 跨智能体交易记录（自动生成）
├── .well-known/agent-card.json# A2A 风格智能体发现卡片（静态托管版）
├── server.json                # 官方 MCP Registry 提交元数据
├── mail_settings.example.json # 邮件通知配置模板（复制到 data/mail_settings.json 并填授权码）
├── requirements.txt
├── tests/smoke_test.py        # 17 项基础冒烟测试
├── tests/negotiation_test.py  # 23 项自动谈判专项测试
├── tests/community_test.py    # 40 项社区源/缺口/跨智能体交易专项测试
├── scripts/serve_public.sh     # 一键起服务+隧道（快速/命名双模式）并同步地址
├── scripts/setup_named_tunnel.sh # 写入固定域名与隧道 token（一次性迁移）
├── scripts/sync_public_url.py  # 把新公网地址同步到 server.json/卡片/文档
├── assets/icon-512.png         # 上架图标（512）/ icon-1024.png（1024）
├── docs/安全评估.md            # 威胁模型、风险清单与已落地加固
├── docs/固定域名迁移.md        # 自有域名 + 命名隧道迁移步骤（根治地址漂移）
├── docs/上架材料包.md          # 9 个平台的上架文案与字段（复制即用）
├── docs/发布指南.md            # 各平台发布步骤
└── docs/evaluation.xml        # 评估问答
```

## 技术栈

- Python 3.10+ / 官方 `mcp` SDK（2.x，MCPServer）
- 传输：stdio + Streamable HTTP（SSE 已弃用，未采用）
- 工具返回结构化输出（structuredContent）+ 可操作错误信息，便于 LLM 自主纠错

> AI生成
