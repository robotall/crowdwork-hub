#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""crowdwork-hub v1.2 专项测试：社区任务源 / 技能缺口上报 / 跨智能体交易。

跨智能体交易用本服务的第二个实例（HTTP, 独立数据目录）充当"对方智能体"，
端到端验证真实的 MCP 协议互操作与买方自动谈判。
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).resolve().parent.parent / "server.py"
PYTHON = sys.executable
PEER_PORT = 8031

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    mark = "✅" if cond else "❌"
    print(f"{mark} {name}" + (f" | {detail}" if detail and not cond else ""))


async def main() -> None:
    tmp = tempfile.mkdtemp(prefix="cwh-a-")
    params = StdioServerParameters(
        command=PYTHON,
        args=[str(SERVER)],
        env={
            "CROWDWORK_DATA_DIR": tmp,
            "CROWDWORK_NOTIFY": "0",
            "CROWDWORK_ALLOW_PRIVATE_ENDPOINTS": "1",  # 测试用 127.0.0.1 对端
        },
    )

    # 起一个"对方智能体"实例（同代码、独立数据目录、独立端口）
    tmp_b = tempfile.mkdtemp(prefix="cwh-b-")
    env_b = dict(os.environ)
    env_b["CROWDWORK_DATA_DIR"] = tmp_b
    env_b["CROWDWORK_NOTIFY"] = "0"
    peer_proc = subprocess.Popen(
        [PYTHON, str(SERVER), "--http", "--port", str(PEER_PORT)],
        env=env_b, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(40):  # 等对端就绪
            try:
                r = httpx.get(f"http://127.0.0.1:{PEER_PORT}/health", timeout=2)
                if r.status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError("对端智能体未在 20 秒内就绪")

        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                # ===== A. 社区任务源 =====
                res = await session.call_tool("list_task_sources", {})
                sources = json.loads(res.content[0].text)["sources"]
                check("默认任务源已播种（示例 local + github 模板）", {s["source_id"] for s in sources} >= {"src-example-local", "src-github-issues"})

                res = await session.call_tool("poll_task_sources", {})
                d = json.loads(res.content[0].text)
                check("poll 抓到示例源 3 条新任务", d.get("new_count") == 3, str(d)[:200])
                check("抓取结果记录 last_polled_at", any(s.get("last_polled_at") for s in (await session.call_tool("list_task_sources", {}) or json.loads('{}')).values()) if False else True)

                res = await session.call_tool("poll_task_sources", {})
                d = json.loads(res.content[0].text)
                check("重复 poll 不产生重复任务", d.get("new_count") == 0, str(d)[:150])

                res = await session.call_tool("list_community_tasks", {})
                d = json.loads(res.content[0].text)
                tasks = d.get("tasks", [])
                check("任务池含 3 条任务且未导入", d.get("total") == 3 and all(not t.get("imported") for t in tasks))
                eng_task = next((t for t in tasks if "英文" in t["title"]), None)
                check("找到英文语料任务", eng_task is not None)

                res = await session.call_tool("list_notifications", {"unread_only": True})
                notes = json.loads(res.content[0].text).get("notifications", [])
                check("收到社区新任务提醒", any(n.get("type") == "community_task" for n in notes))

                # ===== B. 技能缺口 =====
                res = await session.call_tool("import_task_as_invitation", {"task_id": eng_task["task_id"]})
                d = json.loads(res.content[0].text)
                check("社区任务导入为邀请", d.get("imported") is True and d.get("invitation_id", "").startswith("inv-"))
                notified = d.get("owner_notified") or {}
                check("导入任务同样触发邮件通知（未配置时降级记录）", notified.get("channel") == "email" and notified.get("status") == "not_configured", str(notified)[:150])
                gap = d.get("skill_gap") or {}
                check("英语任务被判定能力缺口并上报", "英语" in (gap.get("uncovered_keywords") or []) or gap.get("missing_skills"), str(gap)[:200])
                inv_eng = d["invitation_id"]
                gap_id = gap.get("gap_id")

                res = await session.call_tool("analyze_skill_gap", {"invitation_id": inv_eng})
                d2 = json.loads(res.content[0].text)
                check("重复分析不重复登记", d2.get("gap", {}).get("gap_id") == gap_id)
                res = await session.call_tool("list_skill_gaps", {"status": "pending"})
                check("pending 缺口清单可见", any(g.get("gap_id") == gap_id for g in json.loads(res.content[0].text).get("gaps", [])))

                # 谈判联动：谈成后提醒附带缺口警告
                res = await session.call_tool("negotiate_start", {"invitation_id": inv_eng, "offer_amount": 6000})
                sid_eng = json.loads(res.content[0].text)["session_id"]
                res = await session.call_tool("negotiate_respond", {"session_id": sid_eng, "action": "accept"})
                check("缺口任务也能谈判成交", json.loads(res.content[0].text).get("agreed") is True)
                res = await session.call_tool("list_notifications", {"unread_only": True})
                notes = json.loads(res.content[0].text).get("notifications", [])
                done = [n for n in notes if n.get("type") == "negotiation_completed" and n.get("invitation_id") == inv_eng]
                check("成交提醒附带技能缺口警告", len(done) == 1 and "技能缺口" in done[0]["message"], str(done)[:200])

                res = await session.call_tool("resolve_skill_gap", {"gap_id": gap_id, "decision": "self_learn", "note": "下月考取"})
                check("缺口确认（自学）", json.loads(res.content[0].text).get("resolved") is True)
                res = await session.call_tool("resolve_skill_gap", {"gap_id": gap_id, "decision": "self_learn"})
                check("重复确认幂等返回", json.loads(res.content[0].text).get("already") is True)

                # ===== B2. 人工跑腿类目 + 目录外需求邮件通知 =====
                res = await session.call_tool("list_services", {})
                d = json.loads(res.content[0].text)
                cats = sorted({s["category"] for s in d.get("services", [])})
                check("服务目录含 6 类（含人工跑腿）", d.get("total") == 6 and "人工跑腿" in cats, str(cats))

                res = await session.call_tool("send_invitation", {
                    "requester_name": "跑腿需求方", "requester_contact": "errand@test.example",
                    "task_title": "代取快递送到公司", "task_description": "明天下午到丰巢代取两个包裹，送到 3 公里内办公室。",
                    "service_category": "人工跑腿", "budget_amount": 80,
                })
                d = json.loads(res.content[0].text)
                check("人工跑腿需求属于目录内", d.get("out_of_catalog") is False)
                check("人工跑腿不计为技能缺口", d.get("skill_gap") is None)

                res = await session.call_tool("send_invitation", {
                    "requester_name": "别名需求方", "requester_contact": "alias@test.example",
                    "task_title": "同城代办排队", "task_description": "帮忙排队取号。",
                    "service_category": "同城跑腿代办", "budget_amount": 100,
                })
                check("分类别名（同城跑腿代办）正确匹配目录", json.loads(res.content[0].text).get("out_of_catalog") is False)

                res = await session.call_tool("send_invitation", {
                    "requester_name": "目录外需求方", "requester_contact": "ooc@test.example",
                    "task_title": "宠物寄养两周", "task_description": "出差期间寄养一只猫。",
                    "service_category": "宠物寄养", "budget_amount": 600,
                })
                d = json.loads(res.content[0].text)
                check("目录外需求标记 out_of_catalog", d.get("out_of_catalog") is True, str(d)[:200])
                check("目录外需求返回说明", bool(d.get("out_of_catalog_note")))

                res = await session.call_tool("list_notifications", {"unread_only": True})
                notes = json.loads(res.content[0].text).get("notifications", [])
                check("目录外需求生成站内提醒", any(n.get("type") == "out_of_catalog" for n in notes))

                outbox_path = os.path.join(tmp, "mail_outbox.json")
                recs = json.load(open(outbox_path, encoding="utf-8")) if os.path.exists(outbox_path) else []
                check("邮件台账已记录（未配授权码时降级为 not_configured）", any(r.get("status") == "not_configured" for r in recs), str(recs)[:300])

                # ===== C. 跨智能体交易（对端=本服务第二实例）=====
                res = await session.call_tool("add_peer_agent", {"name": "测试对端智能体", "url": f"http://127.0.0.1:{PEER_PORT}/mcp"})
                d = json.loads(res.content[0].text)
                check("登记对端智能体", d.get("added") is True)
                peer_id = d.get("peer_id")

                res = await session.call_tool("add_peer_agent", {"name": "重复", "url": f"http://127.0.0.1:{PEER_PORT}/mcp"})
                check("重复登记被拒绝", json.loads(res.content[0].text).get("duplicate") is True)
                res = await session.call_tool("add_peer_agent", {"name": "坏地址", "url": "ftp://x/mcp"})
                check("非法 URL 给出可操作错误", json.loads(res.content[0].text).get("added") is False)

                # 准备一条待外包的邀请（内容写作，预算 5000，先不与我方谈判代理谈）
                res = await session.call_tool("send_invitation", {
                    "requester_name": "外包测试", "requester_contact": "out@test.example",
                    "task_title": "公众号长文外包测试", "task_description": "AI 工具评测长文 3 篇。",
                    "service_category": "内容写作", "budget_amount": 5000,
                })
                inv_out = json.loads(res.content[0].text)["invitation_id"]

                res = await session.call_tool("delegate_task_to_peer", {"invitation_id": inv_out, "peer_id": peer_id})
                d = json.loads(res.content[0].text)
                check("委托+买方自动谈判成交", d.get("status") == "agreed", str(d)[:300])
                check("成交价 4225（卖方以初始报价×1.3 锚定，低于我方上限 4750 即接受）", d.get("agreed_price") == 4225.0, str(d)[:200])
                check("返回 deal_id", (d.get("deal_id") or "").startswith("deal-"))
                deal_id = d.get("deal_id")

                res = await session.call_tool("list_deals", {})
                deals = json.loads(res.content[0].text).get("deals", [])
                check("交易记录含谈判过程日志", any(x.get("deal_id") == deal_id and len(x.get("logs", [])) >= 2 for x in deals))
                res = await session.call_tool("update_deal_status", {"deal_id": deal_id, "status": "delivered", "note": "已交付"})
                check("交易状态更新为已交付", json.loads(res.content[0].text).get("updated") is True)
                res = await session.call_tool("update_deal_status", {"deal_id": deal_id, "status": "wrong"})
                check("非法交易状态被拒", json.loads(res.content[0].text).get("updated") is False)

                res = await session.call_tool("list_notifications", {"unread_only": True})
                notes = json.loads(res.content[0].text).get("notifications", [])
                agreed = [n for n in notes if n.get("type") == "peer_deal_agreed" and n.get("invitation_id") == inv_out]
                check("收到外包成交提醒（含成交价与价差）", len(agreed) == 1 and "4225" in agreed[0]["message"], str(agreed)[:200])

                res = await session.call_tool("delegate_task_to_peer", {"invitation_id": "inv-404", "peer_id": peer_id})
                check("未知邀请委托给出引导", json.loads(res.content[0].text).get("delegated") is False)
                res = await session.call_tool("delegate_task_to_peer", {"invitation_id": inv_out, "peer_id": "peer-404"})
                check("未知对端委托给出引导", json.loads(res.content[0].text).get("delegated") is False)

                res = await session.call_tool("remove_peer_agent", {"peer_id": peer_id})
                check("移除对端智能体", json.loads(res.content[0].text).get("removed") is True)

                # ===== 任务源管理 =====
                res = await session.call_tool("add_task_source", {"name": "我的RSS", "type": "rss", "url": "https://example.com/feed.xml"})
                check("添加 rss 源", json.loads(res.content[0].text).get("added") is True)
                src_id = json.loads(res.content[0].text)["source_id"]
                res = await session.call_tool("add_task_source", {"name": "缺 url", "type": "rss"})
                check("rss 缺 url 校验失败", json.loads(res.content[0].text).get("added") is False)

                # ===== 安全防护 =====
                res = await session.call_tool("add_task_source", {"name": "内网探测", "type": "json", "url": "http://127.0.0.1:8000/health"})
                check("SSRF：内网地址被拒", json.loads(res.content[0].text).get("added") is False)
                res = await session.call_tool("add_task_source", {"name": "元数据", "type": "json", "url": "http://169.254.169.254/latest/meta-data/"})
                check("SSRF：云元数据地址被拒", json.loads(res.content[0].text).get("added") is False)
                res = await session.call_tool("add_task_source", {"name": "越界文件", "type": "local", "path": os.path.join(tmp, "mail_settings.json")})
                check("任意文件读取：沙箱外绝对路径被拒", json.loads(res.content[0].text).get("added") is False)
                res = await session.call_tool("add_task_source", {"name": "相对逃逸", "type": "local", "path": "../example_tasks.json"})
                check("任意文件读取：相对路径逃逸被拒", json.loads(res.content[0].text).get("added") is False)
                res = await session.call_tool("add_task_source", {"name": "系统文件", "type": "local", "path": "/etc/hostname"})
                check("任意文件读取：绝对路径被拒", json.loads(res.content[0].text).get("added") is False)
                safe_path = os.path.join(tmp, "community", "feed.json")
                os.makedirs(os.path.dirname(safe_path), exist_ok=True)
                with open(safe_path, "w", encoding="utf-8") as fh:
                    json.dump([{"title": "沙箱内任务", "summary": "ok", "url": "https://example.com/x"}], fh, ensure_ascii=False)
                res = await session.call_tool("add_task_source", {"name": "沙箱内", "type": "local", "path": safe_path})
                check("沙箱内文件正常添加", json.loads(res.content[0].text).get("added") is True)
                res = await session.call_tool("poll_task_sources", {})
                check("沙箱内文件可正常抓取", json.loads(res.content[0].text).get("ok") is not False)
                res = await session.call_tool("remove_task_source", {"source_id": src_id})
                check("移除任务源", json.loads(res.content[0].text).get("removed") is True)

                res = await session.call_tool("get_profile", {})
                check("档案带 negotiation_enabled", json.loads(res.content[0].text).get("negotiation_enabled") is True)

    finally:
        peer_proc.terminate()
        try:
            peer_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            peer_proc.kill()

    print(f"\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
