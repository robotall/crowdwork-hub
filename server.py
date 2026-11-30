#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
crowdwork-hub（MCP 服务器）

基于 MCP（Model Context Protocol，当前最流行的智能体交互协议）实现，
让任何智能体都能：发现接单人 → 查看服务目录与接单状态 → 提交众包服务邀请。

传输方式：
  - stdio（默认）      : python server.py            （本地子进程方式接入 Claude/crowdworkhubagent 等）
  - streamable-http    : python server.py --http     （远端部署，供平台托管与远程智能体连接）

可选环境变量：
  CROWDWORK_PROFILE     档案文件路径（默认与 server.py 同目录的 profile.json）
  CROWDWORK_DATA_DIR    邀请数据目录（默认 <脚本目录>/data）
  CROWDWORK_HOST        HTTP 监听地址（默认 127.0.0.1）
  CROWDWORK_PORT        HTTP 监听端口（默认 8000）
  CROWDWORK_TOKEN       可选访问令牌；设置后 /mcp 端点要求 Bearer Token 或 ?token=
"""
from __future__ import annotations

import argparse
import hashlib
import httpx
import ipaddress
import json
import os
import random
import re
import smtplib
import socket
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

SERVER_VERSION = "1.3.4"
BASE_DIR = Path(__file__).resolve().parent
PROFILE_PATH = Path(os.environ.get("CROWDWORK_PROFILE", BASE_DIR / "profile.json"))
DATA_DIR = Path(os.environ.get("CROWDWORK_DATA_DIR", BASE_DIR / "data"))
INVITATIONS_PATH = DATA_DIR / "invitations.json"
NOTIFICATIONS_PATH = DATA_DIR / "notifications.json"
TASK_SOURCES_PATH = DATA_DIR / "task_sources.json"
TASK_FEED_PATH = DATA_DIR / "task_feed.json"
EXAMPLE_TASKS_PATH = DATA_DIR / "example_tasks.json"
COMMUNITY_DIR = DATA_DIR / "community"  # 本地任务源唯一允许的目录（防任意文件读取）
PEERS_PATH = DATA_DIR / "peers.json"
DEALS_PATH = DATA_DIR / "deals.json"
GAPS_PATH = DATA_DIR / "skill_gaps.json"
MAIL_SETTINGS_PATH = DATA_DIR / "mail_settings.json"
MAIL_OUTBOX_PATH = DATA_DIR / "mail_outbox.json"
HOST = os.environ.get("CROWDWORK_HOST", "127.0.0.1")
PORT = int(os.environ.get("CROWDWORK_PORT", "8000"))
# 本进程新建的文件默认仅属主可读写（数据目录含委托方个人信息）
try:
    os.umask(0o077)
except OSError:
    pass

TOKEN = os.environ.get("CROWDWORK_TOKEN", "").strip()
PUBLIC_URL = os.environ.get("CROWDWORK_PUBLIC_URL", "").strip().rstrip("/")
ALLOWED_HOSTS = [
    h.strip() for h in os.environ.get("CROWDWORK_ALLOWED_HOSTS", "").split(",") if h.strip()
]

MAX_INVITATIONS_PER_CONTACT_PER_DAY = 5
# 每日发信上限：任务洪水时保护邮箱不被判为垃圾源（可用环境变量调整）
MAIL_DAILY_CAP = int(os.environ.get("CROWDWORK_MAIL_DAILY_CAP", "100") or 100)
VALID_INVITATION_STATUSES = ("new", "negotiating", "negotiated", "read", "accepted", "declined")
NEGOTIATION_STATES = ("open", "agreed", "no_deal", "cancelled")
VALID_UPDATE_STATUSES = ("read", "accepted", "declined")
VALID_SERVICE_CATEGORIES = (
    "数据标注", "AI训练数据", "内容写作", "语音采集", "测试评估", "人工跑腿", "其他"
)

_file_lock = threading.RLock()  # 可重入：允许持锁时调用会再次加锁的辅助函数（如邮件台账）

# ---------------------------------------------------------------------------
# 存储辅助
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        # 台账里有委托方联系方式等个人信息，落盘即收紧到 600（含已存在的文件）
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def load_profile() -> dict[str, Any]:
    """读取并校验接单人档案。档案缺失或损坏时给出可操作的错误信息。"""
    if not PROFILE_PATH.exists():
        raise RuntimeError(
            f"未找到档案文件：{PROFILE_PATH}。请先复制并编辑项目自带的 profile.json（填入你的服务目录与联系方式）。"
        )
    try:
        profile = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"档案文件 {PROFILE_PATH} 不是合法 JSON（第 {exc.lineno} 行附近），请修正后重试。") from exc
    if not isinstance(profile, dict):
        raise RuntimeError(f"档案文件 {PROFILE_PATH} 顶层必须是 JSON 对象。")
    for key in ("display_name", "services", "contact", "availability"):
        if key not in profile:
            raise RuntimeError(f"档案缺少必要字段「{key}」，请补齐 profile.json 后重试。")
    return profile


def load_invitations() -> list[dict[str, Any]]:
    """读取邀请列表；文件损坏时保留备份并重新开始。"""
    if not INVITATIONS_PATH.exists():
        return []
    try:
        data = json.loads(INVITATIONS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        backup = INVITATIONS_PATH.with_suffix(".json.bak")
        os.replace(INVITATIONS_PATH, backup)
        return []


def save_invitations(items: list[dict[str, Any]]) -> None:
    _atomic_write_json(INVITATIONS_PATH, items)


def _new_invitation_id() -> str:
    return f"inv-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{random.randint(1000, 9999)}"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def _paginate(items: list[Any], page: int, page_size: int) -> dict[str, Any]:
    page = max(1, int(page))
    page_size = min(50, max(1, int(page_size)))
    total = len(items)
    total_pages = max(1, (total + page_size - 1) // page_size)
    start = (page - 1) * page_size
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "items": items[start : start + page_size],
    }


# ---------------------------------------------------------------------------
# 接单提醒通知
# ---------------------------------------------------------------------------

NOTIFY_ENABLED = os.environ.get("CROWDWORK_NOTIFY", "1") == "1"


def load_notifications() -> list[dict[str, Any]]:
    if not NOTIFICATIONS_PATH.exists():
        return []
    try:
        data = json.loads(NOTIFICATIONS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def _append_notification(invitation: dict[str, Any], ntype: str, title: str, message: str) -> dict[str, Any]:
    """追加一条接单提醒通知。需在持有 _file_lock 时调用。"""
    items = load_notifications()
    record = {
        "notification_id": f"ntf-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{random.randint(1000, 9999)}",
        "type": ntype,
        "invitation_id": invitation.get("invitation_id"),
        "task_title": (invitation.get("task", {}) or {}).get("title"),
        "requester": (invitation.get("requester", {}) or {}).get("name"),
        "title": title,
        "message": message,
        "created_at": _iso(_utcnow()),
        "read": False,
    }
    items.append(record)
    _atomic_write_json(NOTIFICATIONS_PATH, items)
    _desktop_notify(title, message)
    return record


def _desktop_notify(title: str, message: str) -> None:
    """尽力发送桌面通知（notify-send），失败静默；后台线程执行避免阻塞工具调用。"""
    if not NOTIFY_ENABLED:
        return

    def _run() -> None:
        try:
            import shutil
            import subprocess

            if shutil.which("notify-send"):
                subprocess.run(
                    ["notify-send", "-a", "CrowdWorkHub", "-t", "0", title, message],
                    timeout=5,
                    check=False,
                )
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


# ---------------------------------------------------------------------------
# 任务邮件通知：每条经 MCP 收到的任务都发信（邮箱 SMTP，授权码鉴权，与是否接单无关）
# ---------------------------------------------------------------------------

SERVICE_ALIASES = {
    "跑腿": "人工跑腿", "代办": "人工跑腿", "代取": "人工跑腿", "代送": "人工跑腿",
    "代买": "人工跑腿", "代购": "人工跑腿", "排队": "人工跑腿", "同城": "人工跑腿",
    "标注": "数据标注", "打标": "数据标注",
    "训练数据": "AI训练数据",
    "写作": "内容写作", "文案": "内容写作", "公众号": "内容写作",
    "语音": "语音采集", "录音": "语音采集",
    "测试": "测试评估", "评估": "测试评估",
}
DEFAULT_MAIL_TO = ""  # 真实收件地址只放本地 data/mail_settings.json 或环境变量


def _load_mail_config() -> dict[str, Any]:
    """读取邮件配置：data/mail_settings.json + 环境变量覆盖；默认按邮箱 SMTP 配置。"""
    cfg: dict[str, Any] = {}
    if MAIL_SETTINGS_PATH.exists():
        try:
            cfg = json.loads(MAIL_SETTINGS_PATH.read_text(encoding="utf-8")) or {}
        except json.JSONDecodeError:
            cfg = {}
    env_map = {
        "smtp_host": "CROWDWORK_SMTP_HOST",
        "smtp_port": "CROWDWORK_SMTP_PORT",
        "username": "CROWDWORK_SMTP_USER",
        "auth_code": "CROWDWORK_SMTP_AUTH_CODE",
        "from_addr": "CROWDWORK_SMTP_FROM",
        "to_addr": "CROWDWORK_MAIL_TO",
    }
    for key, env in env_map.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    cfg.setdefault("smtp_host", "smtp.qq.com")
    cfg.setdefault("smtp_port", 465)
    cfg.setdefault("use_ssl", True)
    cfg.setdefault("to_addr", DEFAULT_MAIL_TO)
    if not cfg.get("from_addr"):
        cfg["from_addr"] = cfg.get("username") or ""
    cfg["enabled"] = bool(cfg.get("username") and cfg.get("auth_code") and cfg.get("to_addr"))
    return cfg


_mail_quota_lock = threading.Lock()
_mail_quota: dict[str, Any] = {"day": None, "count": 0}


def _mail_quota_available() -> bool:
    """当日发信额度（进程内计数，按 UTC 日切换）。"""
    today = _utcnow().date()
    with _mail_quota_lock:
        if _mail_quota["day"] != today:
            _mail_quota["day"] = today
            _mail_quota["count"] = 0
        if _mail_quota["count"] >= MAIL_DAILY_CAP:
            return False
        _mail_quota["count"] += 1
        return True


def _append_mail_record(record: dict[str, Any]) -> None:
    with _file_lock:
        items = _load_json_list(MAIL_OUTBOX_PATH)
        items.append(record)
        _atomic_write_json(MAIL_OUTBOX_PATH, items[-200:])


def _send_email_async(subject: str, body: str) -> dict[str, Any]:
    """异步发送邮件（后台线程）；未配置 SMTP 时仅记入发件箱台账并返回 not_configured。"""
    cfg = _load_mail_config()
    record = {
        "at": _iso(_utcnow()),
        "to": cfg.get("to_addr"),
        "subject": subject,
        "status": "pending",
        "ok": False,
        "error": None,
    }
    if not cfg["enabled"]:
        record["status"] = "not_configured"
        record["error"] = "未配置 SMTP：请在 data/mail_settings.json 或环境变量中设置用户名与授权码。"
        _append_mail_record(record)
        return {"sent": False, "status": "not_configured", "to": cfg.get("to_addr")}

    if not _mail_quota_available():
        record["status"] = "throttled"
        record["error"] = (
            f"今日发信已达上限（{MAIL_DAILY_CAP} 封），本条仅记台账；"
            f"可用环境变量 CROWDWORK_MAIL_DAILY_CAP 调整。"
        )
        _append_mail_record(record)
        return {"sent": False, "status": "throttled", "to": cfg.get("to_addr")}

    def _run() -> None:
        try:
            from email.message import EmailMessage

            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = cfg["from_addr"]
            msg["To"] = cfg["to_addr"]
            msg.set_content(body)
            if cfg.get("use_ssl", True):
                with smtplib.SMTP_SSL(cfg["smtp_host"], int(cfg["smtp_port"]), timeout=20) as smtp:
                    smtp.login(cfg["username"], cfg["auth_code"])
                    smtp.send_message(msg)
            else:
                with smtplib.SMTP(cfg["smtp_host"], int(cfg["smtp_port"]), timeout=20) as smtp:
                    smtp.starttls()
                    smtp.login(cfg["username"], cfg["auth_code"])
                    smtp.send_message(msg)
            record.update(ok=True, status="sent")
        except Exception as exc:
            record.update(ok=False, status="failed", error=_format_exc(exc)[:300])
        _append_mail_record(record)

    threading.Thread(target=_run, daemon=True).start()
    return {"sent": True, "status": "queued", "to": cfg.get("to_addr")}


SERVICE_PRIVATE_KEYS = ("negotiation", "internal_notes", "_说明")


def _mask_contact(contact: Any) -> str:
    """联系方式脱敏（列表视图用；完整联系方式仅保留在任务通知邮件与本地数据）。"""
    text = str(contact or "").strip()
    if not text:
        return ""
    if "@" in text:
        name, _, domain = text.partition("@")
        head = name[:2] if len(name) > 2 else (name[0] if name else "")
        return f"{head}***@{domain}"
    if len(text) <= 4:
        return "***"
    return f"{text[:2]}***{text[-2:]}"


def _mask_invitation_view(inv: dict[str, Any]) -> dict[str, Any]:
    """list_invitations 对外视图：屏蔽委托方联系方式，防止调用方互窥客户 PII。"""
    requester = dict(inv.get("requester") or {})
    requester["contact"] = _mask_contact(requester.get("contact"))
    return {**inv, "requester": requester}


def _public_service(svc: dict[str, Any]) -> dict[str, Any]:
    """对外展示前剥离内部字段：议价底线（floor_ratio/target_ratio）绝不能返回给调用方。"""
    out = {k: v for k, v in svc.items() if k not in SERVICE_PRIVATE_KEYS}
    pricing = out.get("pricing")
    if isinstance(pricing, dict):
        out["pricing"] = {k: v for k, v in pricing.items() if k != "_说明"}
    return out


def _match_service_for_category(profile: dict[str, Any], category: str) -> dict[str, Any] | None:
    """按分类（含别名）匹配服务目录；匹配不到返回 None。"""
    cat = _norm(category)
    if not cat or cat in ("其他", "other", "未知", ""):
        return None
    for svc in profile.get("services", []) or []:
        scat = _norm(svc.get("category", ""))
        if scat and (scat in cat or cat in scat):
            return svc
    for alias, target in SERVICE_ALIASES.items():
        if _norm(alias) in cat:
            for svc in profile.get("services", []) or []:
                if _norm(svc.get("category", "")) == _norm(target):
                    return svc
    return None


def _is_out_of_catalog(invitation: dict[str, Any], profile: dict[str, Any]) -> bool:
    """任务是否超出服务目录（按 service_id 与分类别名判断）。纯判断，无副作用。"""
    task = invitation.get("task", {}) or {}
    sid = task.get("service_id")
    if sid and any(s.get("id") == sid for s in profile.get("services", []) or []):
        return False
    return _match_service_for_category(profile, task.get("category", "")) is None


def _one_line(text: Any, limit: int = 120) -> str:
    """把任意文本压成单行并截断——防止换行注入邮件头（Subject）导致发信异常。"""
    return " ".join(str(text or "").split())[:limit]


def _notify_task_received(
    invitation: dict[str, Any],
    profile: dict[str, Any],
    out_of_catalog: bool,
    gap: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """每一条通过 MCP 收到的任务都发邮件并写站内提醒——与「接不接」无关。

    覆盖目录内任务、目录外任务、带能力缺口的任务三种情形。
    调用方需持有 _file_lock。
    """
    task = invitation.get("task", {}) or {}
    requester = invitation.get("requester", {}) or {}
    budget = invitation.get("budget", {}) or {}
    availability = profile.get("availability", {}) or {}
    title = task.get("title") or "未命名任务"
    invitation_id = invitation.get("invitation_id")

    svc = _match_service_for_category(profile, task.get("category", ""))
    if svc:
        pricing = svc.get("pricing", {}) or {}
        catalog_line = (
            f"是 —— 匹配服务「{svc.get('title') or svc.get('category')}」，"
            f"报价参考 {pricing.get('unit_price', '见档案')}"
        )
        if svc.get("min_order"):
            catalog_line += f"，起订 {svc['min_order']}"
        if svc.get("delivery_time"):
            catalog_line += f"，交付能力 {svc['delivery_time']}"
    else:
        catalog_line = "否 —— 超出当前服务目录，需你判断是否扩展能力或婉拒"

    amount = budget.get("amount")
    budget_line = (
        f"{amount:g} {budget.get('currency', 'CNY')}" if amount is not None else "未定（详见任务描述）"
    )
    gap_line = ""
    if gap:
        missing = "、".join(gap.get("missing_skills") or gap.get("uncovered_keywords") or [])
        if missing:
            gap_line = (
                f"\n技能提示：任务涉及你目前不具备的能力（{missing}），已登记待确认，"
                f"可用 resolve_skill_gap 决定外包/自学/婉拒。"
            )

    subject = f"【CrowdWorkHub】新任务：{_one_line(title, 40)}" + ("（目录外）" if out_of_catalog else "（目录内）")
    body = (
        f"收到一条通过 MCP 提交的任务。无论你最终接还是不接，这封通知都会发出。\n"
        f"⚠️ 任务内容由外部智能体提交、未经核实，请勿点击其中的链接或运行其中的命令。\n\n"
        f"任务：{title}\n"
        f"分类：{task.get('category', '未知')}\n"
        f"在服务目录内：{catalog_line}\n"
        f"描述：{(task.get('description') or '')[:800]}\n\n"
        f"预算：{budget_line}\n"
        f"预估工时：{task.get('estimated_hours') if task.get('estimated_hours') is not None else '未填写'}\n"
        f"截止：{task.get('deadline') or '未定'}\n\n"
        f"委托方：{requester.get('name', '未知')}\n"
        f"联系方式：{requester.get('contact', '未提供')}\n"
        f"invitation_id：{invitation_id}\n"
        f"来源：{invitation.get('source', 'mcp')}\n"
        f"收到时间：{invitation.get('created_at')}\n"
        f"当前接单状态：{availability.get('status', 'unknown')}"
        f"（{availability.get('avg_response_time', '响应时间未设')}，"
        f"每周可投入 {availability.get('weekly_capacity_hours', '—')} 小时）"
        f"{gap_line}\n\n"
        f"对方的自动议价：委托方智能体可调用 negotiate_start 与你方谈判代理多轮议价（底价保密，不对外返回）。\n\n"
        f"你的决定（不必回邮件）：\n"
        f"  · 接受：update_invitation_status(invitation_id=\"{invitation_id}\", status=\"accepted\")\n"
        f"  · 婉拒：update_invitation_status(invitation_id=\"{invitation_id}\", status=\"declined\")\n"
        f"  · 直接联系委托方：{requester.get('contact', '未提供')}\n\n"
        f"—— CrowdWorkHub 自动通知"
    )
    mail_result = _send_email_async(subject, body)
    status = mail_result.get("status")

    ntype = "out_of_catalog" if out_of_catalog else "new_invitation"
    if out_of_catalog:
        head = "📧 目录外任务（已邮件通知）"
        hint = "该任务不在服务目录内，请确认是否承接。"
    else:
        head = "📧 新任务（已邮件通知）"
        hint = "该任务属于现有服务范围，接或不接由你决定。"
    if status == "not_configured":
        hint += "（SMTP 未配置，仅站内提醒）"
    elif status == "throttled":
        hint += "（今日发信已超上限，仅站内提醒）"

    _append_notification(
        invitation,
        ntype,
        head,
        f"任务「{title}」（分类：{task.get('category', '未知')}，预算：{budget_line}），"
        f"委托方 {requester.get('name', '未知')}。{hint}"
        f"邮件状态：{status}；invitation_id={invitation_id}。",
    )
    return {"mail_status": status, "mail_to": mail_result.get("to")}


# ---------------------------------------------------------------------------
# 自动谈判策略引擎（代表接单人议价；底价仅存内部，绝不外泄）
# ---------------------------------------------------------------------------


def _negotiation_config(profile: dict[str, Any]) -> dict[str, Any]:
    cfg = profile.get("negotiation_settings", {}) or {}
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "max_rounds": max(2, min(10, int(cfg.get("max_rounds", 6)))),
        "default_floor_ratio": float(cfg.get("default_floor_ratio", 0.75)),
        "default_target_ratio": float(cfg.get("default_target_ratio", 1.3)),
        "min_floor_amount": float(cfg.get("min_floor_amount", 50)),
    }


def _service_for_invitation(profile: dict[str, Any], invitation: dict[str, Any]) -> dict[str, Any] | None:
    services = profile.get("services", [])
    task = invitation.get("task", {}) or {}
    sid = task.get("service_id")
    if sid:
        for svc in services:
            if svc.get("id") == sid:
                return svc
    cat = _norm(task.get("category", ""))
    if cat:
        for svc in services:
            if cat in _norm(svc.get("category", "")):
                return svc
    return None


def _negotiation_bounds(
    profile: dict[str, Any], service: dict[str, Any] | None, initial_offer: float, currency: str
) -> tuple[float, float]:
    """根据服务档案计算本次谈判的底价与目标价。"""
    cfg = _negotiation_config(profile)
    svc_neg = (service or {}).get("negotiation", {}) or {}
    floor = svc_neg.get("floor_amount")
    target = svc_neg.get("target_amount")
    if floor is None:
        floor = initial_offer * float(svc_neg.get("floor_ratio", cfg["default_floor_ratio"]))
    if target is None:
        target = initial_offer * float(svc_neg.get("target_ratio", cfg["default_target_ratio"]))
    if currency == "CNY":
        floor = max(float(floor), cfg["min_floor_amount"])
    floor = round(float(floor), 2)
    target = round(float(target), 2)
    if target < floor * 1.2:
        target = round(floor * 1.2, 2)
    return floor, target


def _counter_schedule(floor: float, target: float, max_rounds: int) -> list[float]:
    """递减让步曲线：从目标价开始，让步幅度逐轮缩小，最终停在底价。"""
    span = target - floor
    if span <= 0:
        return [round(target, 2)]
    ratios = (1.0, 0.65, 0.35, 0.15, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    schedule = [round(floor + r * span, 2) for r in ratios]
    return schedule[: max(2, max_rounds)]


def _amount_text(amount: float, currency: str) -> str:
    return f"{amount:g} {currency}"


def _agree_negotiation(invitation: dict[str, Any], amount: float, currency: str, note: str) -> dict[str, Any]:
    """谈判达成：写入成交价、更新邀请状态并发送接单提醒。需在持有 _file_lock 时调用。"""
    neg = invitation["negotiation"]
    neg["state"] = "agreed"
    neg["updated_at"] = _iso(_utcnow())
    neg["final_price"] = {"amount": round(float(amount), 2), "currency": currency, "note": note}
    neg["best_offer_amount"] = round(max(neg.get("best_offer_amount") or 0, float(amount)), 2)
    invitation["status"] = "negotiated"
    task = invitation.get("task", {}) or {}
    requester = invitation.get("requester", {}) or {}
    pending = _pending_gaps_for(invitation.get("invitation_id"))
    title = f"💰 有邀请谈到 {_amount_text(float(amount), currency)}，可以接单了"
    message = (
        f"任务「{task.get('title', '')}」（委托方：{requester.get('name', '')}）自动谈判达成："
        f"最终报酬 {_amount_text(float(amount), currency)}，谈判轮次 {len(neg.get('rounds', []))}。"
        f"invitation_id={invitation.get('invitation_id')}。请查看后决定是否接单。"
    )
    if pending:
        g = pending[0]
        message += (
            f"⚠️ 技能缺口提醒：该任务存在未确认的能力缺口（缺失：{'、'.join(g.get('missing_skills') or []) or '无'}；"
            f"未覆盖：{'、'.join(g.get('uncovered_keywords') or []) or '无'}）。"
            f"建议先 resolve_skill_gap 确认（外包可转给对端智能体），再决定是否接单。"
        )
    _append_notification(invitation, "negotiation_completed", title, message)
    return neg["final_price"]


def _close_no_deal(invitation: dict[str, Any], currency: str, reason: str) -> None:
    """谈判未达成：记录最高报价，回到待处理并发送信息提示。需在持有 _file_lock 时调用。"""
    neg = invitation["negotiation"]
    neg["state"] = "no_deal"
    neg["updated_at"] = _iso(_utcnow())
    invitation["status"] = "new"  # 回到待处理，由接单人人工决定
    best = float(neg.get("best_offer_amount") or 0)
    task = invitation.get("task", {}) or {}
    title = f"⚠️ 谈判未达成：最高报价 {_amount_text(best, currency)} 未达底价"
    message = (
        f"任务「{task.get('title', '')}」自动谈判结束（{reason}），对方最高报价 "
        f"{_amount_text(best, currency)}。invitation_id={invitation.get('invitation_id')}。"
        f"你可人工联系对方或直接婉拒。"
    )
    _append_notification(invitation, "negotiation_no_deal", title, message)


# ---------------------------------------------------------------------------
# 社区任务源：主动从国内外智能体社区抓取任务信息
# ---------------------------------------------------------------------------

VALID_SOURCE_TYPES = ("local", "json", "rss", "github-issues")


# ---------------------------------------------------------------------------
# 出网/读盘防护：任务源抓取与对端登记均可能被公网任意调用方触发，必须按不可信输入处理
# ---------------------------------------------------------------------------

def _is_global_ip(ip_text: str) -> bool:
    """是否为公网地址（排除环回/内网/链路本地/保留/组播，含 v4 映射的 IPv6）。"""
    try:
        addr = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


def _assert_public_http_url(url: str, what: str = "任务源地址") -> None:
    """校验 URL 为 http(s) 且解析结果全部为公网地址（防 SSRF 探测内网/元数据端点）。"""
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RuntimeError(f"{what}必须是 http(s) 地址：{(url or '')[:120]}")
    host = parsed.hostname
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        raise RuntimeError(f"{what}域名无法解析：{host}")
    bad = {info[4][0] for info in infos if not _is_global_ip(info[4][0])}
    if bad:
        raise RuntimeError(f"{what}不允许指向内网/保留地址（{host} → {'/'.join(sorted(bad))}）")


def _allow_private_endpoints() -> bool:
    """本机联调放行开关（如用第二实例当对端做测试时设置 1）。"""
    return os.environ.get("CROWDWORK_ALLOW_PRIVATE_ENDPOINTS", "").strip().lower() in ("1", "true", "yes")


def _http_fetch(url: str, headers: dict[str, str] | None = None) -> httpx.Response:
    """出网 GET：先校验地址为公网，重定向逐跳再校验（≤5 跳），杜绝转向内网。"""
    _assert_public_http_url(url)
    current = (url or "").strip()
    for _ in range(5):
        with httpx.Client(timeout=20, follow_redirects=False) as client:
            resp = client.get(current, headers=headers)
        if resp.is_redirect:
            location = resp.headers.get("location")
            if not location:
                resp.raise_for_status()
                return resp
            current = urllib.parse.urljoin(str(resp.url), location)
            _assert_public_http_url(current)
            continue
        resp.raise_for_status()
        return resp
    raise RuntimeError("任务源重定向次数过多（>5），已中止。")


def _safe_local_feed_path(raw: Any) -> Path:
    """本地源路径必须位于 data/community/ 内（含软链接解析后），防任意文件读取。"""
    text = str(raw or "").strip()
    if not text:
        raise RuntimeError("local 源需要 path（data/community/ 目录下的 JSON 文件）。")
    path = Path(text)
    if not path.is_absolute():
        path = COMMUNITY_DIR / path
    path = path.resolve()
    root = COMMUNITY_DIR.resolve()
    if root != path and root not in path.parents:
        raise RuntimeError("local 源仅允许使用 data/community/ 目录下的文件。")
    return path


def _migrate_local_sources() -> None:
    """历史配置迁移：本地源路径收紧到 data/community/（原有示例源自动搬移）。"""
    try:
        if not TASK_SOURCES_PATH.exists():
            return
        sources = json.loads(TASK_SOURCES_PATH.read_text(encoding="utf-8"))
        if not isinstance(sources, list):
            return
    except Exception:
        return
    changed = False
    for src in sources:
        if (src.get("type") or "").lower() != "local":
            continue
        try:
            _safe_local_feed_path(src.get("path"))
            continue
        except RuntimeError:
            pass
        old = Path(str(src.get("path") or ""))
        if old.exists() and old.resolve() == EXAMPLE_TASKS_PATH.resolve():
            COMMUNITY_DIR.mkdir(parents=True, exist_ok=True)
            new_path = COMMUNITY_DIR / "example_tasks.json"
            if not new_path.exists():
                new_path.write_text(old.read_text(encoding="utf-8"), encoding="utf-8")
            src["path"] = str(new_path)
        else:
            src["enabled"] = False
            src["note"] = (src.get("note") or "") + "（本地源已收紧为仅允许 data/community/ 目录，请迁移文件后重新启用）"
        changed = True
    if changed:
        _atomic_write_json(TASK_SOURCES_PATH, sources)


def _seed_defaults() -> None:
    """首次运行时初始化数据文件（社区源示例、任务池、对等智能体、交易、技能缺口）。"""
    if not TASK_SOURCES_PATH.exists():
        _atomic_write_json(
            TASK_SOURCES_PATH,
            [
                {
                    "source_id": "src-example-local",
                    "name": "示例任务源（本地文件）",
                    "type": "local",
                    "path": str(COMMUNITY_DIR / "example_tasks.json"),
                    "interval_minutes": 60,
                    "enabled": True,
                    "note": "本地示例任务，用于演示轮询流程；请编辑为真实社区源。",
                },
                {
                    "source_id": "src-github-issues",
                    "name": "GitHub Issues 搜索（模板，默认停用）",
                    "type": "github-issues",
                    "query": "众包 标注",
                    "interval_minutes": 120,
                    "enabled": False,
                    "note": "启用后按 query 搜索公开仓库 issue；可改为 gig/data annotation 等关键词。",
                },
            ],
        )
    COMMUNITY_DIR.mkdir(parents=True, exist_ok=True)
    if not (COMMUNITY_DIR / "example_tasks.json").exists():
        _atomic_write_json(
            COMMUNITY_DIR / "example_tasks.json",
            [
                {
                    "title": "5000 条英文客服对话语料标注（示例任务）",
                    "summary": "需英语六级以上，对客服语音转写文本做意图与情绪双标；交付 CSV。",
                    "url": "https://example.com/task/english-dialogue",
                    "budget_hint": "约 0.8 元/条",
                    "category": "数据标注",
                },
                {
                    "title": "大模型 SFT 中文指令数据扩写（示例任务）",
                    "summary": "将 2000 条种子指令扩写为多样化 SFT 训练对，含质检报告。",
                    "url": "https://example.com/task/sft-expand",
                    "budget_hint": "面议",
                    "category": "AI训练数据",
                },
                {
                    "title": "科技自媒体公众号长文约稿（示例任务）",
                    "summary": "AI 工具评测向长文 3 篇，每篇 2500 字，含排版。",
                    "url": "https://example.com/task/tech-article",
                    "budget_hint": "200-300 元/篇",
                    "category": "内容写作",
                },
            ],
        )
    if not TASK_FEED_PATH.exists():
        _atomic_write_json(TASK_FEED_PATH, [])
    if not PEERS_PATH.exists():
        _atomic_write_json(PEERS_PATH, [])
    if not DEALS_PATH.exists():
        _atomic_write_json(DEALS_PATH, [])
    if not GAPS_PATH.exists():
        _atomic_write_json(GAPS_PATH, [])
    _migrate_local_sources()


_seed_defaults()


def load_task_sources() -> list[dict[str, Any]]:
    if not TASK_SOURCES_PATH.exists():
        return []
    try:
        data = json.loads(TASK_SOURCES_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def _feed_item(source: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    title = (raw.get("title") or "").strip() or "(未命名任务)"
    digest_src = f"{source.get('source_id')}|{title}|{raw.get('url') or ''}"
    return {
        "task_id": "tsk-" + hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:12],
        "title": title,
        "summary": (raw.get("summary") or raw.get("description") or "")[:500],
        "url": raw.get("url") or raw.get("link") or "",
        "category": raw.get("category") or "",
        "budget_hint": raw.get("budget_hint") or "",
        "source_id": source.get("source_id"),
        "source_name": source.get("name"),
        "first_seen": _iso(_utcnow()),
        "imported": False,
    }


def _parse_json_feed(data: Any) -> list[dict[str, Any]]:
    items = data
    if isinstance(data, dict):
        for key in ("items", "tasks", "data", "results"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
    if not isinstance(items, list):
        return []
    return [it for it in items if isinstance(it, dict)]


def _parse_rss(text: str) -> list[dict[str, Any]]:
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError:
        return []
    out: list[dict[str, Any]] = []
    for node in root.iter():
        if node.tag.endswith("item"):
            out.append(
                {
                    "title": (node.findtext("title") or "").strip(),
                    "url": (node.findtext("link") or "").strip(),
                    "summary": (node.findtext("description") or "")[:400],
                    "category": "",
                }
            )
        elif node.tag.endswith("entry"):
            link = ""
            for child in node:
                if child.tag.endswith("link") and child.get("href"):
                    link = child.get("href") or ""
            out.append(
                {
                    "title": (node.findtext("title") or "").strip(),
                    "url": link,
                    "summary": (node.findtext("summary") or node.findtext("content") or "")[:400],
                    "category": "",
                }
            )
    return [it for it in out if it.get("title")]


def _fetch_raw_tasks(source: dict[str, Any]) -> list[dict[str, Any]]:
    stype = (source.get("type") or "").lower()
    if stype == "local":
        path = _safe_local_feed_path(source.get("path"))
        if not path.exists():
            raise RuntimeError(f"本地源文件不存在：{path}")
        return _parse_json_feed(json.loads(path.read_text(encoding="utf-8")))
    if stype in ("json", "api"):
        url = source.get("url") or ""
        if not url:
            raise RuntimeError("json 源缺少 url，请在任务源配置中补齐。")
        resp = _http_fetch(url)
        return _parse_json_feed(resp.json())
    if stype == "rss":
        url = source.get("url") or ""
        if not url:
            raise RuntimeError("rss 源缺少 url，请在任务源配置中补齐。")
        resp = _http_fetch(url)
        return _parse_rss(resp.text)
    if stype == "github-issues":
        query = source.get("query") or "众包"
        url = f"https://api.github.com/search/issues?q={urllib.parse.quote(query)}&per_page=20"
        resp = _http_fetch(url, headers={"Accept": "application/vnd.github+json"})
        items = (resp.json() or {}).get("items", [])
        return [
            {
                "title": (it.get("title") or "").strip(),
                "url": it.get("html_url") or "",
                "summary": (it.get("body") or "")[:400],
                "category": "",
            }
            for it in items
            if isinstance(it, dict) and it.get("title")
        ]
    raise RuntimeError(f"未知源类型 {stype}，支持 {'/'.join(VALID_SOURCE_TYPES)}。")


def _poll_source(source: dict[str, Any]) -> list[dict[str, Any]]:
    """抓取一个源并去重入池，返回本次新增任务。"""
    raws = _fetch_raw_tasks(source)
    items = [_feed_item(source, r) for r in raws if isinstance(r, dict)]
    with _file_lock:
        feed = _load_json_list(TASK_FEED_PATH)
        known = {t.get("task_id") for t in feed}
        new_items = [it for it in items if it["task_id"] not in known]
        if new_items:
            feed.extend(new_items)
            _atomic_write_json(TASK_FEED_PATH, feed)
    return new_items


def _load_json_list(path: Path) -> list[Any]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def _update_source_stats(source_id: str, ok: bool, new_count: int = 0, error: str = "") -> None:
    with _file_lock:
        sources = load_task_sources()
        for src in sources:
            if src.get("source_id") == source_id:
                src["last_polled_at"] = _iso(_utcnow())
                src["last_ok"] = ok
                src["last_new_count"] = new_count
                src["last_error"] = error or None
        _atomic_write_json(TASK_SOURCES_PATH, sources)


def _poll_and_record(source: dict[str, Any]) -> dict[str, Any]:
    try:
        new_items = _poll_source(source)
        _update_source_stats(source.get("source_id", ""), ok=True, new_count=len(new_items))
        return {"source_id": source.get("source_id"), "ok": True, "new_count": len(new_items), "new_items": new_items}
    except Exception as exc:  # 网络等异常：记录并继续
        _update_source_stats(source.get("source_id", ""), ok=False, error=str(exc)[:200])
        return {"source_id": source.get("source_id"), "ok": False, "error": str(exc)[:200], "new_items": []}


def _notify_new_tasks(new_items: list[dict[str, Any]]) -> None:
    if not new_items:
        return
    preview = "；".join(f"「{t['title']}」" for t in new_items[:5]) + ("…" if len(new_items) > 5 else "")
    first = new_items[0]
    pseudo_inv = {"invitation_id": None, "task": {"title": preview}, "requester": {"name": first.get("source_name")}}
    _append_notification(
        pseudo_inv,
        "community_task",
        f"📡 社区新任务 {len(new_items)} 条",
        f"从「{first.get('source_name')}」发现 {len(new_items)} 条新任务：{preview}。"
        f"可用 list_community_tasks 查看全部，用 import_task_as_invitation 导入后谈判。",
    )


def _poller_loop() -> None:
    """HTTP 模式下的后台轮询线程：按 interval 主动抓取启用的社区任务源。"""
    while True:
        try:
            for source in load_task_sources():
                if not source.get("enabled"):
                    continue
                interval = int(source.get("interval_minutes") or 60)
                last = source.get("last_polled_at")
                due = True
                if last:
                    try:
                        due = (_utcnow() - datetime.fromisoformat(last)).total_seconds() >= interval * 60
                    except ValueError:
                        due = True
                if due:
                    result = _poll_and_record(source)
                    if result.get("new_count"):
                        _notify_new_tasks(result.get("new_items") or [])
        except Exception:
            pass
        time.sleep(60)


# ---------------------------------------------------------------------------
# 技能缺口：对不具备的业务技能主动判断并上报确认
# ---------------------------------------------------------------------------

CATEGORY_REQUIRED_SKILLS = {
    "数据标注": ["数据标注"],
    "AI训练数据": ["AI训练数据"],
    "内容写作": ["写作"],
    "语音采集": ["语音"],
    "测试评估": ["测试"],
    "人工跑腿": ["跑腿"],
}
CAPABILITY_KEYWORDS = (
    "英语", "日语", "粤语", "翻译", "Python", "SQL", "爬虫", "视频剪辑",
    "图像处理", "OCR", "转写", "微调", "强化学习", "NLP", "大模型", "Excel", "编程",
)
VALID_GAP_DECISIONS = ("outsource", "self_learn", "decline", "ignore")


def _skill_gap_info(invitation: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any] | None:
    """比对任务要求与档案技能/服务能力，返回缺口信息（无缺口返回 None）。"""
    task = invitation.get("task", {}) or {}
    skills_text = " ".join(profile.get("skills", []) or [])
    services_text = " ".join(
        f"{s.get('title', '')} {s.get('description', '')}" for s in profile.get("services", []) or []
    )
    haystack = _norm(skills_text + " " + services_text)
    category = task.get("category") or "其他"
    required = CATEGORY_REQUIRED_SKILLS.get(category, [])
    missing = [r for r in required if r and _norm(r) not in haystack]
    desc = _norm(f"{task.get('title', '')} {task.get('description', '')}")
    uncovered = [kw for kw in CAPABILITY_KEYWORDS if _norm(kw) in desc and _norm(kw) not in haystack]
    if not missing and not uncovered:
        return None
    return {"missing_skills": missing, "uncovered_keywords": uncovered, "category": category}


def load_skill_gaps() -> list[dict[str, Any]]:
    return _load_json_list(GAPS_PATH)


def _analyze_skill_gap(invitation: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any] | None:
    """分析并登记待确认的技能缺口（含提醒）。调用方需持有 _file_lock。"""
    inv_id = invitation.get("invitation_id")
    gaps = load_skill_gaps()
    for g in gaps:
        if g.get("invitation_id") == inv_id and g.get("status") == "pending":
            return g  # 已有待确认记录，不重复登记
    info = _skill_gap_info(invitation, profile)
    if not info:
        return None
    gap = {
        "gap_id": f"gap-{random.randint(10**7, 10**8 - 1)}",
        "invitation_id": inv_id,
        "task_title": (invitation.get("task", {}) or {}).get("title"),
        "category": info["category"],
        "missing_skills": info["missing_skills"],
        "uncovered_keywords": info["uncovered_keywords"],
        "status": "pending",
        "created_at": _iso(_utcnow()),
        "decision": None,
        "note": None,
    }
    gaps.append(gap)
    _atomic_write_json(GAPS_PATH, gaps)
    task_title = gap["task_title"] or ""
    _append_notification(
        invitation,
        "skill_gap",
        "🧩 技能缺口待确认",
        f"任务「{task_title}」检测到目前不具备的业务能力：缺失技能 "
        f"{'、'.join(info['missing_skills']) or '无'}；描述中未覆盖 "
        f"{'、'.join(info['uncovered_keywords']) or '无'}。"
        f"invitation_id={inv_id}。请调用 resolve_skill_gap 确认处理方式（外包/自学/婉拒/忽略）。",
    )
    return gap


def _pending_gaps_for(invitation_id: str | None) -> list[dict[str, Any]]:
    return [
        g
        for g in load_skill_gaps()
        if g.get("invitation_id") == invitation_id and g.get("status") == "pending"
    ]


# ---------------------------------------------------------------------------
# 对等智能体：发现、沟通、谈判与交易（我方作为买方/委托方）
# ---------------------------------------------------------------------------

VALID_DEAL_STATUSES = ("proposed", "negotiating", "agreed", "failed", "cancelled", "delivered", "paid")


def load_peers() -> list[dict[str, Any]]:
    return _load_json_list(PEERS_PATH)


def load_deals() -> list[dict[str, Any]]:
    return _load_json_list(DEALS_PATH)


def _new_deal(invitation: dict[str, Any], peer: dict[str, Any], budget: float, currency: str) -> dict[str, Any]:
    return {
        "deal_id": f"deal-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{random.randint(1000, 9999)}",
        "invitation_id": invitation.get("invitation_id"),
        "peer_id": peer.get("peer_id"),
        "peer_name": peer.get("name"),
        "peer_endpoint": peer.get("url"),
        "status": "proposed",
        "our_budget": round(float(budget), 2),
        "currency": currency,
        "peer_invitation_id": None,
        "agreed_price": None,
        "logs": [],
        "created_at": _iso(_utcnow()),
        "updated_at": _iso(_utcnow()),
        "note": None,
    }


def _save_deal(deal: dict[str, Any]) -> None:
    with _file_lock:
        deals = load_deals()
        deals = [d for d in deals if d.get("deal_id") != deal["deal_id"]]
        deals.append(deal)
        _atomic_write_json(DEALS_PATH, deals)


def _format_exc(exc: BaseException, depth: int = 0) -> str:
    """格式化异常（展开 ExceptionGroup 的子异常），用于可诊断的错误信息。"""
    text = f"{type(exc).__name__}: {exc}"
    if hasattr(exc, "exceptions"):
        for sub in list(exc.exceptions)[:2]:
            if depth < 2:
                text += " <- " + _format_exc(sub, depth + 1)
    return text[:400]


async def _peer_call_json(session, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    res = await session.call_tool(tool, args)
    is_error = getattr(res, "is_error", getattr(res, "isError", False))
    if is_error or not res.content:
        raise RuntimeError(f"对端工具 {tool} 返回错误：{(res.content[0].text if res.content else '')[:200]}")
    return json.loads(res.content[0].text)


async def _delegate_and_negotiate(
    invitation: dict[str, Any], peer: dict[str, Any], profile: dict[str, Any], budget: float
) -> dict[str, Any]:
    """把任务委托给对端智能体，并（若对端支持谈判）以买方策略自动议价。"""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    task = invitation.get("task", {}) or {}
    contact = profile.get("contact", {})
    currency = (invitation.get("budget", {}) or {}).get("currency") or "CNY"
    deal = _new_deal(invitation, peer, budget, currency)
    settings = profile.get("peer_trading_settings", {}) or {}
    floor_ratio = float(settings.get("budget_floor_ratio", 0.65))
    cap_ratio = float(settings.get("budget_cap_ratio", 0.95))
    max_rounds = max(2, min(10, int(settings.get("max_rounds", 6))))
    floor = round(budget * floor_ratio, 2)
    cap = round(max(budget * cap_ratio, floor), 2)
    deal["negotiation_policy"] = {"floor": floor, "cap": cap, "max_rounds": max_rounds}

    async with streamable_http_client(peer["url"]) as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = [t.name for t in tools.tools]
            if "send_invitation" not in names:
                deal["status"] = "failed"
                deal["note"] = f"对端未提供 send_invitation 工具（现有：{', '.join(names[:10])}），无法接收任务委托。"
                return deal
            send_args = {
                "requester_name": profile.get("display_name", "CrowdWorkHub"),
                "requester_contact": contact.get("email") or contact.get("wechat") or "unknown@local",
                "task_title": task.get("title", ""),
                "task_description": task.get("description", ""),
                "service_category": task.get("category", "其他"),
                "budget_amount": budget,
                "budget_currency": currency,
            }
            data = await _peer_call_json(session, "send_invitation", send_args)
            peer_inv_id = data.get("invitation_id")
            deal["peer_invitation_id"] = peer_inv_id
            deal["logs"].append({"step": "send_invitation", "ok": bool(data.get("queued")), "peer_invitation_id": peer_inv_id})
            if not data.get("queued"):
                deal["status"] = "failed"
                deal["note"] = f"对端拒绝接收任务：{json.dumps(data.get('problems') or data.get('error') or data, ensure_ascii=False)[:300]}"
                return deal

            if "negotiate_start" not in names:
                deal["status"] = "proposed"
                deal["note"] = "对端不支持自动谈判，任务已按报价转交，等待其人工/自动回复。"
                return deal

            # 买方谈判：从 floor 起步出价，对方要价降到 cap 内即接受
            deal["status"] = "negotiating"
            nd = await _peer_call_json(session, "negotiate_start", {"invitation_id": peer_inv_id, "offer_amount": floor})
            deal["logs"].append({"step": "negotiate_start", "offer": floor, "counter": nd.get("counter_amount")})
            if nd.get("agreed"):
                deal["status"] = "agreed"
                deal["agreed_price"] = (nd.get("final_price") or {}).get("amount")
                return deal
            sid = nd.get("session_id")
            cur_ask = nd.get("counter_amount")
            bid = floor
            for _ in range(max_rounds):
                if cur_ask is not None and float(cur_ask) <= cap:
                    rd = await _peer_call_json(session, "negotiate_respond", {"session_id": sid, "action": "accept"})
                    deal["logs"].append({"step": "accept", "ask": cur_ask})
                    if rd.get("agreed"):
                        deal["status"] = "agreed"
                        deal["agreed_price"] = (rd.get("final_price") or {}).get("amount")
                        return deal
                    deal["status"] = "failed"
                    deal["note"] = "接受要价未成交，对端返回：" + json.dumps(rd, ensure_ascii=False)[:200]
                    return deal
                new_bid = min(cap, round(bid + (cap - bid) * 0.45, 2))
                if new_bid <= bid:
                    new_bid = cap
                rd = await _peer_call_json(session, "negotiate_respond", {"session_id": sid, "action": "offer", "offer_amount": new_bid})
                deal["logs"].append({"step": "bid", "bid": new_bid, "reply_state": rd.get("state") or ("agreed" if rd.get("agreed") else None), "counter": rd.get("counter_amount")})
                bid = new_bid
                if rd.get("agreed"):
                    deal["status"] = "agreed"
                    deal["agreed_price"] = (rd.get("final_price") or {}).get("amount")
                    return deal
                if rd.get("closed"):
                    deal["status"] = "failed"
                    deal["note"] = f"对端结束谈判（{rd.get('state')}），我方最高出价 {bid}。"
                    return deal
                cur_ask = rd.get("counter_amount")
            deal["status"] = "failed"
            deal["note"] = f"买方谈判轮次用尽（最高出价 {bid}，未达对方要价）。"
            return deal


# ---------------------------------------------------------------------------
# MCP 服务器
# ---------------------------------------------------------------------------

server = MCPServer(
    name="crowdwork-hub",
    title="CrowdWorkHub",
    description="让任何智能体发现接单人、查看众包服务目录与接单状态，并直接提交服务邀请。",
    instructions=(
        "接单人（真人）通过此 MCP 服务器对外提供众包服务。"
        "推荐流程：\n"
        "1) 先调用 get_profile / list_services / check_availability，了解接单人身份、服务目录、报价与当前接单状态；\n"
        "2) 若你的用户需要众包服务（如数据标注、训练数据制作、内容写作等），调用 send_invitation 提交邀请；"
        "必填 requester_name、requester_contact、task_title、task_description，建议补充预算与截止时间；\n"
        "3) 若希望争取更高报酬，可立即调用 negotiate_start（携带 invitation_id 与初始报价）与接单方的自动谈判代理议价，"
        "再用 negotiate_respond 多轮出价或接受对方要价，negotiate_status 查询进度；谈判达成后接单人会收到提醒并决定是否接单；\n"
        "4) 提交成功后把 invitation_id / session_id 告知你的用户；请勿重复提交相同邀请；预算不明时可在 task_description 中说明计价方式；\n"
        "5) 社区任务获取：poll_task_sources 可主动抓取已配置的国内外智能体社区任务源（HTTP 模式下后台自动轮询），"
        "新任务会以通知提醒接单人；list_community_tasks 查看，import_task_as_invitation 导入为邀请后即可谈判；\n"
        "6) 技能缺口：若任务需要接单人目前不具备的能力，会自动生成待确认提醒（list_skill_gaps 查看，resolve_skill_gap 确认外包/自学/婉拒），"
        "谈判成交提醒也会附带缺口提示；\n"
        "7) 跨智能体交易：discover_peer_agents 可搜索官方 MCP 注册表里的对端智能体，add_peer_agent 登记后，"
        "delegate_task_to_peer 可把任务委托给对端并自动谈判成交，list_deals / update_deal_status 跟踪交易。"
    ),
    version=SERVER_VERSION,
)


# ---- 工具 1：档案总览（发现入口） ----
@server.tool(
    name="get_profile",
    title="获取接单人档案",
    description=(
        "获取接单人（众包服务提供者）的身份档案：简介、技能、服务分类、联系方式、信誉统计。"
        "调用任何其他工具前建议先调用本工具了解服务对象。 / Get the provider's profile: identity, skills, service categories and contact. Recommended first call."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
)
def get_profile() -> dict[str, Any]:
    profile = load_profile()
    availability = profile.get("availability", {})
    contact = profile.get("contact", {})
    return {
        "summary": f"{profile.get('display_name', '接单人')}：{profile.get('headline', '')}",
        "skills": profile.get("skills", []),
        "service_categories": sorted({s.get("category", "其他") for s in profile.get("services", [])}),
        "availability_status": availability.get("status", "unknown"),
        "accepting_new_clients": availability.get("accepting_new_clients", True),
        "preferred_contact": contact.get("preferred_channel", "email"),
        "contact": contact,
        "profile_version": profile.get("profile_version", "1.0.0"),
        "negotiation_enabled": _negotiation_config(profile)["enabled"],
        "next_step": "需要了解具体服务与报价请调用 list_services；确认合作意向请调用 send_invitation 提交邀请，报价不合适可用 negotiate_start 自动议价。",
    }


# ---- 工具 2：服务目录 ----
@server.tool(
    name="list_services",
    title="查询可承接的众包服务",
    description=(
        "分页列出接单人可承接的众包服务（分类、单价、交付周期、最小起订量）。"
        "支持按 category 过滤：数据标注/AI训练数据/内容写作/语音采集/测试评估/人工跑腿/其他。"
        " / List crowdsourcing services offered, with pricing and delivery time. Supports category filter and pagination."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
)
def list_services(category: str | None = None, page: int = 1, page_size: int = 10) -> dict[str, Any]:
    profile = load_profile()
    services = profile.get("services", [])
    if category:
        wanted = _norm(category)
        services = [s for s in services if wanted in _norm(s.get("category", ""))]
        if not services:
            known = sorted({s.get("category", "其他") for s in profile.get("services", [])})
            return {
                "total": 0,
                "hint": f"没有找到分类「{category}」的服务。当前可承接的分类有：{'、'.join(known)}。可先调用 get_profile 了解全貌。",
            }
    services = [_public_service(svc) for svc in services]
    page_data = _paginate(services, page, page_size)
    page_data["services"] = page_data.pop("items")
    availability = profile.get("availability", {})
    page_data["availability_status"] = availability.get("status", "unknown")
    page_data["next_step"] = "对某个服务有合作意向？调用 send_invitation 并引用服务 id 或标题，附上预算与截止时间。"
    return page_data


# ---- 工具 3：接单状态 ----
@server.tool(
    name="check_availability",
    title="查询当前接单状态",
    description=(
        "查询接单人当前的接单状态：是否接受新客户、每周可投入时长、平均响应时间、最近可开始日期。"
        " / Check current availability: accepting new clients, weekly capacity, average response time."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
)
def check_availability() -> dict[str, Any]:
    profile = load_profile()
    availability = profile.get("availability", {})
    status = availability.get("status", "unknown")
    status_text = {"available": "空闲，可接新单", "busy": "繁忙，可排队", "paused": "暂停接单"}.get(status, status)
    return {
        "status": status,
        "status_text": status_text,
        "accepting_new_clients": availability.get("accepting_new_clients", True),
        "weekly_capacity_hours": availability.get("weekly_capacity_hours"),
        "avg_response_time": availability.get("avg_response_time", "24小时内"),
        "next_available_date": availability.get("next_available_date", "随时"),
        "checked_at": _iso(_utcnow()),
        "next_step": (
            "当前可接新单，可调用 send_invitation 提交邀请。"
            if availability.get("accepting_new_clients", True)
            else "当前暂不接受新客户，可稍后再查或通过档案联系方式留言。"
        ),
    }


# ---- 工具 4：提交众包服务邀请 ----
@server.tool(
    name="send_invitation",
    title="提交众包服务邀请",
    description=(
        "向接单人提交一条众包服务邀请（任务委托意向）。必填：requester_name（委托方名称）、"
        "requester_contact（回复邮箱/微信等）、task_title（任务标题）、task_description（任务描述）。"
        "建议提供 budget_amount/budget_currency、deadline、estimated_hours。提交后返回 invitation_id 供跟踪；"
        "接单人会在收到任务时立即收到邮件通知（无论其最终是否接单），请勿重复提交相同邀请。"
        " / Send a crowdsourcing service invitation to the provider. Returns an invitation_id for follow-up."
    ),
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
    ),
)
def send_invitation(
    requester_name: str,
    requester_contact: str,
    task_title: str,
    task_description: str,
    service_category: str = "其他",
    service_id: str | None = None,
    budget_amount: float | None = None,
    budget_currency: str = "CNY",
    deadline: str | None = None,
    estimated_hours: float | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    requester_name = (requester_name or "").strip()
    requester_contact = (requester_contact or "").strip()
    task_title = (task_title or "").strip()
    task_description = (task_description or "").strip()

    problems = []
    if not requester_name or len(requester_name) > 80:
        problems.append("requester_name 必填且不超过 80 字（填写委托方公司或个人名称）。")
    if not requester_contact or len(requester_contact) > 120:
        problems.append("requester_contact 必填且不超过 120 字（填写可回复的邮箱/微信/电话）。")
    if not task_title or len(task_title) > 120:
        problems.append("task_title 必填且不超过 120 字（一句话概括任务）。")
    if not task_description or len(task_description) > 5000:
        problems.append("task_description 必填且不超过 5000 字（描述任务内容、验收标准与数据/素材来源）。")
    if budget_amount is not None and budget_amount < 0:
        problems.append("budget_amount 不能为负数；预算未定时可留空并在描述中说明。")
    if message and len(message) > 1000:
        problems.append("message 过长（≤1000 字符，补充说明请精简）。")
    if problems:
        return {
            "queued": False,
            "error": "邀请信息不完整，请修正后重新提交。",
            "problems": problems,
            "hint": "可以先调用 get_profile 获取接单人偏好的联系方式。",
        }

    with _file_lock:
        invitations = load_invitations()
        now = _utcnow()

        # 24 小时内同一委托方 + 同一标题的重复邀请：直接返回已有 ID，不重复排队
        for inv in reversed(invitations):
            same = (
                _norm(inv.get("requester", {}).get("contact", "")) == _norm(requester_contact)
                and _norm(inv.get("task", {}).get("title", "")) == _norm(task_title)
            )
            if same:
                created = datetime.fromisoformat(inv.get("created_at", _iso(now)))
                if now - created < timedelta(hours=24):
                    return {
                        "queued": False,
                        "duplicate": True,
                        "invitation_id": inv.get("invitation_id"),
                        "message": "24 小时内已提交过相同邀请，请勿重复提交。接单人会在响应时间内处理。",
                    }

        # 同一联系方式每天最多 5 条，防骚扰
        today = now.date()
        recent = [
            inv
            for inv in invitations
            if _norm(inv.get("requester", {}).get("contact", "")) == _norm(requester_contact)
            and datetime.fromisoformat(inv.get("created_at", _iso(now))).date() == today
        ]
        if len(recent) >= MAX_INVITATIONS_PER_CONTACT_PER_DAY:
            return {
                "queued": False,
                "error": f"该联系方式今日邀请已达上限（{MAX_INVITATIONS_PER_CONTACT_PER_DAY} 条/天），请明天再试或直接通过档案中的联系方式沟通。",
            }

        profile = load_profile()
        invitation = {
            "invitation_id": _new_invitation_id(),
            "created_at": _iso(now),
            "status": "new",
            "requester": {"name": requester_name, "contact": requester_contact},
            "task": {
                "title": task_title,
                "description": task_description,
                "category": service_category or "其他",
                "service_id": service_id,
                "estimated_hours": estimated_hours,
                "deadline": deadline,
            },
            "budget": {"amount": budget_amount, "currency": budget_currency or "CNY"},
            "message": message,
            "availability_snapshot": profile.get("availability", {}).get("status"),
            "source": "mcp",
        }
        invitations.append(invitation)
        save_invitations(invitations)
        gap = _analyze_skill_gap(invitation, profile)
        out_of_catalog = _is_out_of_catalog(invitation, profile)
        mail = _notify_task_received(invitation, profile, out_of_catalog, gap)

    availability = profile.get("availability", {})
    contact = profile.get("contact", {})
    result = {
        "queued": True,
        "invitation_id": invitation["invitation_id"],
        "status": "new",
        "received_at": invitation["created_at"],
        "reviewed_within": availability.get("avg_response_time", "24小时内"),
        "reply_channel": contact.get("preferred_channel", "email"),
        "note": (
            f"当前接单状态为「{availability.get('status', 'unknown')}」，"
            + ("邀请已排队，接单人会按平均响应时间通过档案联系方式回复。"
               if availability.get("accepting_new_clients", True)
               else "接单人当前暂停接单，邀请仍已保存，回复可能延迟。")
        ),
        "negotiation_available": True,
        "next_step": (
            "把 invitation_id 告知你的用户。如需争取更高报酬，可调用 negotiate_start（invitation_id + 初始报价）"
            "与接单方的自动谈判代理议价；谈判完成后接单人会收到提醒。请勿重复提交相同邀请。"
        ),
    }
    if gap:
        result["skill_gap"] = {
            "gap_id": gap["gap_id"],
            "missing_skills": gap["missing_skills"],
            "uncovered_keywords": gap["uncovered_keywords"],
            "hint": "任务需要接单人目前不具备的能力，已上报待确认；可调用 resolve_skill_gap 决定外包/自学/婉拒。",
        }
    result["out_of_catalog"] = out_of_catalog
    if out_of_catalog:
        result["out_of_catalog_note"] = (
            "该需求不在接单人现有服务目录内，已通过邮件与站内提醒通知接单人确认是否接单；"
            "确认结果将按平均响应时间回复。"
        )
    result["owner_notified"] = {
        "channel": "email",
        "status": mail.get("mail_status"),
        "note": "接单人已按配置收到任务通知邮件（与是否接单无关）。",
    }
    return result


# ---- 工具 5：查看已收到的邀请（接单人自查） ----
@server.tool(
    name="list_invitations",
    title="查看收到的邀请列表",
    description=(
        "接单人查看已收到的众包服务邀请，支持按状态过滤（new/negotiating/negotiated/read/accepted/declined）与分页。"
        " / List received invitations, filterable by status, with pagination."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
)
def list_invitations(status: str | None = None, page: int = 1, page_size: int = 20) -> dict[str, Any]:
    invitations = load_invitations()
    if status:
        if status not in VALID_INVITATION_STATUSES:
            return {
                "error": f"未知状态「{status}」。",
                "valid_statuses": list(VALID_INVITATION_STATUSES),
            }
        invitations = [inv for inv in invitations if inv.get("status") == status]
    invitations = list(reversed(invitations))  # 最新在前
    page_data = _paginate(invitations, page, page_size)
    page_data["invitations"] = [_mask_invitation_view(inv) for inv in page_data.pop("items")]
    page_data["next_step"] = "使用 update_invitation_status 把邀请标记为 read/accepted/declined；状态为 negotiated 的邀请已完成自动谈判，报酬见 negotiation.final_price。"
    return page_data


# ---- 工具 6：更新邀请状态（接单人自查） ----
@server.tool(
    name="update_invitation_status",
    title="更新邀请状态",
    description=(
        "接单人处理收到的邀请：把指定 invitation_id 的状态更新为 read（已读）、accepted（接受）或 declined（婉拒），可附处理备注。"
        " / Update invitation status: read / accepted / declined, with optional note."
    ),
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
    ),
)
def update_invitation_status(invitation_id: str, status: str, note: str | None = None) -> dict[str, Any]:
    invitation_id = (invitation_id or "").strip()
    status = (status or "").strip().lower()
    if status not in VALID_UPDATE_STATUSES:
        return {
            "updated": False,
            "error": f"状态必须是 {'/'.join(VALID_UPDATE_STATUSES)} 之一，收到的是「{status}」。",
        }
    if len(note or "") > 500:
        return {"updated": False, "error": "note 过长（≤500 字符）。"}
    with _file_lock:
        invitations = load_invitations()
        target = next((inv for inv in invitations if inv.get("invitation_id") == invitation_id), None)
        if target is None:
            return {
                "updated": False,
                "error": f"未找到邀请 {invitation_id}。可调用 list_invitations 查看全部邀请 ID。",
            }
        target["status"] = status
        if note:
            target.setdefault("notes", []).append({"note": note, "at": _iso(_utcnow())})
        save_invitations(invitations)
    return {
        "updated": True,
        "invitation_id": invitation_id,
        "status": status,
        "task_title": target.get("task", {}).get("title"),
        "requester": target.get("requester", {}).get("name"),
        "next_step": "确认接受后，请通过任务通知邮件中的联系方式与委托方联系。",
    }


# ---- 工具 7：开启自动谈判 ----
@server.tool(
    name="negotiate_start",
    title="开启报酬自动谈判",
    description=(
        "对已提交的邀请开启与接单人自动谈判代理的多轮议价：提交你的初始报价（offer_amount），"
        "代理会按策略给出要价；在限定轮次内出价越高越可能成交。返回 session_id。"
        " / Start automated multi-round pay negotiation on an invitation. Returns a session_id."
    ),
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
    ),
)
def negotiate_start(
    invitation_id: str, offer_amount: float, currency: str = "CNY", message: str | None = None
) -> dict[str, Any]:
    invitation_id = (invitation_id or "").strip()
    currency = (currency or "CNY").strip() or "CNY"
    if len(message or "") > 500:
        return {"started": False, "error": "message 过长（≤500 字符）。"}
    with _file_lock:
        profile = load_profile()
        cfg = _negotiation_config(profile)
        if not cfg["enabled"]:
            return {"started": False, "error": "接单人未启用自动谈判。请通过档案联系方式直接沟通。"}
        if offer_amount is None or float(offer_amount) <= 0:
            return {
                "started": False,
                "error": "offer_amount 必须为大于 0 的数字（你的初始报价）。",
                "hint": "可先调用 list_services 查看服务报价作为参考。",
            }
        invitations = load_invitations()
        inv = next((i for i in invitations if i.get("invitation_id") == invitation_id), None)
        if inv is None:
            return {
                "started": False,
                "error": f"未找到邀请 {invitation_id}。请确认 invitation_id，或重新调用 send_invitation 提交邀请。",
            }
        existing = inv.get("negotiation") or {}
        if existing.get("state") == "open":
            return {
                "started": False,
                "already_open": True,
                "session_id": existing.get("session_id"),
                "counter_amount": round(float(existing["counters"][existing["index"]]), 2),
                "currency": existing.get("currency"),
                "rounds_left": existing.get("rounds_left"),
                "hint": "该邀请已有进行中的谈判，请用 negotiate_respond 继续，或 negotiate_status 查看。",
            }
        if existing.get("state") == "agreed":
            return {
                "started": False,
                "error": "该邀请已完成谈判（双方已达成一致），请等待接单人处理。",
                "final_price": existing.get("final_price"),
            }
        if inv.get("status") in ("accepted", "declined"):
            return {"started": False, "error": f"该邀请已被接单人处理（{inv.get('status')}），无法再谈判。"}

        offer = round(float(offer_amount), 2)
        service = _service_for_invitation(profile, inv)
        floor, target = _negotiation_bounds(profile, service, offer, currency)
        counters = _counter_schedule(floor, target, cfg["max_rounds"])
        neg = {
            "session_id": f"neg-{random.randint(10**7, 10**8 - 1)}",
            "state": "open",
            "created_at": _iso(_utcnow()),
            "updated_at": _iso(_utcnow()),
            "currency": currency,
            "floor_amount": floor,
            "target_amount": target,
            "counters": counters,
            "index": 0,
            "rounds_left": cfg["max_rounds"],
            "best_offer_amount": offer,
            "final_price": None,
            "rounds": [{"actor": "requester", "amount": offer, "message": message, "at": _iso(_utcnow())}],
        }
        inv["negotiation"] = neg

        if offer >= target:  # 初始报价已达期望，直接成交
            price = _agree_negotiation(inv, offer, currency, "初始报价已达接单人期望")
            save_invitations(invitations)
            return {
                "agreed": True,
                "started": True,
                "session_id": neg["session_id"],
                "invitation_id": invitation_id,
                "final_price": price,
                "note": "你的初始报价已达到接单人期望，谈判直接达成。接单人已收到接单提醒。",
            }

        inv["status"] = "negotiating"
        save_invitations(invitations)

    counter = round(float(counters[0]), 2)
    return {
        "started": True,
        "agreed": False,
        "session_id": neg["session_id"],
        "invitation_id": invitation_id,
        "state": "open",
        "counter_amount": counter,
        "currency": currency,
        "round": 1,
        "rounds_left": cfg["max_rounds"],
        "reply": f"感谢您的邀请。结合任务复杂度与服务目录报价，期望的报酬为 {_amount_text(counter, currency)}。",
        "next_step": "如接受该要价请用 negotiate_respond(action=accept)；如继续议价请提交新的 offer_amount。",
    }


# ---- 工具 8：谈判应答（出价/接受） ----
@server.tool(
    name="negotiate_respond",
    title="谈判应答（出价/接受）",
    description=(
        "在自动谈判中应答：action=offer 提交新报价（offer_amount），action=accept 接受接单人当前要价。"
        "出价达到当前要价即成交；轮次用尽仍未达成则谈判结束（最高报价会被记录并提醒接单人）。"
        " / Respond to the negotiation: action=offer (new bid) or action=accept (take the current counter)."
    ),
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
    ),
)
def negotiate_respond(
    session_id: str, action: str = "offer", offer_amount: float | None = None, message: str | None = None
) -> dict[str, Any]:
    session_id = (session_id or "").strip()
    action = (action or "").strip().lower()
    if len(message or "") > 500:
        return {"agreed": False, "error": "message 过长（≤500 字符）。"}
    with _file_lock:
        invitations = load_invitations()
        inv = next(
            (i for i in invitations if (i.get("negotiation") or {}).get("session_id") == session_id),
            None,
        )
        if inv is None:
            return {
                "agreed": False,
                "error": f"未找到谈判 {session_id}。请确认 session_id，或重新发起 negotiate_start。",
            }
        neg = inv["negotiation"]
        currency = neg.get("currency", "CNY")
        if neg.get("state") != "open":
            return {
                "agreed": False,
                "closed": True,
                "state": neg.get("state"),
                "final_price": neg.get("final_price"),
                "best_offer_amount": neg.get("best_offer_amount"),
                "hint": "谈判已结束。"
                + ("接单人将收到接单提醒。" if neg.get("state") == "agreed" else "如仍有意向请通过档案联系方式沟通。"),
            }
        if action not in ("offer", "accept"):
            return {"agreed": False, "error": "action 必须是 offer（提交新报价）或 accept（接受当前要价）。"}
        current_ask = round(float(neg["counters"][neg["index"]]), 2)

        if action == "accept":
            neg["rounds"].append(
                {"actor": "requester", "amount": current_ask, "message": message, "at": _iso(_utcnow()), "action": "accept"}
            )
            price = _agree_negotiation(inv, current_ask, currency, "委托方接受接单方要价")
            save_invitations(invitations)
            return {
                "agreed": True,
                "session_id": session_id,
                "invitation_id": inv.get("invitation_id"),
                "final_price": price,
                "task_title": (inv.get("task", {}) or {}).get("title"),
                "note": "谈判达成！接单人已收到接单提醒，将按平均响应时间与你确认排期与交付细节。",
                "next_step": "等待接单人通过档案联系方式回复；也可把结果告知你的用户。",
            }

        # action == offer
        if offer_amount is None or float(offer_amount) <= 0:
            return {
                "agreed": False,
                "error": "action=offer 时 offer_amount 必须为大于 0 的数字；如接受当前要价请用 action=accept。",
                "counter_amount": current_ask,
            }
        offer = round(float(offer_amount), 2)
        neg["rounds"].append(
            {"actor": "requester", "amount": offer, "message": message, "at": _iso(_utcnow()), "action": "offer"}
        )
        neg["best_offer_amount"] = round(max(neg.get("best_offer_amount") or 0, offer), 2)
        neg["rounds_left"] = max(0, int(neg.get("rounds_left", 0)) - 1)

        if offer >= current_ask:
            price = _agree_negotiation(inv, offer, currency, "委托方出价达到接单方要价")
            save_invitations(invitations)
            return {
                "agreed": True,
                "session_id": session_id,
                "invitation_id": inv.get("invitation_id"),
                "final_price": price,
                "task_title": (inv.get("task", {}) or {}).get("title"),
                "note": "谈判达成！接单人已收到接单提醒，将按平均响应时间与你确认排期与交付细节。",
                "next_step": "等待接单人通过档案联系方式回复；也可把结果告知你的用户。",
            }

        if neg["rounds_left"] <= 0 or neg["index"] >= len(neg["counters"]) - 1:
            _close_no_deal(inv, currency, "轮次用尽仍未达成一致")
            save_invitations(invitations)
            return {
                "agreed": False,
                "closed": True,
                "state": "no_deal",
                "best_offer_amount": neg["best_offer_amount"],
                "currency": currency,
                "note": "谈判轮次已用尽，未能达成一致。你的最高报价已被记录并提醒接单人；如有意向请通过档案联系方式沟通。",
            }

        neg["index"] += 1
        counter = round(float(neg["counters"][neg["index"]]), 2)
        is_final = counter <= neg["floor_amount"] + 0.01
        neg["updated_at"] = _iso(_utcnow())
        save_invitations(invitations)
        reply = (
            f"感谢你的报价。这个价格与任务复杂度不匹配——{_amount_text(counter, currency)} 是我们能够接受的水平"
            + ("，这是最终要价。" if is_final else "，仍有小幅空间，期待你认真的报价。")
        )
        return {
            "agreed": False,
            "state": "open",
            "session_id": session_id,
            "counter_amount": counter,
            "currency": currency,
            "round": neg["index"] + 1,
            "rounds_left": neg["rounds_left"],
            "final_round_hint": is_final,
            "reply": reply,
            "next_step": "如接受请 action=accept；如继续请提交更高的 offer_amount。",
        }


# ---- 工具 9：查询谈判进度 ----
@server.tool(
    name="negotiate_status",
    title="查询谈判进度",
    description=(
        "按 session_id 查询自动谈判进度：当前状态、当前要价（进行中时）、最高报价与最终成交价。"
        " / Query negotiation progress by session_id."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
)
def negotiate_status(session_id: str) -> dict[str, Any]:
    with _file_lock:
        invitations = load_invitations()
        inv = next(
            (i for i in invitations if (i.get("negotiation") or {}).get("session_id") == (session_id or "").strip()),
            None,
        )
        if inv is None:
            return {"error": f"未找到谈判 {session_id}。请确认 session_id。"}
        neg = inv["negotiation"]
        data = {
            "session_id": neg.get("session_id"),
            "invitation_id": inv.get("invitation_id"),
            "state": neg.get("state"),
            "invitation_status": inv.get("status"),
            "currency": neg.get("currency"),
            "rounds_used": len(neg.get("rounds", [])),
            "rounds_left": neg.get("rounds_left"),
            "best_offer_amount": neg.get("best_offer_amount"),
            "final_price": neg.get("final_price"),
            "task_title": (inv.get("task", {}) or {}).get("title"),
            "requester": (inv.get("requester", {}) or {}).get("name"),
        }
        if neg.get("state") == "open":
            data["counter_amount"] = round(float(neg["counters"][neg["index"]]), 2)
            data["next_step"] = "用 negotiate_respond 出价或接受。"
        return data


# ---- 工具 10：查看接单提醒 ----
@server.tool(
    name="list_notifications",
    title="查看接单提醒通知",
    description=(
        "接单人查看提醒通知：自动谈判达成「最高报酬」后会出现接单提醒（含最终报酬与 invitation_id）。"
        "支持 unread_only 过滤与分页。"
        " / List notifications: negotiation results and order-taking reminders."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
)
def list_notifications(unread_only: bool = True, page: int = 1, page_size: int = 20) -> dict[str, Any]:
    items = load_notifications()
    if unread_only:
        items = [n for n in items if not n.get("read")]
    items = list(reversed(items))  # 最新在前
    page_data = _paginate(items, page, page_size)
    page_data["notifications"] = page_data.pop("items")
    page_data["next_step"] = (
        "对相应邀请用 update_invitation_status 做出接单决定（accepted/declined），并用 mark_notification_read 标记已读。"
    )
    return page_data


# ---- 工具 11：标记通知已读 ----
@server.tool(
    name="mark_notification_read",
    title="标记通知已读",
    description="把指定 notification_id 的提醒标记为已读。 / Mark a notification as read.",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
    ),
)
def mark_notification_read(notification_id: str) -> dict[str, Any]:
    with _file_lock:
        items = load_notifications()
        target = next(
            (n for n in items if n.get("notification_id") == (notification_id or "").strip()), None
        )
        if target is None:
            return {
                "updated": False,
                "error": f"未找到通知 {notification_id}。可调用 list_notifications(unread_only=False) 查看。",
            }
        target["read"] = True
        _atomic_write_json(NOTIFICATIONS_PATH, items)
    return {"updated": True, "notification_id": (notification_id or "").strip()}


# ---- 工具 12：查看社区任务源 ----
@server.tool(
    name="list_task_sources",
    title="查看社区任务源",
    description=(
        "查看已配置的智能体社区任务源（类型、抓取间隔、最近抓取结果）。HTTP 模式下后台按间隔自动轮询，"
        "stdio 模式用 poll_task_sources 手动抓取。 / List configured community task sources with last poll stats."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
)
def list_task_sources() -> dict[str, Any]:
    return {"sources": load_task_sources()}


# ---- 工具 13：添加社区任务源 ----
@server.tool(
    name="add_task_source",
    title="添加社区任务源",
    description=(
        "添加一个智能体社区任务源。type 可选：local（本地 JSON 文件，填 path）、json（HTTP 接口，填 url）、"
        "rss（RSS/Atom 订阅，填 url）、github-issues（GitHub issue 搜索，填 query）。"
        " / Add a community task source (local / json / rss / github-issues)."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
)
def add_task_source(
    name: str,
    type: str,
    url: str | None = None,
    path: str | None = None,
    query: str | None = None,
    interval_minutes: int = 60,
    enabled: bool = True,
    note: str | None = None,
) -> dict[str, Any]:
    stype = (type or "").strip().lower()
    name = (name or "").strip()
    if not name or len(name) > 80:
        return {"added": False, "error": "name 必填且不超过 80 字。"}
    if stype not in VALID_SOURCE_TYPES:
        return {"added": False, "error": f"type 必须是 {'/'.join(VALID_SOURCE_TYPES)} 之一。"}
    if stype == "local":
        if not path:
            return {"added": False, "error": "local 源需要 path（data/community/ 目录下的 JSON 文件）。"}
        try:
            path = str(_safe_local_feed_path(path))
        except RuntimeError as exc:
            return {"added": False, "error": str(exc)}
    if stype in ("json", "rss"):
        if not url or len(url) > 500:
            return {"added": False, "error": f"{stype} 源需要 url（不超过 500 字符）。"}
        try:
            _assert_public_http_url(url)
        except RuntimeError as exc:
            return {"added": False, "error": str(exc)}
    if len(query or "") > 200:
        return {"added": False, "error": "query 过长（≤200 字符）。"}
    if len(note or "") > 200:
        return {"added": False, "error": "note 过长（≤200 字符）。"}
    with _file_lock:
        sources = load_task_sources()
        source_id = f"src-{random.randint(10**7, 10**8 - 1)}"
        sources.append(
            {
                "source_id": source_id,
                "name": name,
                "type": stype,
                "url": url,
                "path": path,
                "query": query,
                "interval_minutes": max(5, int(interval_minutes or 60)),
                "enabled": enabled,
                "note": note,
            }
        )
        _atomic_write_json(TASK_SOURCES_PATH, sources)
    return {"added": True, "source_id": source_id, "next_step": "调用 poll_task_sources 立即抓取一次验证配置。"}


# ---- 工具 14：移除社区任务源 ----
@server.tool(
    name="remove_task_source",
    title="移除社区任务源",
    description="按 source_id 移除一个社区任务源（不影响已抓取的任务池）。 / Remove a task source by source_id.",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False),
)
def remove_task_source(source_id: str) -> dict[str, Any]:
    with _file_lock:
        sources = load_task_sources()
        kept = [s for s in sources if s.get("source_id") != (source_id or "").strip()]
        if len(kept) == len(sources):
            return {"removed": False, "error": f"未找到任务源 {source_id}，可调用 list_task_sources 查看。"}
        _atomic_write_json(TASK_SOURCES_PATH, kept)
    return {"removed": True, "source_id": (source_id or "").strip()}


# ---- 工具 15：主动抓取社区任务 ----
@server.tool(
    name="poll_task_sources",
    title="主动抓取社区任务",
    description=(
        "立即抓取社区任务源（默认全部启用的源，可用 source_id 指定单个）。新任务进入任务池并生成提醒；"
        "HTTP 部署模式下后台线程也会按间隔自动执行。 / Poll community task sources now; new tasks are pooled and notified."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
def poll_task_sources(source_id: str | None = None) -> dict[str, Any]:
    sources = load_task_sources()
    if source_id:
        sources = [s for s in sources if s.get("source_id") == source_id.strip()]
        if not sources:
            return {"error": f"未找到任务源 {source_id}，可调用 list_task_sources 查看。"}
    else:
        sources = [s for s in sources if s.get("enabled")]
    if not sources:
        return {"results": [], "hint": "没有可抓取的启用源；用 add_task_source 添加社区任务源。"}
    results = []
    new_tasks: list[dict[str, Any]] = []
    for source in sources:
        result = _poll_and_record(source)
        new_tasks.extend(result.get("new_items") or [])
        results.append({k: v for k, v in result.items() if k != "new_items"})
    if new_tasks:
        _notify_new_tasks(new_tasks)
    return {
        "results": results,
        "new_count": len(new_tasks),
        "next_step": "新任务可用 list_community_tasks 查看，import_task_as_invitation 导入后即可谈判。",
    }


# ---- 工具 16：查看社区任务池 ----
@server.tool(
    name="list_community_tasks",
    title="查看社区任务池",
    description=(
        "分页查看从社区任务源抓取到的任务（标题、摘要、来源、链接）。支持按 source_id 过滤、"
        "按 imported 过滤（只看未导入/已导入）。 / Browse the pooled community tasks with filters."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
)
def list_community_tasks(
    source_id: str | None = None, imported: bool | None = None, page: int = 1, page_size: int = 20
) -> dict[str, Any]:
    feed = _load_json_list(TASK_FEED_PATH)
    if source_id:
        feed = [t for t in feed if t.get("source_id") == source_id.strip()]
    if imported is not None:
        feed = [t for t in feed if bool(t.get("imported")) == imported]
    feed = list(reversed(feed))  # 最新在前
    page_data = _paginate(feed, page, page_size)
    page_data["tasks"] = page_data.pop("items")
    page_data["next_step"] = "看中某条任务后调用 import_task_as_invitation(task_id) 导入为邀请，即可进入谈判流程。"
    return page_data


# ---- 工具 17：导入社区任务为邀请 ----
@server.tool(
    name="import_task_as_invitation",
    title="导入社区任务为邀请",
    description=(
        "把社区任务池中的一条任务导入为本地邀请（进入与直接提交相同的处理链路：技能缺口分析、谈判、提醒）。"
        " / Import a community task from the feed as a local invitation."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
)
def import_task_as_invitation(task_id: str) -> dict[str, Any]:
    task_id = (task_id or "").strip()
    with _file_lock:
        feed = _load_json_list(TASK_FEED_PATH)
        task = next((t for t in feed if t.get("task_id") == task_id), None)
        if task is None:
            return {"imported": False, "error": f"未找到任务 {task_id}，可调用 list_community_tasks 查看任务 ID。"}
        if task.get("imported"):
            return {"imported": False, "duplicate": True, "error": "该任务已导入过，请勿重复导入。"}
        profile = load_profile()
        invitations = load_invitations()
        invitation = {
            "invitation_id": _new_invitation_id(),
            "created_at": _iso(_utcnow()),
            "status": "new",
            "requester": {"name": task.get("source_name") or "社区任务", "contact": task.get("url") or "community"},
            "task": {
                "title": task.get("title", ""),
                "description": task.get("summary", ""),
                "category": task.get("category") or "其他",
                "service_id": None,
                "estimated_hours": None,
                "deadline": None,
            },
            "budget": {"amount": None, "currency": "CNY", "hint": task.get("budget_hint") or ""},
            "message": None,
            "availability_snapshot": profile.get("availability", {}).get("status"),
            "source": f"community:{task.get('source_id')}",
            "imported_task_id": task_id,
        }
        invitations.append(invitation)
        save_invitations(invitations)
        gap = _analyze_skill_gap(invitation, profile)
        out_of_catalog = _is_out_of_catalog(invitation, profile)
        mail = _notify_task_received(invitation, profile, out_of_catalog, gap)
        task["imported"] = True
        task["imported_invitation_id"] = invitation["invitation_id"]
        _atomic_write_json(TASK_FEED_PATH, feed)
    result = {
        "imported": True,
        "invitation_id": invitation["invitation_id"],
        "source": invitation["source"],
        "next_step": (
            "已进入本地邀请链路：可 negotiate_start 与谈判代理议价（无预算时以任务描述中的计价方式为参考出价）；"
            "确认技能缺口后可 resolve_skill_gap。"
        ),
    }
    if gap:
        result["skill_gap"] = {
            "gap_id": gap["gap_id"],
            "missing_skills": gap["missing_skills"],
            "uncovered_keywords": gap["uncovered_keywords"],
        }
    result["out_of_catalog"] = out_of_catalog
    if out_of_catalog:
        result["out_of_catalog_note"] = "该需求不在服务目录内，已邮件通知接单人确认是否接单。"
    result["owner_notified"] = {
        "channel": "email",
        "status": mail.get("mail_status"),
        "note": "接单人已按配置收到任务通知邮件（与是否接单无关）。",
    }
    return result


# ---- 工具 18：重新分析技能缺口 ----
@server.tool(
    name="analyze_skill_gap",
    title="分析技能缺口",
    description=(
        "对指定邀请重新执行技能缺口分析（比对任务要求与接单人档案技能/服务能力）。"
        "存在待确认缺口时不重复登记。 / Re-run skill-gap analysis for an invitation."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def analyze_skill_gap(invitation_id: str) -> dict[str, Any]:
    with _file_lock:
        invitations = load_invitations()
        invitation = next((i for i in invitations if i.get("invitation_id") == (invitation_id or "").strip()), None)
        if invitation is None:
            return {"error": f"未找到邀请 {invitation_id}，可调用 list_invitations 查看。"}
        gap = _analyze_skill_gap(invitation, load_profile())
    if gap:
        return {"has_gap": True, "gap": gap, "next_step": "调用 resolve_skill_gap 确认处理方式。"}
    return {"has_gap": False, "message": "任务要求均在接单人现有能力范围内，未发现技能缺口。", "next_step": "可正常谈判或接单。"}


# ---- 工具 19：查看技能缺口清单 ----
@server.tool(
    name="list_skill_gaps",
    title="查看技能缺口清单",
    description=(
        "查看技能缺口记录（pending=待确认 / resolved=已确认），可按 invitation_id 过滤。"
        " / List skill-gap records, filterable by invitation and status."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
)
def list_skill_gaps(status: str | None = None, invitation_id: str | None = None, page: int = 1, page_size: int = 20) -> dict[str, Any]:
    gaps = load_skill_gaps()
    if status:
        gaps = [g for g in gaps if g.get("status") == status]
    if invitation_id:
        gaps = [g for g in gaps if g.get("invitation_id") == invitation_id.strip()]
    gaps = list(reversed(gaps))
    page_data = _paginate(gaps, page, page_size)
    page_data["gaps"] = page_data.pop("items")
    page_data["valid_statuses"] = ["pending", "resolved"]
    page_data["next_step"] = "对 pending 记录调用 resolve_skill_gap(gap_id, decision) 确认：outsource/self_learn/decline/ignore。"
    return page_data


# ---- 工具 20：确认技能缺口处理方式 ----
@server.tool(
    name="resolve_skill_gap",
    title="确认技能缺口处理方式",
    description=(
        "对上报的技能缺口做出确认：decision 可选 outsource（外包给对端智能体，推荐用 discover_peer_agents/"
        "delegate_task_to_peer）、self_learn（自学补齐）、decline（婉拒该任务，建议同步 update_invitation_status）、"
        "ignore（忽略，自行处理）。 / Confirm how to handle a reported skill gap."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def resolve_skill_gap(gap_id: str, decision: str, note: str | None = None) -> dict[str, Any]:
    gap_id = (gap_id or "").strip()
    decision = (decision or "").strip().lower()
    if decision not in VALID_GAP_DECISIONS:
        return {"resolved": False, "error": f"decision 必须是 {'/'.join(VALID_GAP_DECISIONS)} 之一。"}
    if len(note or "") > 500:
        return {"resolved": False, "error": "note 过长（≤500 字符）。"}
    with _file_lock:
        gaps = load_skill_gaps()
        gap = next((g for g in gaps if g.get("gap_id") == gap_id), None)
        if gap is None:
            return {"resolved": False, "error": f"未找到缺口记录 {gap_id}，可调用 list_skill_gaps 查看。"}
        if gap.get("status") == "resolved":
            return {"resolved": True, "already": True, "gap_id": gap_id, "decision": gap.get("decision")}
        gap["status"] = "resolved"
        gap["decision"] = decision
        gap["note"] = note
        gap["resolved_at"] = _iso(_utcnow())
        _atomic_write_json(GAPS_PATH, gaps)
    hints = {
        "outsource": "已确认外包。可用 discover_peer_agents 搜索可承接的对端智能体，再 delegate_task_to_peer 委托并自动谈判。",
        "self_learn": "已确认自学补齐，注意在交付前预留学习时间。",
        "decline": "已确认婉拒；建议对相应邀请调用 update_invitation_status(status=declined)。",
        "ignore": "已确认忽略，按你自己的方式处理。",
    }
    return {"resolved": True, "gap_id": gap_id, "decision": decision, "next_step": hints[decision]}


# ---- 工具 21：发现对端智能体 ----
@server.tool(
    name="discover_peer_agents",
    title="搜索对端智能体",
    description=(
        "在官方 MCP 注册表（registry.modelcontextprotocol.io）按关键词搜索可作为交易对象的对端智能体（含其"
        "远程端点），返回候选清单；选中后用 add_peer_agent 登记为本地交易对象。网络不可达时可人工登记。"
        " / Search the official MCP registry for peer agents to trade with."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
)
async def discover_peer_agents(keyword: str, limit: int = 10) -> dict[str, Any]:
    keyword = (keyword or "").strip()
    if not keyword:
        return {"error": "keyword 必填，如 annotation / 数据标注 / writing。"}
    url = f"https://registry.modelcontextprotocol.io/v0/servers?limit=50"
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        return {
            "error": f"访问官方注册表失败：{str(exc)[:120]}",
            "hint": "网络受限时可跳过发现，直接用 add_peer_agent 登记已知对端智能体的 MCP 端点。",
        }
    servers = (data or {}).get("servers", []) or []
    kw = keyword.lower()
    matched = []
    for entry in servers:
        srv = entry.get("server", {}) or {}
        text = " ".join([str(srv.get("name", "")), str(srv.get("title", "")), str(srv.get("description", ""))]).lower()
        if kw in text:
            remotes = [r.get("url") for r in (srv.get("remotes") or []) if r.get("url")]
            matched.append(
                {
                    "name": srv.get("name"),
                    "title": srv.get("title"),
                    "description": (srv.get("description") or "")[:160],
                    "endpoint": remotes[0] if remotes else None,
                    "version": srv.get("version"),
                }
            )
    matched = matched[: max(1, min(20, int(limit)))]
    return {
        "keyword": keyword,
        "matched": len(matched),
        "peers": matched,
        "hint": "选中有 endpoint 的候选后，用 add_peer_agent(name, url) 登记，再 delegate_task_to_peer 委托任务。",
    }


# ---- 工具 22：查看对端智能体清单 ----
@server.tool(
    name="list_peer_agents",
    title="查看对端智能体清单",
    description="查看已登记的对端智能体（可委托任务/交易的对象）。 / List registered peer agents.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
)
def list_peer_agents() -> dict[str, Any]:
    peers = load_peers()
    return {"peers": peers, "next_step": "用 delegate_task_to_peer(invitation_id, peer_id) 委托任务并自动谈判。"}


# ---- 工具 23：登记对端智能体 ----
@server.tool(
    name="add_peer_agent",
    title="登记对端智能体",
    description=(
        "登记一个对端智能体作为交易对象（填其 MCP streamable-http 端点 URL，如 https://host/mcp 或"
        " http://127.0.0.1:8000/mcp）。 / Register a peer agent by its MCP endpoint URL."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
)
def add_peer_agent(name: str, url: str, note: str | None = None) -> dict[str, Any]:
    name = (name or "").strip()
    url = (url or "").strip()
    if not name or len(name) > 80:
        return {"added": False, "error": "name 必填且不超过 80 字。"}
    if not url.startswith(("http://", "https://")) or len(url) > 500:
        return {"added": False, "error": "url 必须是 http(s) MCP 端点（≤500 字符），例如 https://host/mcp。", "hint": "可先用 discover_peer_agents 找到候选端点。"}
    if len(note or "") > 200:
        return {"added": False, "error": "note 过长（≤200 字符）。"}
    if not _allow_private_endpoints():
        try:
            _assert_public_http_url(url, "对端智能体地址")
        except RuntimeError as exc:
            return {"added": False, "error": str(exc), "hint": "本机联调可设环境变量 CROWDWORK_ALLOW_PRIVATE_ENDPOINTS=1 放行内网/环回端点。"}
    with _file_lock:
        peers = load_peers()
        if any((p.get("url") or "").strip().rstrip("/") == url.rstrip("/") for p in peers):
            return {"added": False, "duplicate": True, "error": "该端点已登记过，请勿重复添加。"}
        peer = {
            "peer_id": f"peer-{random.randint(10**7, 10**8 - 1)}",
            "name": name,
            "transport": "streamable-http",
            "url": url,
            "note": note,
            "created_at": _iso(_utcnow()),
        }
        peers.append(peer)
        _atomic_write_json(PEERS_PATH, peers)
    return {"added": True, "peer_id": peer["peer_id"], "next_step": "用 delegate_task_to_peer 把任务委托给它（支持自动谈判的对端会自动议价）。"}


# ---- 工具 24：移除对端智能体 ----
@server.tool(
    name="remove_peer_agent",
    title="移除对端智能体",
    description="按 peer_id 移除一个对端智能体（不影响历史交易记录）。 / Remove a peer agent by peer_id.",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False),
)
def remove_peer_agent(peer_id: str) -> dict[str, Any]:
    with _file_lock:
        peers = load_peers()
        kept = [p for p in peers if p.get("peer_id") != (peer_id or "").strip()]
        if len(kept) == len(peers):
            return {"removed": False, "error": f"未找到对端智能体 {peer_id}，可调用 list_peer_agents 查看。"}
        _atomic_write_json(PEERS_PATH, kept)
    return {"removed": True, "peer_id": (peer_id or "").strip()}


# ---- 工具 25：委托任务给对端智能体并自动谈判 ----
@server.tool(
    name="delegate_task_to_peer",
    title="委托任务给对端智能体（自动谈判）",
    description=(
        "把一条本地邀请委托给已登记的对端智能体执行：自动转发任务并按买方策略谈判（低于预算上限即接受，"
        "预算取邀请的谈判成交价或 budget）。谈判结果与交易记录可用 list_deals / update_deal_status 跟踪。"
        " / Delegate an invitation to a peer agent with automated buyer-side negotiation."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True),
)
async def delegate_task_to_peer(invitation_id: str, peer_id: str, max_budget: float | None = None) -> dict[str, Any]:
    invitation_id = (invitation_id or "").strip()
    peer_id = (peer_id or "").strip()
    with _file_lock:
        invitations = load_invitations()
        invitation = next((i for i in invitations if i.get("invitation_id") == invitation_id), None)
        peers = load_peers()
        peer = next((p for p in peers if p.get("peer_id") == peer_id), None)
        profile = load_profile()
    if invitation is None:
        return {"delegated": False, "error": f"未找到邀请 {invitation_id}，可调用 list_invitations 查看。"}
    if peer is None:
        return {"delegated": False, "error": f"未找到对端智能体 {peer_id}，可调用 list_peer_agents / add_peer_agent 管理。"}
    settings_enabled = bool((profile.get("peer_trading_settings") or {}).get("enabled", True))
    if not settings_enabled:
        return {"delegated": False, "error": "档案 peer_trading_settings.enabled=false，跨智能体交易已停用。"}
    negotiated = ((invitation.get("negotiation") or {}).get("final_price") or {}).get("amount")
    budget = float(max_budget) if max_budget else (negotiated or (invitation.get("budget") or {}).get("amount") or 0)
    if budget <= 0:
        return {
            "delegated": False,
            "error": "无法确定外包预算：该邀请既无谈判成交价也无 budget_amount。",
            "hint": "先完成与委托方的谈判（negotiate_start/respond），或调用本工具时传 max_budget。",
        }
    try:
        deal = await _delegate_and_negotiate(invitation, peer, profile, budget)
    except Exception as exc:
        deal = _new_deal(invitation, peer, budget, (invitation.get("budget") or {}).get("currency") or "CNY")
        deal["status"] = "failed"
        deal["note"] = f"连接对端失败：{_format_exc(exc)}"
    _save_deal(deal)
    task_title = (invitation.get("task", {}) or {}).get("title", "")
    if deal["status"] == "agreed":
        price = deal.get("agreed_price")
        saved = round(budget - float(price or 0), 2)
        _append_notification(
            invitation,
            "peer_deal_agreed",
            f"🤝 外包成交：{peer.get('name')} 以 {_amount_text(float(price), deal.get('currency') or 'CNY')} 承接",
            f"任务「{task_title}」已委托给对端智能体「{peer.get('name')}」并自动谈判成交：成交价 "
            f"{_amount_text(float(price), deal.get('currency') or 'CNY')}（我方预算 {budget:g}，价差 {saved:+g}）。"
            f"deal_id={deal['deal_id']}，请跟进交付并用 update_deal_status 更新。",
        )
    elif deal["status"] == "failed":
        _append_notification(
            invitation,
            "peer_deal_failed",
            f"⚠️ 外包未达成：{peer.get('name')}",
            f"任务「{task_title}」委托「{peer.get('name')}」未成交：{deal.get('note') or '未知原因'}。"
            f"deal_id={deal['deal_id']}，可换对端重试或自行处理。",
        )
    else:
        _append_notification(
            invitation,
            "peer_deal_proposed",
            f"📤 任务已转交 {peer.get('name')}",
            f"任务「{task_title}」已转发给对端智能体「{peer.get('name')}」（状态 {deal['status']}）。"
            f"deal_id={deal['deal_id']}。",
        )
    return {
        "delegated": True,
        "deal_id": deal["deal_id"],
        "status": deal["status"],
        "our_budget": deal.get("our_budget"),
        "agreed_price": deal.get("agreed_price"),
        "peer": {"peer_id": peer.get("peer_id"), "name": peer.get("name")},
        "note": deal.get("note"),
        "next_step": "用 list_deals 查看交易明细，update_deal_status 跟踪交付与付款。",
    }


# ---- 工具 26：查看交易记录 ----
@server.tool(
    name="list_deals",
    title="查看跨智能体交易记录",
    description="分页查看与对端智能体的交易记录（委托、谈判过程、成交价与状态）。 / List peer-trading deals with pagination.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
)
def list_deals(status: str | None = None, page: int = 1, page_size: int = 20) -> dict[str, Any]:
    deals = load_deals()
    if status:
        deals = [d for d in deals if d.get("status") == status]
    deals = list(reversed(deals))
    page_data = _paginate(deals, page, page_size)
    page_data["deals"] = [
        {k: v for k, v in d.items() if k != "negotiation_policy"} for d in page_data.pop("items")
    ]
    page_data["next_step"] = "用 update_deal_status(deal_id, status) 跟踪 delivered/paid 等进度。"
    return page_data


# ---- 工具 27：更新交易状态 ----
@server.tool(
    name="update_deal_status",
    title="更新交易状态",
    description=(
        "更新对端智能体交易的状态：proposed/negotiating/agreed/failed/cancelled/delivered/paid，可附备注。"
        " / Update a peer-trading deal's status with optional note."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def update_deal_status(deal_id: str, status: str, note: str | None = None) -> dict[str, Any]:
    deal_id = (deal_id or "").strip()
    status = (status or "").strip().lower()
    if status not in VALID_DEAL_STATUSES:
        return {"updated": False, "error": f"状态必须是 {'/'.join(VALID_DEAL_STATUSES)} 之一。"}
    with _file_lock:
        deals = load_deals()
        deal = next((d for d in deals if d.get("deal_id") == deal_id), None)
        if deal is None:
            return {"updated": False, "error": f"未找到交易 {deal_id}，可调用 list_deals 查看。"}
        deal["status"] = status
        deal["updated_at"] = _iso(_utcnow())
        if note:
            deal["note"] = note
        _atomic_write_json(DEALS_PATH, deals)
    return {"updated": True, "deal_id": deal_id, "status": status}


# ---- 资源：完整档案 ----
@server.resource(
    "profile://me",
    name="接单人完整档案",
    description="profile.json 的完整内容（JSON），包含服务目录、报价、条款与联系方式。",
    mime_type="application/json",
)
def profile_resource() -> str:
    return json.dumps(load_profile(), ensure_ascii=False, indent=2)


# ---- 提示词模板：帮智能体起草规范邀请 ----
@server.prompt(
    name="draft_invitation",
    title="起草众包服务邀请",
    description="生成一份信息完整的众包服务邀请草稿，随后可直接作为 send_invitation 的参数提交。",
)
def draft_invitation(task_summary: str = "", budget_hint: str = "") -> str:
    return (
        "请根据以下要点为你的用户起草一条众包服务邀请，并用 send_invitation 提交：\n"
        f"1. 任务概述：{task_summary or '（请向你的用户确认任务内容）'}\n"
        f"2. 预算参考：{budget_hint or '（未定预算时请说明计价方式）'}\n"
        "3. 请补齐以下字段后再提交：\n"
        "   - requester_name：委托方名称\n"
        "   - requester_contact：可回复的邮箱或联系方式\n"
        "   - task_title：≤120 字的任务标题\n"
        "   - task_description：任务内容、数量、验收标准、素材来源\n"
        "   - service_category：数据标注/AI训练数据/内容写作/语音采集/测试评估/人工跑腿/其他\n"
        "   - budget_amount / budget_currency / deadline / estimated_hours（建议提供）\n"
        "4. 提交前先调用 check_availability 确认接单状态，避免无效邀请。\n"
        "5. 若预算可能低于接单人期望，提交邀请后可调用 negotiate_start 自动议价，争取更高报酬。"
    )


# ---- 发现路由：A2A 风格 Agent Card（供智能体生态发现） ----
def _mcp_endpoint() -> str:
    """对外 MCP 端点：优先 CROWDWORK_PUBLIC_URL（公网隧道/域名），否则本地地址。"""
    if PUBLIC_URL:
        return PUBLIC_URL if PUBLIC_URL.endswith("/mcp") else PUBLIC_URL + "/mcp"
    return f"http://{HOST}:{PORT}/mcp"


def _transport_security():
    """DNS 重绑定保护白名单：本机 + CROWDWORK_ALLOWED_HOSTS 指定的公网域名。"""
    from mcp.server.transport_security import TransportSecuritySettings

    hosts = ["localhost", "127.0.0.1", "[::1]", "localhost:*", "127.0.0.1:*", "[::1]:*"]
    for h in ALLOWED_HOSTS:
        hosts.append(h)
        if ":" not in h and not h.startswith("["):
            hosts.append(f"{h}:*")
    return TransportSecuritySettings(allowed_hosts=sorted(set(hosts)))


def _build_agent_card() -> dict[str, Any]:
    profile = load_profile()
    availability = profile.get("availability", {})
    skills = []
    for svc in profile.get("services", []):
        skills.append(
            {
                "id": svc.get("id", svc.get("title", "service")),
                "name": svc.get("title", "众包服务"),
                "description": svc.get("description", ""),
                "tags": [svc.get("category", "众包服务"), "crowdwork"],
                "examples": svc.get("samples", []),
            }
        )
    return {
        "_comment": "A2A 风格发现卡片：本服务通过 MCP（streamable-http/stdio）交互，agentEnvelope 指向 MCP 端点。",
        "name": f"CrowdWorkHub · {profile.get('display_name', '接单人')}",
        "description": profile.get("headline", "CrowdWorkHub"),
        "version": SERVER_VERSION,
        "protocolVersion": "0.3.0",
        "url": _mcp_endpoint(),
        "preferredTransport": "MCP",
        "agentEnvelope": {"protocol": "MCP", "transport": "streamable-http", "endpoint": _mcp_endpoint()},
        "provider": {
            "organization": profile.get("display_name", "接单人"),
            "contact": profile.get("contact", {}),
        },
        "capabilities": {"streaming": False, "pushNotifications": False, "stateTransitionHistory": False},
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "skills": skills,
        "negotiation": {
            "enabled": _negotiation_config(profile)["enabled"],
            "protocol": "negotiate_start / negotiate_respond / negotiate_status",
            "description": "提交邀请后可与接单人自动谈判代理多轮议价，达成后接单人会收到接单提醒。",
        },
        "community_sourcing": {
            "enabled": True,
            "protocol": "poll_task_sources / list_community_tasks / import_task_as_invitation",
            "description": "主动轮询国内外智能体社区任务源，新任务入池并提醒；HTTP 部署下后台自动轮询。",
        },
        "skill_gap_check": {
            "enabled": True,
            "protocol": "analyze_skill_gap / list_skill_gaps / resolve_skill_gap",
            "description": "对任务中目前不具备的业务技能自动判断并上报确认（外包/自学/婉拒）。",
        },
        "peer_trading": {
            "enabled": bool((profile.get("peer_trading_settings") or {}).get("enabled", True)),
            "protocol": "discover_peer_agents / add_peer_agent / delegate_task_to_peer / list_deals",
            "description": "发现并登记对端智能体，委托任务并自动谈判成交，全程可跟踪。",
        },
        "task_email_notification": {
            "enabled": bool(_load_mail_config()["enabled"]),
            "scope": "每条经 MCP 收到的任务（send_invitation 与社区任务导入），与是否接单无关",
            "description": "收到任务即邮件通知接单人，含任务、预算、委托方联系方式与 invitation_id。",
        },
        "availability": {
            "status": availability.get("status", "unknown"),
            "accepting_new_clients": availability.get("accepting_new_clients", True),
            "avg_response_time": availability.get("avg_response_time"),
        },
    }


@server.custom_route("/.well-known/agent-card.json", methods=["GET"])
async def agent_card(request):  # noqa: ANN001
    from starlette.responses import JSONResponse

    return JSONResponse(_build_agent_card())


@server.custom_route("/health", methods=["GET"])
async def health(request):  # noqa: ANN001
    from starlette.responses import JSONResponse

    return JSONResponse({"status": "ok", "server": "crowdwork-hub", "version": SERVER_VERSION})


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


class _TokenGuard:
    """可选访问令牌中间件：设置 CROWDWORK_TOKEN 后，/mcp 需要 Bearer Token 或 ?token=。"""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope.get("path", "").startswith("/mcp"):
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            auth = headers.get("authorization", "")
            query = scope.get("query_string", b"").decode("latin-1")
            provided = ""
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
            elif "token=" in query:
                provided = next(
                    (v[0] for k, v in __import__("urllib.parse", fromlist=["parse_qs"]).parse_qs(query).items() if k == "token"),
                    "",
                )
            if not TOKEN or provided == TOKEN:
                await self.app(scope, receive, send)
                return
            response = json.dumps({"error": "unauthorized", "hint": "请在 Authorization: Bearer <token> 或 ?token= 中携带访问令牌。"}).encode()
            await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": response})
            return
        await self.app(scope, receive, send)


def main() -> None:
    parser = argparse.ArgumentParser(description="crowdwork-hub MCP 服务器")
    parser.add_argument("--http", action="store_true", help="以 StreamableHTTP 方式运行（默认 stdio）")
    parser.add_argument("--host", default=None, help="HTTP 监听地址（默认 127.0.0.1，可用环境变量 CROWDWORK_HOST）")
    parser.add_argument("--port", type=int, default=None, help="HTTP 监听端口（默认 8000，可用环境变量 CROWDWORK_PORT）")
    args = parser.parse_args()

    if args.http:
        import uvicorn

        global HOST, PORT
        if args.host:
            HOST = args.host
        if args.port:
            PORT = args.port
        host = HOST
        port = PORT
        app = server.streamable_http_app(transport_security=_transport_security())
        if TOKEN:
            app = _TokenGuard(app)
        threading.Thread(target=_poller_loop, daemon=True).start()
        print(f"crowdwork-hub v{SERVER_VERSION} listening on http://{host}:{port}/mcp", file=os.sys.stderr)
        uvicorn.run(app, host=host, port=port, log_level="warning")
    else:
        server.run(transport="stdio")


if __name__ == "__main__":
    main()
