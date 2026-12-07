#!/bin/bash
# 给 Mac 上的自动驾驶隔离用户 fuxiauto 配一条到 winrel 低权限账号 fuxiauto-ci 的 SSH，让 pnpm heavy 能把检查转过去。
# 用你自己的账号跑（里面会 sudo -u fuxiauto，要输一次密码）：
#   bash scripts/autopilot/setup-winrel-auto.sh            # 按你自己 ~/.ssh/config 里的 winrel 取地址
#   bash scripts/autopilot/setup-winrel-auto.sh myhost     # 换一个 SSH 别名
# 跑完把打印的公钥交给 winrel 上的 setup-winrel-auto.ps1。可以重复跑：已有的钥匙和配置不会重写。
set -euo pipefail
U=fuxiauto
SRC=${1:-winrel}
H=$(dscl . -read "/Users/$U" NFSHomeDirectory | awk '{print $2}')
HN=$(ssh -G "$SRC" | awk '$1=="hostname"{print $2}')
PORT=$(ssh -G "$SRC" | awk '$1=="port"{print $2}')
HKA=$(ssh -G "$SRC" | awk '$1=="hostkeyalias"{print $2}')

sudo -u "$U" mkdir -p "$H/.ssh" "$H/.config/fuyu-heavy"
sudo -u "$U" chmod 700 "$H/.ssh"
if ! sudo -u "$U" test -f "$H/.ssh/winrel_auto"; then
  sudo -u "$U" ssh-keygen -q -t ed25519 -N '' -C fuxiauto-ci -f "$H/.ssh/winrel_auto"
fi
if ! sudo -u "$U" grep -q '^Host winrel-auto$' "$H/.ssh/config" 2>/dev/null; then
  {
    echo "Host winrel-auto"
    echo "  HostName $HN"
    echo "  Port $PORT"
    [ -n "$HKA" ] && echo "  HostKeyAlias $HKA"
    echo "  User fuxiauto-ci"
    echo "  IdentityFile ~/.ssh/winrel_auto"
    echo "  IdentitiesOnly yes"
  } | sudo -u "$U" tee -a "$H/.ssh/config" >/dev/null
  sudo -u "$U" chmod 600 "$H/.ssh/config"
fi
# 主机指纹照抄你自己已经信任的那条，不让 fuxiauto 第一次连接时盲信
KEY=${HKA:-$HN}
ssh-keygen -F "$KEY" -f "$HOME/.ssh/known_hosts" | grep -v '^#' | sudo -u "$U" tee -a "$H/.ssh/known_hosts" >/dev/null
printf '{"host":"winrel-auto","root":"C:/fuyu-runner-auto","worktrees":2,"fallback":"local"}\n' \
  | sudo -u "$U" tee "$H/.config/fuyu-heavy/remote.json" >/dev/null

echo
echo "1) 把这行公钥交给 winrel 上的 setup-winrel-auto.ps1 -PublicKey \"...\"："
sudo -u "$U" cat "$H/.ssh/winrel_auto.pub"
echo
echo "2) winrel 配好后，试连并给这个账号装 Rust："
echo "   sudo -u $U ssh winrel-auto 'where.exe git node pnpm'"
echo "   sudo -u $U ssh winrel-auto 'irm https://win.rustup.rs/x86_64 -OutFile \$env:TEMP\\rustup-init.exe; & \$env:TEMP\\rustup-init.exe -y --profile minimal'"
echo "3) 都通了以后打开开关：微信里 /设置 自动驾驶检查走winrel 开"
