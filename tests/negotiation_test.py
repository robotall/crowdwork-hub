#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""crowdwork-hub 自动谈判专项测试：多轮议价、成交提醒、未达成、防泄露、错误处理。"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).resolve().parent.parent / "server.py"
PYTHON = sys.executable

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    mark = "✅" if cond else "❌"
    print(f"{mark} {name}" + (f" | {detail}" if detail and not cond else ""))


def no_leak(payload: dict) -> bool:
    """对外响应不得包含底价/目标价/让步曲线等内部字段。"""
    text = json.dumps(payload, ensure_ascii=False)
    return not any(k in text for k in ("floor_amount", "target_amount", "counters", '"index"'))


async def run_tests() -> None:
    tmp = tempfile.mkdtemp(prefix="cwh-neg-")
    params = StdioServerParameters(
        command=PYTHON, args=[str(SERVER)], env={"CROWDWORK_DATA_DIR": tmp, "CROWDWORK_NOTIFY": "0"}
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            # ---- 场景 1：多轮议价后以更高价成交 ----
            res = await session.call_tool("send_invitation", {
                "requester_name": "谈判测试A", "requester_contact": "nego-a@test.example",
                "task_title": "对话数据打标议价测试", "task_description": "测试多轮议价。",
                "service_category": "数据标注", "budget_amount": 8000,
            })
            inv1 = json.loads(res.content[0].text)["invitation_id"]
            check("send_invitation 告知可谈判", json.loads(res.content[0].text).get("negotiation_available") is True)

            res = await session.call_tool("negotiate_start", {"invitation_id": inv1, "offer_amount": 8000})
            d = json.loads(res.content[0].text)
            sid1 = d.get("session_id")
            check("negotiate_start 返回要价=目标价(8000×1.25=10000)", d.get("counter_amount") == 10000, str(d))
            check("开局响应无内部字段泄露", no_leak(d))
            check("返回 rounds_left", d.get("rounds_left") == 6)

            res = await session.call_tool("negotiate_respond", {"session_id": sid1, "action": "offer", "offer_amount": 9000})
            d = json.loads(res.content[0].text)
            check("第二轮要价 8880（让步曲线 0.65）", d.get("counter_amount") == 8880, str(d))
            check("应答响应无内部字段泄露", no_leak(d))

            res = await session.call_tool("negotiate_respond", {"session_id": sid1, "action": "offer", "offer_amount": 8900})
            d = json.loads(res.content[0].text)
            check("出价≥要价即成交(8900)", d.get("agreed") is True and d.get("final_price", {}).get("amount") == 8900, str(d))

            res = await session.call_tool("negotiate_status", {"session_id": sid1})
            d = json.loads(res.content[0].text)
            check("状态=agreed，邀请状态=negotiated", d.get("state") == "agreed" and d.get("invitation_status") == "negotiated")

            res = await session.call_tool("list_notifications", {"unread_only": True})
            d = json.loads(res.content[0].text)
            notes = d.get("notifications", [])
            done = [n for n in notes if n.get("type") == "negotiation_completed" and n.get("invitation_id") == inv1]
            check("收到「可以接单」提醒且含最终报酬", len(done) == 1 and "8900" in done[0]["message"], str(notes)[:200])

            nid = done[0]["notification_id"] if done else ""
            res = await session.call_tool("mark_notification_read", {"notification_id": nid})
            check("标记已读成功", json.loads(res.content[0].text).get("updated") is True)
            res = await session.call_tool("list_notifications", {"unread_only": True})
            left = [n for n in json.loads(res.content[0].text).get("notifications", []) if n.get("notification_id") == nid]
            check("已读通知不再出现在未读列表", len(left) == 0)

            # ---- 场景 2：接受要价成交 ----
            res = await session.call_tool("send_invitation", {
                "requester_name": "谈判测试B", "requester_contact": "nego-b@test.example",
                "task_title": "接受要价测试", "task_description": "测试 accept。",
                "service_category": "内容写作", "budget_amount": 5000,
            })
            inv2 = json.loads(res.content[0].text)["invitation_id"]
            res = await session.call_tool("negotiate_start", {"invitation_id": inv2, "offer_amount": 5000})
            sid2 = json.loads(res.content[0].text)["session_id"]
            res = await session.call_tool("negotiate_respond", {"session_id": sid2, "action": "accept"})
            d = json.loads(res.content[0].text)
            check("接受要价成交(6500=5000×1.3)", d.get("agreed") is True and d.get("final_price", {}).get("amount") == 6500, str(d))

            res = await session.call_tool("negotiate_respond", {"session_id": sid2, "action": "offer", "offer_amount": 7000})
            d = json.loads(res.content[0].text)
            check("已成交会话再应答返回已结束", d.get("closed") is True and d.get("state") == "agreed")
            res = await session.call_tool("negotiate_start", {"invitation_id": inv2, "offer_amount": 5000})
            d = json.loads(res.content[0].text)
            check("已成交邀请不能再开谈判", d.get("started") is False)

            # ---- 场景 3：轮次用尽未达成（报价始终低于底线） ----
            res = await session.call_tool("send_invitation", {
                "requester_name": "谈判测试C", "requester_contact": "nego-c@test.example",
                "task_title": "未达成测试", "task_description": "对方一路压价。",
                "service_category": "AI训练数据", "budget_amount": 100,
            })
            inv3 = json.loads(res.content[0].text)["invitation_id"]
            res = await session.call_tool("negotiate_start", {"invitation_id": inv3, "offer_amount": 100})
            sid3 = json.loads(res.content[0].text)["session_id"]
            offers = [95, 92, 90, 88, 87, 86]
            final = None
            for i, amt in enumerate(offers):
                res = await session.call_tool("negotiate_respond", {"session_id": sid3, "action": "offer", "offer_amount": amt})
                final = json.loads(res.content[0].text)
            check("轮次用尽返回 no_deal", final.get("closed") is True and final.get("state") == "no_deal", str(final))
            check("最高报价被记录(100)", final.get("best_offer_amount") == 100, str(final))
            res = await session.call_tool("negotiate_status", {"session_id": sid3})
            d = json.loads(res.content[0].text)
            check("未达成后邀请回到 new 待人工处理", d.get("invitation_status") == "new" and d.get("state") == "no_deal")
            res = await session.call_tool("list_notifications", {"unread_only": True})
            notes = json.loads(res.content[0].text).get("notifications", [])
            failed = [n for n in notes if n.get("type") == "negotiation_no_deal" and n.get("invitation_id") == inv3]
            check("收到「谈判未达成」提示", len(failed) == 1, str(notes)[:200])

            # ---- 场景 4：错误处理 ----
            res = await session.call_tool("negotiate_start", {"invitation_id": "inv-不存在", "offer_amount": 100})
            check("未知邀请 ID 给出引导", json.loads(res.content[0].text).get("started") is False)
            res = await session.call_tool("negotiate_start", {"invitation_id": inv1, "offer_amount": 100})
            d = json.loads(res.content[0].text)
            check("已 agreed 邀请拒绝再谈判并给出引导", d.get("started") is False and "已完成谈判" in d.get("error", ""))
            res = await session.call_tool("negotiate_respond", {"session_id": "neg-404", "action": "offer", "offer_amount": 1})
            check("未知 session 给出引导", "未找到谈判" in json.loads(res.content[0].text).get("error", ""))

            # ---- 场景 5：同一邀请重复 start 返回进行中会话 ----
            res = await session.call_tool("send_invitation", {
                "requester_name": "谈判测试D", "requester_contact": "nego-d@test.example",
                "task_title": "重复开启测试", "task_description": "x", "service_category": "测试评估", "budget_amount": 2000,
            })
            inv4 = json.loads(res.content[0].text)["invitation_id"]
            res = await session.call_tool("negotiate_start", {"invitation_id": inv4, "offer_amount": 2000})
            sid4 = json.loads(res.content[0].text)["session_id"]
            res = await session.call_tool("negotiate_start", {"invitation_id": inv4, "offer_amount": 2500})
            d = json.loads(res.content[0].text)
            check("重复 start 返回进行中会话", d.get("already_open") is True and d.get("session_id") == sid4)
            res = await session.call_tool("negotiate_respond", {"session_id": sid4, "action": "haggle", "offer_amount": 1})
            check("非法 action 给出可操作错误", "action 必须是" in json.loads(res.content[0].text).get("error", ""))

    print(f"\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(run_tests())
