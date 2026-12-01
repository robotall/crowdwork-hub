# CrowdWorkHub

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


