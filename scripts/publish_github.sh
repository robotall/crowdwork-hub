#!/usr/bin/env bash
# 用法：bash scripts/publish_github.sh <你的GitHub用户名> [公网域名]
# 作用：替换占位符 → 配置 git 身份 → 本地提交（推送需你用自己的账号执行）
set -euo pipefail
USERNAME="${1:?用法: bash scripts/publish_github.sh <你的GitHub用户名> [公网域名]}"
PUBLIC_DOMAIN="${2:-}"
cd "$(dirname "$0")/.."

sed -i "s/YOUR-GITHUB-USERNAME/${USERNAME}/g" server.json .well-known/agent-card.json
if [ -n "$PUBLIC_DOMAIN" ]; then
  sed -i "s/YOUR-PUBLIC-DOMAIN/${PUBLIC_DOMAIN}/g" server.json .well-known/agent-card.json
fi
sed -i "s/<你的名字>/${USERNAME}/" LICENSE

git config user.name "$USERNAME"
git config user.email "${USERNAME}@users.noreply.github.com"
git add -A
git commit -m "CrowdWorkHub v1.3.1: MCP crowdsourcing intake hub (negotiation engine, community task sourcing, skill-gap alerts, peer-agent trading, errand service, out-of-catalog email alerts)"

echo ""
echo "✅ 本地提交完成。下一步（用你自己的账号）："
echo "  1) 浏览器打开 github.com/new，仓库名 crowdwork-hub，选 Public，不要勾选任何初始化文件，创建"
echo "  2) 在本目录执行："
echo "     git remote add origin https://github.com/${USERNAME}/crowdwork-hub.git"
echo "     git push -u origin main"
echo "     用户名填 ${USERNAME}；密码粘贴你的 Token（输入时不显示是正常的）"
echo "  3) 推送成功后回来告诉我，我继续做 MCP Registry 与目录站提交"
