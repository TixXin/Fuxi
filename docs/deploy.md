# 部署与运维

本文用占位符代替真实环境，**服务器地址、目录、口令都不写进仓库**：

| 占位符 | 含义 |
|---|---|
| `<host>` | 服务器的 ssh 别名 |
| `<wechat-dir>` | wechat-selkies 的 compose 目录 |
| `<fuxi-dir>` | 浮汐的部署目录（放 `compose.yaml` 和 `.env`） |

架构见 [README](../README.md)，对外接口见 [api.md](api.md)。

## 一、组成

| 容器 | 镜像 | 作用 | 与其他容器的关系 |
|---|---|---|---|
| `wechat-selkies` | `nickrunning/wechat-selkies` | 虚拟桌面 + 官方 Linux 微信 + 网页远程桌面 | 独立 compose，浮汐只给它加了一个挂载 |
| `fuxi-kernel` | `fuxi-kernel`（本仓库 `kernel/`） | 对话、记忆、人设、调模型 | 数据在卷 `fuxi_kernel-data` |
| `fuxi-bridge` | `fuxi-bridge`（本仓库 `bridge/`） | 读库收消息、操作窗口发消息、对外 API | 共用**内核的网络**、**微信的 pid 命名空间**，只读挂载微信数据，共享 X socket |
| `fuxi-watchdog` | `fuxi-watchdog`（本仓库 `watchdog/`） | 每分钟查健康并推送告警；微信或内核容器重建后自动重建 bridge | 宿主网络 + docker.sock |

```
wechat-selkies ──pid 命名空间──┐
               ──config/（只读）─┼──> fuxi-bridge ──回环──> fuxi-kernel ──> DeepSeek
               ──X socket 目录───┘          └── 宿主 127.0.0.1:8790（对外发送 API）
```

## 二、首次部署

### 0. 前提

- 服务器上 wechat-selkies 已在运行，并用**小号**扫码登录（主号有封号风险）。
- 本机装有 Docker（用来构建 `linux/amd64` 镜像），能 `ssh <host>`。
- 一个 DeepSeek API key。

### 1. 给 wechat-selkies 加共享 X socket

bridge 要连上微信所在的虚拟屏幕。在 `<wechat-dir>/docker-compose.yml` 的 `volumes` 里加一行：

```yaml
    volumes:
      - ./config:/config
      - ./x11:/tmp/.X11-unix      # 新增
```

```bash
ssh <host> 'cd <wechat-dir> && cp -p docker-compose.yml docker-compose.yml.bak && mkdir -p x11 && chmod 1777 x11 && docker compose up -d'
```

重建后微信会显示「需在手机上完成登录」，**在小号手机上点确认**。
确认 `<wechat-dir>/x11/X1` 出现即可。

### 2. 准备 `.env`

```bash
ssh <host> 'mkdir -p <fuxi-dir> && chmod 700 <fuxi-dir>'
scp deploy/.env.example <host>:<fuxi-dir>/.env
ssh <host> 'chmod 600 <fuxi-dir>/.env'
```

在服务器上编辑 `<fuxi-dir>/.env`：

| 键 | 填什么 |
|---|---|
| `WECHAT_CONTAINER` | 微信容器名，默认 `wechat-selkies` |
| `WX_CONFIG_DIR` | `<wechat-dir>/config` 的绝对路径 |
| `X11_SOCKET_DIR` | `<wechat-dir>/x11` 的绝对路径 |
| `FUXI_KERNEL_TOKEN` | `openssl rand -hex 16` 生成 |
| `FUXI_API_TOKEN` | `openssl rand -hex 24` 生成；留空则不开对外 API |
| `FUXI_API_PORT` | 对外 API 在宿主回环上的端口，默认 8790，先确认没被占用 |
| `DEEPSEEK_API_KEY` | 模型 key |
| `KUMA_PUSH_URL` | 告警用的 Uptime Kuma Push 地址，见「告警」；留空只写日志 |
| `FUXI_GITHUB_QR_TOKEN` | 每周换浮屿群二维码用，见 [group-qr.md](group-qr.md)；主人在微信里回「合并」合并浮屿 PR 也用它。留空则都不做 |

`.env` 只放部署相关的配置。**行为设置**（看图、语音转文字、主动搭话、主人、bot 名字、静默时段、限速、
回复自己、合并等待、表情包）在桥接状态卷的 `settings.json` 里，改了立即生效、不用重建容器：

- 文件传输助手发 `/设置` 查看全部，`/设置 看图` 看说明和可选值，`/设置 看图 只看私聊` 修改；
  `/设置 主人 名字` 可以直接写备注/昵称。
- 对外 API：`GET /settings` 列出（含类型、默认值、说明，管理台照此生成表单），`POST /settings {"vision": "private"}` 修改。
- 表情包开关属于内核配置，`/设置` 只是转发给内核，桥接不另存。
- 白名单在 `allow.txt`，用 `/允许` `/禁止` 改；第一次启动只放行文件传输助手。
- 旧版放在 `.env` 的 `FUXI_CARE`、`FUXI_VISION`、`FUXI_OWNER_WXIDS` 等只在第一次生成 `settings.json` 时搬过去一次，之后不再起作用。

内核默认不保留聊天原文（`log.traceRaw=false`）；排障需要时在 `.env` 加 `FUXI_KERNEL_TRACE_RAW=1`
并 `up -d kernel`，用完删掉。

口令可以直接在服务器上生成写入，不经过本机：

```bash
ssh <host> 'cd <fuxi-dir> && sed -i "s/^FUXI_KERNEL_TOKEN=.*/FUXI_KERNEL_TOKEN=$(openssl rand -hex 16)/; s/^FUXI_API_TOKEN=.*/FUXI_API_TOKEN=$(openssl rand -hex 24)/" .env'
```

### 3. 构建并部署

```bash
FUXI_HOST=<host> FUXI_DIR=<fuxi-dir> scripts/deploy.sh
```

脚本做的事：本机构建三个镜像 → `docker save | ssh docker load` 传过去 → 上传 `compose.yaml` →
`docker compose up -d` → 等桥接扫完密钥，打印状态。正常输出最后几行类似：

```
fuxi-bridge   Up 40 seconds
fuxi-watchdog Up 41 seconds
fuxi-kernel   Up 41 seconds (healthy)
... 解出密钥 19 / 19 个库
... 白名单已同步到内核（1 个会话）
... 开始监听全部会话
```

### 4. 自测

先临时打开「文件传输助手里自己发的也回复」：在文件传输助手发 `/设置 回复自己 开`。

用手机往文件传输助手发一句话，几秒内应收到 bot 回复。也可以从服务器上直接触发：

```bash
ssh <host> 'docker exec fuxi-bridge python -m fuxi_bridge.cli send --chat 文件传输助手 --text 你好'
```

测完发 `/设置 回复自己 关`。

### 5. 内核设置（可选）

人设、群聊策略（是否必须 @）、主人等在卷 `fuxi_kernel-data` 的 `config.json`，**改完自动生效**：

```bash
ssh <host> 'docker cp fuxi-kernel:/app/data/config.json /tmp/k.json'   # 取出，编辑 /tmp/k.json
ssh <host> 'docker cp /tmp/k.json fuxi-kernel:/app/data/config.json && rm /tmp/k.json'   # 放回，自动生效
```

`gateway.wechat.inboundToken`、`server.host/port`、`wechat.whitelistOnly`、`care.whitelist` 由浮汐管理，
手改会被覆盖。模型 key 只走环境变量，不写进这个文件。

## 三、日常运维

以下命令都在 `ssh <host>` 后、`cd <fuxi-dir>` 里执行。`$T` 表示：

```bash
T=$(grep ^FUXI_API_TOKEN= .env | cut -d= -f2)
```

### 状态与日志

```bash
docker ps --filter name=fuxi
docker logs --tail 50 fuxi-bridge        # 收发、白名单、熔断
docker logs --tail 50 fuxi-kernel        # 对话、模型用量
curl -s -H "Authorization: Bearer $T" 127.0.0.1:8790/healthz
```

`healthz` 的 `healthy` 为 false 时，`problems` 列出原因：已熔断、微信待登录/窗口不在、
有库解不出密钥、轮询停滞超过 2 分钟、内核心跳超过 90 秒、10 分钟内有放弃发送。
`halted` 非空表示**已熔断**，见下文。

### 告警

watchdog 每分钟读一次 `healthz`，推送到 Uptime Kuma 的 Push 监控，再由 Kuma 发 Bark 等通知：

1. Kuma 里新建监控，类型选 **Push**，心跳间隔 60 秒，挂上通知；
2. 复制它给的地址，**去掉** `?status=up&msg=OK&ping=`，写进 `.env` 的 `KUMA_PUSH_URL`；
3. `docker compose up -d watchdog`。

连续 3 次不健康才报 down（避开重启、扫描密钥的空窗），熔断立即报。watchdog 没有推送（宿主宕机、
watchdog 自己挂了）时，Kuma 按超时报警。

Kuma 发的通知标题是「Monitor Down · No heartbeat」，看不出要做什么，也只发一次。所以 `.env` 里填了
`BARK_URL`（Bark 地址加设备 key）时，watchdog 还会**直接推 Bark**：

- 标题写清要做什么，比如「微信掉线了，需要扫码登录」「浮汐已熔断，停止了一切发送」，正文是 healthz 的原因；
- 用**时效性通知**，能穿透睡眠/专注模式（iOS 上要在 Bark 的通知设置里允许「时效性通知」）；
- 没恢复就每 `BARK_REPEAT_MINUTES`（默认 120）分钟再提醒一次，问题换了类型立即再推，恢复时推一条「浮汐恢复正常」；
- `BARK_CLICK_URL` 填微信网页端地址，点通知就能直接去扫码。

改完 `.env` 后 `docker compose up -d watchdog`。Kuma 那条通知可以留着，作为 watchdog 自己挂掉时的兜底。

### 异常补回

微信掉线超过 1 分钟又登回来，或者人工解除熔断（`POST /resume`、`/恢复`）之后，桥接等 30 秒让微信把消息同步完，
再把这段时间（往前多看 5 分钟，最多 12 小时）里没回的消息补处理一遍，日志 `异常补回`。规则和重启补回一样：
私聊补 bot 最后一条之后的；群里只补被 @、回复她、产品助手群里的提问和反馈，主人说过话就当已经回了
（主人 @ 她不算）。掉线期间收到、同步下来被正常轮询当过期跳过的消息一定没回过：浮汐在补回之前往群里发了别的（欢迎新人、更新公告）也照补，只有主人在它后面说过话才算有人回了。暂停、静默时段或密钥还没扫好时先留着，之后再补。群反馈不用等补回：掉线期间的消息同步下来后，
正常轮询就会收集和整理。

### 夜间下线

设置「夜间下线」填时段（如 `02:00-06:00`，可以跨午夜；空 = 不下线）后，每天时段开始时桥接在微信里退出登录
（和定时重登同一条界面路径、同样要求登录方式「自动」），时段结束时点「进入微信」登回来、重扫密钥，再按「异常补回」
把这段时间没回的消息补上。时段里：

- 每晚只退一次；有人手动登回来就不再退，退失败 10 分钟后再试，最多 3 次；
- 不自动重登、不定时重登；微信不在线和因此发不出去的消息都不算问题，看门狗不告警；
- 提醒、定时发送等到点要发的消息会发不出去，别排在这段时间；
- 发版公告（`POST /announce`）不会丢：先排队，登回来稳定 1 分钟后自动发到群（见 [api.md](api.md)）。

**退出几个小时后，微信多半不让自己登回来。** 2026-11-30 打开 `02:00-06:00` 后，连续 8 个早上（11-30 到 12-07）
06:00 点「进入微信」都没登上：要么要在手机上确认，要么直接出二维码。都是有人扫码或在手机上确认后才登上（08:32 到 14:09 之间），
所以每天早上多离线 2.5～8 小时，群里的 @ 没人回。定时重登走的是同一条界面路径，只隔 5 秒，就一直能自己登回来。
看来「登录方式：自动」只管刚退出不久的那次登录，退出几个小时后就不算数了。桥接替不了手机那一步，所以：

- 时段结束 5 分钟后微信还没登上（不管是「进入微信」后在等手机确认、要扫码，还是窗口没了），桥接就**清空「夜间下线」这一项**，
  从当晚起不再退出登录，日志里记「已关掉夜间下线（原来 …）」；
- 微信登上后私聊主人一条（按「主人通知时段」发），写明多离线了多久，以及怎么重新打开：`/设置 夜间下线 02:00-06:00`；
- 只算桥接自己退出的那一晚：时段开始前就掉线了，或者主人在时段里改过这一项，都不动设置；
- 这期间照常交给自动重登推手机确认，看门狗 3 分钟后推 Bark（「微信掉线了，请在手机上确认登录」或「需要扫码登录」）。

状态记在 `/state/night_offline.json`，桥接夜里重启也接得上。

### 定时重登

设置「定时重登」打开后，桥接每隔「定时重登间隔」小时（默认 `3-5`，每次随机）在微信里退出登录，
等 5 秒再点「进入微信」登回来：≡ → 设置 → 账号与存储 → 退出登录 → 确定。这个界面任务排在发送队列里，
和发消息串行，前后大约 20 秒收不到也发不了消息。登回来后会自动重扫数据库密钥。

只有微信设置里「登录方式」是**自动**（进入微信不用手机确认），并且「保留聊天记录」开着时才会退出；
否则什么都不点，日志里记「定时重登没做成：…」。退出后如果要扫码或手机确认，就交给自动重登和上面的 Bark 告警。
暂停、熔断或微信本来就不在线时，往后推 10 分钟。手动试一次：

```bash
curl -s -X POST -H "Authorization: Bearer $T" 127.0.0.1:8790/relogin/cycle
```

### 白名单（改完即时生效，不用重启）

bot 只回复白名单里的会话。空名单 = 谁都不回，`*` = 全部放行。

**放宽范围**不用改名单：管理台「设置 → 回复 → 回复范围」或遥控 `/设置 回复范围 名单 + 全部私聊`，可选
只回名单里的（默认）/ 名单 + 全部私聊 / 名单 + 全部群 / 全部私聊和群。群里仍按人设的群聊策略（默认被 @ 才回）。
「不回的会话」（群名、备注或 chat_id）任何范围下都不回，优先于白名单。放宽后内核的 `whitelistOnly` 自动关掉，
由桥接按范围把关；改回「只回名单里的」会重新打开。建议先只开私聊观察几天：陌生人多了模型费用会涨，也更容易被风控。

```bash
# 看
curl -s -H "Authorization: Bearer $T" 127.0.0.1:8790/allow
# 加 / 删（可用唯一的显示名或 chat_id；查 chat_id：GET /chats?q=关键词）
curl -s -H "Authorization: Bearer $T" -H "Content-Type: application/json" \
  -X POST -d '{"add":["某个群名"],"remove":[]}' 127.0.0.1:8790/allow
```

也可以直接改文件（镜像里没有编辑器，用 `docker cp` 进出）：

```bash
docker cp fuxi-bridge:/state/allow.txt /tmp/allow.txt   # 编辑后放回，1~2 秒内生效
docker cp /tmp/allow.txt fuxi-bridge:/state/allow.txt && rm /tmp/allow.txt
```

`.env` 里的 `FUXI_ALLOW` 只在第一次生成文件时使用，之后改它**不会**生效。

### 发送安全

每次发送：搜索会话名 → 等下拉结果**连续稳定**后，只点**整行标题完全匹配且唯一**的本地结果 →
用 OCR 读聊天标题，与目标一致才粘贴 → 发送后到数据库核对。前三步任何一步不符就**放弃这一条**
（日志 `放弃发送`），不影响后续；第四步不符就熔断。

若上一条就是发往同一会话、且 OCR 标题仍一致，则跳过搜索直接粘贴。日志 `进入会话耗时 x 秒`
记录每次耗时（目标 2 秒内，实测切换会话约 1.3~1.9 秒），`/healthz` 的 `open_chat` 有统计。
每次自动回复另有一行 `回复耗时 … 首条 Xs / 全部 Ys：发现 合并 内核 打字 进会话 粘贴 核对`，
`/healthz` 的 `latency` 是近 50 次的各段中位数。
只测打开、不发送：`docker exec fuxi-bridge python -m fuxi_bridge.cli open --chat 文件传输助手 -n 3 --fresh`。

### 熔断与恢复

发送后桥接会到数据库核对消息确实落在目标会话。核对失败（疑似发错会话）或发送中途出错时，
桥接**停止一切发送**（bot 回复、提醒、API 都拒绝），日志里有 `CRITICAL 已熔断`。

1. 打开网页版微信看看实际发到了哪里，必要时手动撤回（2 分钟内）；
2. 找到原因后解除：

```bash
curl -s -H "Authorization: Bearer $T" -X POST 127.0.0.1:8790/resume
```

也可以在手机上给**文件传输助手**发 `/恢复`（见下节）。重启 bridge 也会解除熔断，但请先确认原因。

### 网页管理台

在浏览器里看状态、暂停/恢复（后续还有对话流、设置、白名单……），架构见 [admin.md](admin.md)。服务器上需要：

1. `.env` 设 `FUXI_ADMIN_TOKEN`（`openssl rand -hex 16`），重新部署 kernel（8791 端口挂在内核容器上）和 bridge。
2. 反代（OpenResty）新建一个站点：`auth_basic` + htpasswd（和网页版微信同一组用户名密码），`location /` 反代到
   `127.0.0.1:8791`，并 `proxy_set_header X-Fuxi-Admin <口令>`、`proxy_set_header Authorization ""`；
   `location = /api/events` 另加 `proxy_buffering off` 和较长的 `proxy_read_timeout`；统一
   `add_header Cache-Control "private, no-store" always`（前面有 CDN 时防缓存）。
3. 自测：不带认证 401；带认证能打开页面；写操作不带 `X-Requested-With: fuxi-admin` 是 403。

域名、htpasswd 位置等服务器信息不写进仓库。

### 文件传输助手遥控

用 bot 这个微信号在**文件传输助手**里发指令，桥接执行后回报到文件传输助手。只认本人发的、
以下列指令开头的消息（别人写不进你的文件传输助手），指令不交给内核，也不受白名单、静默时段影响。

| 指令 | 作用 |
|---|---|
| `/状态` | 熔断/暂停/微信窗口/问题清单/白名单数/进入会话耗时 |
| `/暂停`、`/恢复` | 暂停自动回复与提醒（落盘，重启后仍暂停；API 主动发送不受影响）；`/恢复` 同时解除熔断 |
| `/名单` | 查看白名单 |
| `/允许 名字`、`/禁止 名字` | 增删白名单，名字须唯一匹配（备注/昵称/群名），也可写 chat_id |
| `/测试 名字` | 只打开该会话并核对标题、**不发送**，回报耗时 |
| `/帮助` | 指令列表 |

熔断时遥控回报仍会发往文件传输助手（同样经过 OCR 核对与发送后核对）。

### 升级微信（提示版本过期时）

收消息靠从微信进程内存里取数据库密钥，微信版本一变就可能取不到，所以**升级前先给能用的镜像留个标签**，出问题能退回。
当前验证过的版本：微信 **4.1.13（build 29）**，服务器上标签 `nickrunning/wechat-selkies:wechat-4.1.13-b29`（2026-11-25 打的，
和当时的 `:minimal` 是同一个镜像）。微信容器的 compose 仍写 `:minimal`：改成固定标签会让容器重建一次（要手机确认登录），
所以没改；只要不主动拉新的 `:minimal`，重建也还是这个版本。

```bash
# 升级前：记下当前版本并打标签（版本号从这里看）
docker exec wechat-selkies dpkg -l wechat | tail -1
docker tag nickrunning/wechat-selkies:minimal nickrunning/wechat-selkies:wechat-<版本，点换成横线，如 4.1.13-b29>
```

wechat-selkies 照原来的方式更新（本机拉镜像 → 传到服务器 → `docker compose up -d`）。之后：

1. 在手机上确认登录；
2. bridge 共用的是旧微信容器的 pid 命名空间，必须跟着重建。**watchdog 会在 1 分钟内自动重建**
   （日志 `检测到微信或内核容器已重建`）；没开 watchdog 时手动执行：

```bash
cd <fuxi-dir> && docker compose up -d --force-recreate bridge
```

bridge 启动时会重新从内存扫描密钥（约 30 秒）。微信大版本更新后如果日志显示 `解出密钥 0 / N`，
说明内存里的密钥格式变了，需要重新分析（见「排障」）。急着恢复就退回旧镜像：

```bash
docker tag nickrunning/wechat-selkies:wechat-<旧版本> nickrunning/wechat-selkies:minimal
cd <微信容器目录> && docker compose up -d --force-recreate   # 手机上再确认一次登录
```

验证通过后，把上面「当前验证过的版本」改成新版本。

### 更新浮汐

```bash
git pull   # 本机
FUXI_HOST=<host> FUXI_DIR=<fuxi-dir> scripts/deploy.sh bridge   # 只改了 bridge/
FUXI_HOST=<host> FUXI_DIR=<fuxi-dir> scripts/deploy.sh          # 改了 kernel/ 或不确定
```

### 版本与回滚

每次部署的镜像都以 git 提交号为标签（如 `fuxi-bridge:e17da99`；工作区里 bridge/ kernel/ watchdog/ deploy/
有没提交的改动时记成 `e17da99-dirty11242037`，最好先提交再部署）。compose 一直用 `:dev`，部署和回滚就是把 `:dev`
指向某个版本再重建容器。服务器上 `<fuxi-dir>/deploys.log` 记每次部署，每个服务保留最近 5 个版本的镜像。

```bash
FUXI_HOST=<host> FUXI_DIR=<fuxi-dir> scripts/deploy.sh versions              # 部署记录、服务器上有哪些版本
FUXI_HOST=<host> FUXI_DIR=<fuxi-dir> scripts/deploy.sh rollback bridge       # 退回上一个版本
FUXI_HOST=<host> FUXI_DIR=<fuxi-dir> scripts/deploy.sh rollback kernel e17da99   # 换到指定版本
```

当前版本也能在遥控 `/状态`（「版本：…」）和 `GET /healthz` 的 `version` 里看到。改了数据格式（状态卷里的 JSON）
的版本回滚前先看一眼提交说明；目前各模块读到不认识的字段都会忽略，回滚是安全的。

更新 kernel 时 bridge 也会被重建（它共用内核的网络命名空间）。bridge 重建后约 30 秒扫描密钥，
期间不收消息；启动后会**补处理停机期间**的消息，但只补 `FUXI_STALE_SEC`（默认 120 秒）以内的，
更早的不回，避免上线时乱回旧消息。

同步 whale_girl 上游内核见 [kernel/UPSTREAM.md](../kernel/UPSTREAM.md)。

### 备份

需要备份的只有内核数据（记忆、人设演化、提醒、设置）和桥接状态（白名单、设置、水位、反馈库、公告、定时任务）。

**自动备份**：看门狗每天 04:30 把两个卷打包到部署目录的 `backups/`（`kernel-data-日期.tgz`、`bridge-state-日期.tgz`，
权限 600），留最近 14 份；备份失败会在 Kuma 里报出来。时间、份数、目录用 `.env` 的 `FUXI_BACKUP_AT` /
`FUXI_BACKUP_KEEP` / `FUXI_BACKUP_DIR` 改（`FUXI_BACKUP_AT=` 设成空 = 不备份）。

服务器坏了就没用，所以隔几天拉一份回本机（只拉本机还没有的，默认放 `~/fuxi-backups`，不能放仓库里——
里面有记忆和含模型密钥的 config.json）：

```bash
scripts/deploy.sh backups            # 先立即备份一次，再拉回
docker exec fuxi-watchdog /watchdog.sh backup   # 在服务器上只备份不拉
```

恢复：停掉对应容器，把 tgz 解回卷里再启动：

```bash
docker compose stop bridge kernel
docker run --rm -v fuxi_kernel-data:/d -v "$PWD/backups":/b alpine sh -c 'rm -rf /d/* && tar xzf /b/kernel-data-<日期>.tgz -C /d'
docker run --rm -v fuxi_bridge-state:/d -v "$PWD/backups":/b alpine sh -c 'rm -rf /d/* && tar xzf /b/bridge-state-<日期>.tgz -C /d'
docker compose up -d kernel && docker compose up -d --no-deps --force-recreate bridge
```

手动打包（和自动备份一样的内容）：

```bash
docker run --rm -v fuxi_kernel-data:/d -v "$PWD":/b alpine tar czf /b/kernel-data-$(date +%F).tgz -C /d .
docker run --rm -v fuxi_bridge-state:/d -v "$PWD":/b alpine tar czf /b/bridge-state-$(date +%F).tgz -C /d .
```

解密后的库和密钥只在 bridge 的 tmpfs 里，重启即消失，不需要也不应该备份。

### 停用

```bash
docker compose stop bridge     # 只停收发（内核和数据保留）
docker compose down            # 全停；卷保留，加 -v 会删掉记忆等数据
```

## 四、排障

| 现象 | 原因 / 处理 |
|---|---|
| 日志 `内存扫描 … 候选 0 个`、`解出密钥 0 / N` | 微信未登录（停在「需在手机上完成登录」）→ 手机确认后 `up -d --force-recreate bridge`。已登录仍为 0 → 微信版本变了，需重新分析 |
| bridge 反复重启、报错或 `找不到微信进程` | 微信容器重建过而 bridge 没跟着重建 → 等 watchdog 处理，或手动 `up -d --force-recreate bridge` |
| `找不到微信主窗口` | 微信没启动或已退出登录；打开网页版微信检查。窗口只是缩到托盘时桥接会自己点托盘图标恢复 |
| `搜索「xx」没有唯一的完全匹配结果，放弃发送` | 会话显示名与搜索结果对不上（改了备注、含表情、或有同名）。给联系人设一个唯一的纯文字备注 |
| `打开的会话标题是「…」，与目标「…」不符，放弃发送` | 点错了行，或 OCR 读错了生僻字/表情。偶发可忽略；同一会话反复出现时给它设纯文字备注 |
| 熔断 `后核对失败` | 见「熔断与恢复」。常见于有人同时在网页版微信里操作，抢了焦点 |
| 收到消息但不回复 | 依次看：是否在白名单（`GET /allow`）→ bridge 日志有无 `→ 内核` → kernel 日志里是否因群聊未 @ 等策略不回 |
| `发送许可查询失败` | 内核没起来或口令不一致；检查 `fuxi-kernel` 状态和 `.env` 的 `FUXI_KERNEL_TOKEN` |
| 网页版微信里看到窗口自己在动 | 正常：bot 发消息就是在这块虚拟屏幕上搜索、点开会话、粘贴、发送。**bot 发送时不要同时操作** |

## 五、安全边界

- 只用小号；UI 自动化与读本地库可能违反微信服务条款。
- bridge 只读微信进程内存、只读挂载微信数据；解密结果和密钥只在 tmpfs。
- 对外 API 只监听宿主 `127.0.0.1`，必须带 token；不要反代到公网。
- 网页管理台（8791）是唯一经反代出去的口子：OpenResty 做 Basic 认证并补 `X-Fuxi-Admin` 口令头，管理服务再校验口令和防跨站头，见 [admin.md](admin.md)。
