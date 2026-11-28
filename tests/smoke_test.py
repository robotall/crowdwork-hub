#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""crowdwork-hub 冒烟测试：stdio 方式连接服务器并验证全部工具。"""
import asyncio
import json
import sys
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


async def main() -> None:
    import tempfile

    tmp = tempfile.mkdtemp(prefix="cwh-smoke-")
    params = StdioServerParameters(
        command=PYTHON,
        args=[str(SERVER)],
        env={"CROWDWORK_DATA_DIR": tmp, "CROWDWORK_NOTIFY": "0"},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            print(f"握手成功：server={init.server_info.name} v{init.server_info.version}")
            check("initialize 握手", init.server_info.name == "crowdwork-hub")

            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            expected = {"get_profile", "list_services", "check_availability", "send_invitation", "list_invitations", "update_invitation_status"}
            check("6 个工具已注册", expected <= names, f"实际: {names}")

            prompts = await session.list_prompts()
            check("提示词模板已注册", any(p.name == "draft_invitation" for p in prompts.prompts))

            resources = await session.list_resources()
            check("资源已注册", any(str(r.uri) == "profile://me" for r in resources.resources))

            # get_profile
            res = await session.call_tool("get_profile", {})
            data = json.loads(res.content[0].text)
            check("get_profile 返回档案", bool(data.get("summary")), str(data)[:80])
            check("get_profile 结构化输出", res.structured_content is not None)

            # list_services
            res = await session.call_tool("list_services", {"category": "数据标注"})
            data = json.loads(res.content[0].text)
            check("list_services 按分类过滤", data.get("total", 0) >= 1, str(data)[:100])
            res = await session.call_tool("list_services", {"category": "不存在分类"})
            data = json.loads(res.content[0].text)
            check("list_services 未知分类给出引导", "hint" in data)

            # check_availability
            res = await session.call_tool("check_availability", {})
            data = json.loads(res.content[0].text)
            check("check_availability 状态可用", data.get("status") == "available")

            # send_invitation 正常提交
            res = await session.call_tool("send_invitation", {
                "requester_name": "测试智能体A",
                "requester_contact": "agent-a@test.example",
                "task_title": "1万条中文对话数据打标",
                "task_description": "多轮对话意图打标，验收准确率≥97%。",
                "service_category": "数据标注",
                "budget_amount": 8000,
                "budget_currency": "CNY",
                "deadline": "2026-11-30",
            })
            data = json.loads(res.content[0].text)
            inv_id = data.get("invitation_id", "")
            check("send_invitation 成功入队", data.get("queued") is True and inv_id.startswith("inv-"), str(data)[:120])
            notified = data.get("owner_notified") or {}
            check("目录内任务入队即写入邮件通知状态", notified.get("channel") == "email" and notified.get("status") == "not_configured", str(notified)[:150])

            res = await session.call_tool("list_notifications", {"unread_only": True})
            notes = json.loads(res.content[0].text).get("notifications", [])
            check("目录内任务也生成站内提醒（new_invitation）", any(n.get("type") == "new_invitation" and n.get("invitation_id") == inv_id for n in notes), str(notes)[:200])

            outbox = Path(tmp) / "mail_outbox.json"
            recs = json.loads(outbox.read_text(encoding="utf-8")) if outbox.exists() else []
            check("目录内任务已记入发件台账", any("1万条中文对话数据打标" in (r.get("subject") or "") for r in recs), str(recs)[:200])

            # 重复提交 → 返回原 ID
            res = await session.call_tool("send_invitation", {
                "requester_name": "测试智能体A",
                "requester_contact": "agent-a@test.example",
                "task_title": "1万条中文对话数据打标",
                "task_description": "重复内容",
            })
            data = json.loads(res.content[0].text)
            check("重复邀请被识别", data.get("duplicate") is True and data.get("invitation_id") == inv_id)

            # 缺必填字段 → 可操作错误
            res = await session.call_tool("send_invitation", {"requester_name": "测试", "requester_contact": "", "task_title": "", "task_description": ""})
            data = json.loads(res.content[0].text)
            check("缺字段返回可操作错误", data.get("queued") is False and len(data.get("problems", [])) >= 1)

            # list_invitations
            res = await session.call_tool("list_invitations", {"status": "new"})
            data = json.loads(res.content[0].text)
            ids = [i.get("invitation_id") for i in data.get("invitations", [])]
            check("list_invitations 可见新邀请", inv_id in ids)

            # update_invitation_status
            res = await session.call_tool("update_invitation_status", {"invitation_id": inv_id, "status": "accepted", "note": "报价通过"})
            data = json.loads(res.content[0].text)
            check("update_invitation_status 成功", data.get("updated") is True and data.get("status") == "accepted")
            res = await session.call_tool("update_invitation_status", {"invitation_id": "inv-不存在", "status": "read"})
            data = json.loads(res.content[0].text)
            check("未知ID给出引导", data.get("updated") is False and "list_invitations" in data.get("error", ""))

            # prompt
            pr = await session.get_prompt("draft_invitation", {"task_summary": "给电商评论打情感标签", "budget_hint": "5000元"})
            check("prompt 可用", "send_invitation" in pr.messages[0].content.text)

            # resource
            rc = await session.read_resource("profile://me")
            profile_text = rc.contents[0].text
            check("资源可读", "services" in profile_text)

    print(f"\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
