#!/usr/bin/env bash
# 反馈自动驾驶的隔离用户（一次性，sudo 跑）：sudo scripts/autopilot/setup-user.sh
#
# 建一个隐藏的普通用户 fuxiauto，主组是它自己的 fuxiauto 组（不在 staff 里，读不了 /Users/<你>，
# 碰不到 ~/.tauri 签名私钥、~/.ssh、gh 登录态和各项目的 .env）。agy 写代码、跑测试都在这个用户下；
# 推分支、开 PR 由你的用户做。另外：
#   - /etc/sudoers.d/fuxi-autopilot：你的用户可以免密 `sudo -u fuxiauto`（只能降权到它，不能升权）；
#   - /Users/Shared/fuxi-autopilot/in（你写、它读）和 work（它写、你读）；
#   - 给它装 agy（拷你的二进制）和 rustup，node / pnpm / git 用系统和 Homebrew 的。
# 跑完按最后的提示登录一次 agy。
set -euo pipefail

AUTO="${AUTOPILOT_USER:-fuxiauto}"
OWNER="${SUDO_USER:-}"
SHARED="/Users/Shared/fuxi-autopilot"

[ "$(id -u)" = 0 ] || { echo "要用 sudo 跑"; exit 1; }
[ -n "${OWNER}" ] && [ "${OWNER}" != root ] || { echo "用你自己的账号 sudo 跑（要知道主用户是谁）"; exit 1; }
cd /
OWNER_HOME=$(dscl . -read "/Users/${OWNER}" NFSHomeDirectory | awk '{print $2}')

free_id() {
  local kind="$1" key="$2" id=601
  while dscl . -list "/${kind}" "${key}" | awk '{print $2}' | grep -qx "${id}"; do id=$((id + 1)); done
  echo "${id}"
}

if ! dscl . -read "/Groups/${AUTO}" >/dev/null 2>&1; then
  gid=$(free_id Groups PrimaryGroupID)
  dscl . -create "/Groups/${AUTO}"
  dscl . -create "/Groups/${AUTO}" PrimaryGroupID "${gid}"
  dscl . -create "/Groups/${AUTO}" RealName "Fuxi Autopilot"
  echo "建了组 ${AUTO}（${gid}）"
fi
gid=$(dscl . -read "/Groups/${AUTO}" PrimaryGroupID | awk '{print $2}')

if ! id "${AUTO}" >/dev/null 2>&1; then
  uid=$(free_id Users UniqueID)
  dscl . -create "/Users/${AUTO}"
  dscl . -create "/Users/${AUTO}" UniqueID "${uid}"
  dscl . -create "/Users/${AUTO}" PrimaryGroupID "${gid}"
  dscl . -create "/Users/${AUTO}" RealName "Fuxi Autopilot"
  dscl . -create "/Users/${AUTO}" UserShell /bin/zsh
  dscl . -create "/Users/${AUTO}" NFSHomeDirectory "/Users/${AUTO}"
  dscl . -create "/Users/${AUTO}" IsHidden 1
  dscl . -passwd "/Users/${AUTO}" "$(openssl rand -base64 30)"
  mkdir -p "/Users/${AUTO}"
  chown "${AUTO}:${AUTO}" "/Users/${AUTO}"
  chmod 700 "/Users/${AUTO}"
  echo "建了用户 ${AUTO}（${uid}），密码随机、不用记：只通过 sudo -u 使用"
fi
dscl . -delete /Groups/staff GroupMembership "${AUTO}" 2>/dev/null || true
if id -Gn "${AUTO}" | tr ' ' '\n' | grep -qx staff; then
  echo "⚠️ ${AUTO} 还在 staff 组里，停下检查"; exit 1
fi

echo "${OWNER} ALL=(${AUTO}) NOPASSWD: ALL" > /etc/sudoers.d/fuxi-autopilot
chmod 440 /etc/sudoers.d/fuxi-autopilot
visudo -cf /etc/sudoers.d/fuxi-autopilot >/dev/null || { rm -f /etc/sudoers.d/fuxi-autopilot; echo "sudoers 校验失败"; exit 1; }

mkdir -p "${SHARED}/in" "${SHARED}/work/wt" "${SHARED}/work/out"
chown "${OWNER}" "${SHARED}" "${SHARED}/in"
chmod 755 "${SHARED}" "${SHARED}/in"
chown -R "${AUTO}:${AUTO}" "${SHARED}/work"
chmod 755 "${SHARED}/work" "${SHARED}/work/wt" "${SHARED}/work/out"

as_auto() { sudo -u "${AUTO}" -H env HOME="/Users/${AUTO}" PATH="/Users/${AUTO}/.local/bin:/Users/${AUTO}/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" "$@"; }
as_auto mkdir -p "/Users/${AUTO}/.local/bin"
if [ -x "${OWNER_HOME}/.local/bin/agy" ]; then
  install -o "${AUTO}" -g "${AUTO}" -m 755 "${OWNER_HOME}/.local/bin/agy" "/Users/${AUTO}/.local/bin/agy"
  echo "装了 agy（$(as_auto agy --version 2>/dev/null || echo ?)）"
fi
if [ ! -x "/Users/${AUTO}/.cargo/bin/cargo" ]; then
  as_auto sh -c 'curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --no-modify-path' >/dev/null
  echo "装了 rustup"
fi
as_auto sh -c 'printf "%s\n" "export PATH=\"\$HOME/.local/bin:\$HOME/.cargo/bin:/opt/homebrew/bin:\$PATH\"" > "$HOME/.zprofile"'
K="/Users/${AUTO}/Library/Keychains/autopilot.keychain-db"
P="/Users/${AUTO}/.keychain-pass"
OLD="/Users/${AUTO}/Library/Keychains/login.keychain-db"
as_auto sh -c '
  set -e
  cd /tmp
  mkdir -p "$HOME/Library/Keychains"
  K="$HOME/Library/Keychains/autopilot.keychain-db"
  P="$HOME/.keychain-pass"
  OLD="$HOME/Library/Keychains/login.keychain-db"
  if [ ! -s "$P" ] || [ ! -f "$K" ]; then
    rm -f "$K"
    umask 077
    openssl rand -hex 24 > "$P"
    PASS=$(cat "$P")
    security create-keychain -p "$PASS" "$K"
    security delete-keychain "$OLD" 2>/dev/null || true
  else
    PASS=$(cat "$P")
  fi
  security set-keychain-settings "$K"
  security default-keychain -d user -s "$K"
  security list-keychains -d user -s "$K" /Library/Keychains/System.keychain
  security unlock-keychain -p "$PASS" "$K"
'
as_auto git config --global user.name "Fuxi Autopilot"
as_auto git config --global user.email "autopilot@fuxi.invalid"

echo
echo "检查：$(sudo -u "${AUTO}" ls "${OWNER_HOME}" >/dev/null 2>&1 && echo "❌ ${AUTO} 能读 ${OWNER_HOME}" || echo "✅ ${AUTO} 读不了 ${OWNER_HOME}")"
echo
echo "还差一步：用 ${AUTO} 登录一次 agy（和你同一个 Google 账号，额度共用）："
echo "  sudo -u ${AUTO} -i agy"
echo "登录后退出，再跑：python3 scripts/autopilot/fuxi-autopilot.py status"
