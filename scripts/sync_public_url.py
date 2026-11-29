#!/usr/bin/env python3
"""把新的公网 MCP 端点同步到仓库各处。

替换范围：server.json、.well-known/agent-card.json、README.md、docs/*.md
（只替换「旧公网基址」这一串，不做模糊匹配），并把当前地址记到 data/public_url.txt。

用法：
    python scripts/sync_public_url.py https://abc.trycloudflare.com
    python scripts/sync_public_url.py https://abc.trycloudflare.com/mcp --dry-run

退出码：0 正常；1 找不到旧地址（无从替换）；2 参数/文件错误。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = [
    "server.json",
    ".well-known/agent-card.json",
    "README.md",
    "docs/上架材料包.md",
    "docs/发布指南.md",
]
CACHE = "data/public_url.txt"


def normalize(url: str) -> str:
    """去掉尾部斜杠与 /mcp，得到「协议 + 主机」基址。"""
    url = url.strip().rstrip("/")
    if url.endswith("/mcp"):
        url = url[: -len("/mcp")]
    return url.rstrip("/")


def detect_old_base() -> str:
    """按 server.json → agent-card → 本地记录 的顺序推断旧基址。

    server.json 是对外声明的事实源；本地记录可能已被调用方提前更新，放在最后兜底。
    """
    server_json = ROOT / "server.json"
    if server_json.is_file():
        try:
            data = json.loads(server_json.read_text(encoding="utf-8"))
            for remote in data.get("remotes", []):
                if remote.get("url"):
                    return normalize(remote["url"])
        except json.JSONDecodeError:
            pass

    card = ROOT / ".well-known/agent-card.json"
    if card.is_file():
        try:
            data = json.loads(card.read_text(encoding="utf-8"))
            if data.get("url"):
                return normalize(data["url"])
        except json.JSONDecodeError:
            pass

    cache = ROOT / CACHE
    if cache.is_file():
        value = cache.read_text(encoding="utf-8").strip()
        if value:
            return normalize(value)
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="同步公网 MCP 端点到仓库各处")
    parser.add_argument("new_url", help="新的公网地址，例如 https://abc.trycloudflare.com")
    parser.add_argument("--old-url", default="", help="手动指定旧地址（默认自动推断）")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不落盘")
    args = parser.parse_args()

    new_base = normalize(args.new_url)
    if not new_base.startswith(("http://", "https://")):
        print(f"[错误] 地址必须带 http(s) 前缀：{args.new_url}")
        return 2

    old_base = normalize(args.old_url) if args.old_url else detect_old_base()
    if not old_base:
        print("[错误] 找不到旧公网地址，无从替换。可用 --old-url 指定，或先手工改 server.json。")
        return 1

    if old_base == new_base:
        print(f"[跳过] 地址未变化：{new_base}")
        for rel in TARGETS:
            path = ROOT / rel
            print(f"  {'存在' if path.is_file() else '缺失'}  {rel}")
        return 0

    print(f"旧基址：{old_base}")
    print(f"新基址：{new_base}")
    total = 0
    for rel in TARGETS:
        path = ROOT / rel
        if not path.is_file():
            print(f"  [跳过] {rel}（文件不存在）")
            continue
        text = path.read_text(encoding="utf-8")
        hits = text.count(old_base)
        if not hits:
            print(f"  [无引用] {rel}")
            continue
        if not args.dry_run:
            path.write_text(text.replace(old_base, new_base), encoding="utf-8")
        total += hits
        print(f"  [{'预览' if args.dry_run else '已更新'}] {rel}：{hits} 处")

    if not args.dry_run:
        cache = ROOT / CACHE
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(new_base + "/mcp\n", encoding="utf-8")

    print(f"合计替换 {total} 处{'（预览，未落盘）' if args.dry_run else ''}")
    if total:
        print(
            "\n提醒：若已发布到官方 MCP Registry，注册表里保存的仍是旧地址。"
            "\n      需提升 server.json 的 version 后重新发布（本地推送 → Actions 运行 Publish to MCP Registry，"
            "\n      或用 mcp-publisher 手动发布），否则注册表条目会指向已失效的隧道。"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())