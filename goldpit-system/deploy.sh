#!/bin/zsh
# 黄金坑观测台 · 纯前端独立版部署脚本（脱敏版）
# 仓库内不含任何服务器地址、账号或密码——全部从环境变量读取。
#
# 用法（在本地终端）：
#   export GP_SERVER="ubuntu@你的服务器IP"
#   export GP_PASSWORD="你的SSH密码"
#   ./deploy.sh
# 说明：本脚本仅用于把 index.html 部署到你自己的服务器；克隆后若用其他托管方式（静态托管/GitHub Pages 等），
#       直接上传 index.html 即可，无需运行本脚本。

set -e
DIR="$(cd "$(dirname "$0")" && pwd)"

# 凭据从环境变量读取，绝不硬编码在仓库中
SRV="${GP_SERVER:-}"
PW="${GP_PASSWORD:-}"
if [ -z "$SRV" ] || [ -z "$PW" ]; then
  echo "缺少部署凭据，请先设置环境变量："
  echo "  export GP_SERVER='ubuntu@你的服务器IP'"
  echo "  export GP_PASSWORD='你的SSH密码'"
  echo "  ./deploy.sh"
  exit 1
fi

expect -c "
set timeout 120
spawn scp -o StrictHostKeyChecking=no -o PubkeyAuthentication=no $DIR/index.html $SRV:/tmp/gp_new_index.html
expect {
    -re \"(yes/no)\" { send \"yes\r\"; exp_continue }
    \"password:\" { send \"$PW\r\" }
    timeout { puts \"SCP_TIMEOUT\"; exit 1 }
}
expect eof"

expect -c "
set timeout 120
spawn ssh -o StrictHostKeyChecking=no -o PubkeyAuthentication=no $SRV \"echo \$PW | sudo -S bash -c 'cp /tmp/gp_new_index.html /data/goldpit/index.html && systemctl restart goldpit.service && sleep 2 && systemctl is-active goldpit.service'\"
expect {
    -re \"(yes/no)\" { send \"yes\r\"; exp_continue }
    \"password:\" { send \"$PW\r\" }
    timeout { puts \"TIMEOUT\"; exit 1 }
}
expect eof"

echo "== 本地 MD5 =="
md5 -q "$DIR/index.html"
echo "== 部署完成，请到你的服务器核对线上文件 =="
