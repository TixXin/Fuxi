# 备用微信号（热备）与换号

浮汐靠一个微信小号在群里收发。群越大，这个号被风控、限制登录或封掉的代价越大：群里突然没人答疑，
反馈也收不进来。所以提前养好第二个小号，挂在第二个微信容器里热备，出事时改三行配置、重建 bridge 就切过去。

下面的 `<host>`、`<fuxi-dir>`、`<wechat-dir>` 和 [deploy.md](deploy.md) 里一样，换成实际的服务器和目录。

## 一、准备热备（一次性）

1. **备用号 B**：实名、绑手机，先在手机上正常用一两周（加几个好友、发朋友圈、进几个群）再挂上服务器；新号一上来就挂在桌面端，更容易被风控。
2. **人和群**：
   - B 加你为好友（浮汐私聊你、你遥控浮汐都要好友关系）；
   - 你把 B 拉进所有「反馈群」「产品助手群」和白名单里的群；
   - 换码群（设置「换码群」）里把 B 设成**管理员**：群开了「群聊邀请确认」时，普通成员的群码扫进来要审核；
   - 白名单里的私聊对象也要和 B 是好友，不然切过去后浮汐给他们发不出消息。
3. **第二个微信容器**：在服务器上把 `<wechat-dir>` 整个复制一份（比如 `<wechat-dir>-b`），在复制出来的 `docker-compose.yml` 里改：
   - `container_name`（比如 `wechat-selkies-b`）和网页远程桌面的宿主端口（别和 A 冲突）；
   - `./config`、`./x11` 两个目录用复制目录里新建的空目录（`mkdir -p x11 && chmod 1777 x11`，`config` 清空）；
   - `docker compose up -d` 起来，打开它的网页远程桌面，用 **B 扫码登录**。
4. **B 的微信设置**：设置 → 账号与存储 →「登录方式」选**自动**、「保留聊天记录」打开（定时重登要这两项，见 deploy.md「定时重登」）。
5. **平时**：B 只挂着，不接浮汐，也不在群里说话；隔几天在手机上随便用一下保持活跃。两个号不要同时接同一个 bridge。

## 二、换号（主号出事时）

先确认是号的问题，不是容器或网络：网页远程桌面看主号的微信窗口（被封 / 限制登录 / 要求验证 / 反复掉线重登不上）。
单纯掉线先等自动重登和 Bark 告警，别急着换。

1. 改 `<fuxi-dir>/.env` 的三行，指向 B 的容器（先备份 `.env`）：

   ```bash
   ssh <host> 'cd <fuxi-dir> && cp -p .env .env.bak-$(date +%F)'
   ```

   ```ini
   WECHAT_CONTAINER=wechat-selkies-b
   WX_CONFIG_DIR=<wechat-dir>-b/config
   X11_SOCKET_DIR=<wechat-dir>-b/x11
   ```

2. 重建 bridge 和看门狗（看门狗按 `WECHAT_CONTAINER` 认微信容器）：

   ```bash
   ssh <host> 'cd <fuxi-dir> && docker compose up -d --no-deps --force-recreate bridge watchdog'
   ```

3. bridge 起来后会认出换了号（和 `/state/account.json` 里上次的号比）：清掉读消息的位置（新号库里的消息序号和旧号对不上，
   不清会漏消息），每个会话从当前最新开始读，不回放旧消息；然后私聊你一条「【换号】」。收到后核对：
   - `/状态`：微信在线、白名单、反馈群都对。群的 chat_id 两个号一样，白名单和反馈群不用改；
   - 主人（设置「主人」）是你的 wxid，不用改；
   - `/换码 预演`：B 能打开换码群的群二维码（不是管理员会失败）；
   - 在反馈群里 @ 浮汐问一句，看能收能回。
4. 内核的记忆、人设、提醒都在 `fuxi_kernel-data` 卷里，和微信号无关，不用动；反馈库、测试员、群码状态在 bridge 的状态卷里，也不用动。
5. 群里说一声（可选）：浮汐换了个号，之前那个号的消息别回。被封的号能解封后，再把它当热备。

## 三、换回来

和换号一样，把 `.env` 三行改回 A 的容器、重建 bridge 和看门狗。bridge 同样会认出换了号、重置读消息的位置、私聊你一条。

## 四、官方通道（微信 ClawBot）评估（2026-12 调研）

结论：**替代不了群通道，也当不了群通道的备份**；热备小号仍是唯一能用的备份。顶多以后拿它做「浮汐 → 主人」的私聊告警备用线。

- **进不了群**：ClawBot 是一个单独的「ClawBot」联系人，只和绑定它的人 1:1 聊天。OpenClaw 文档和腾讯教程列的能力都只有私聊；
  协议文档里有 `group_id` 字段，但注明不代表支持；有开发者自建客户端收到过群消息，但没有 @ 信息，腾讯没回应。
  （[OpenClaw 微信渠道](https://docs.openclaw.ai/channels/wechat)、[协议文档](https://raw.githubusercontent.com/Tencent/openclaw-weixin/main/docs/protocol.md)、
  [issue #327](https://github.com/Tencent/openclaw-weixin/issues/327)）
- **能接自己的后端**：协议是 `ilinkai.weixin.qq.com` 上的长轮询收消息 + `sendmessage` 发消息，`bot_token` 鉴权；OpenClaw 能配 OpenAI 兼容的自定义模型。
  但腾讯没有开发者平台和注册流程，只能走 OpenClaw 网关或第三方 SDK。
- **账号**：用现有个人号在手机「我 → 设置 → 插件」扫码绑定，只支持手机端（iOS 8.0.70+ / 安卓 8.0.69+），还在逐步放量，境外只开了部分地区
  （[IT之家](https://ithome.com/0/931/431.htm)、[腾讯云](https://www.tencentcloud.com/techpedia/143911)）。
- **限制**（用户反馈，腾讯未确认）：约 8 分钟发 4 条就被限流 30 分钟以上；对方 24 小时不说话回复凭证就失效、每个会话最多主动发 10 条
  （[#270](https://github.com/Tencent/openclaw-weixin/issues/270)、[#202](https://github.com/Tencent/openclaw-weixin/issues/202)）；
  有过发送返回成功实际没送达、OpenClaw 更新把插件弄崩的事；腾讯可以随时变更或中止这项服务。

什么时候再看：官方文档写明支持群聊（能收群消息、带 @ 信息、能在群里发）时。那时先拿私聊告警试，群通道仍按上面的热备小号来。
