<div align="center">
  <a href="https://github.com/washls/douyin-live-monitor">
    <img width="420" src="assets/app_icon.png" alt="多平台直播监控与开播提醒工具插画">
  </a>

  <h1>多平台直播监控与开播提醒工具</h1>

<p>
  <strong>直播监听器</strong> · Python 3.9+ · Windows / Linux / macOS · v1.9.3 · PolyForm NC 1.0.0
</p>

<p>
  在一个程序中监控抖音、哔哩哔哩、虎牙和斗鱼的公开主播，实验支持快手。无需登录直播平台，添加主播链接即可查看开播状态。<br>
  通过 Server酱 Max（兼容旧版）、PushPlus、Bark、飞书、钉钉、ntfy 或 Webhook 接收开播、持续直播、下播和故障恢复提醒，通知附带对应平台的观看链接。<br>
  支持 Windows 免安装图形界面、托盘驻留、开机自启和命令行模式，适合多主播常驻监控。
</p>

<p>
  免费使用，源代码公开，采用 PolyForm Noncommercial License 1.0.0，仅授权非商业用途。<br>
  项目地址：<a href="https://github.com/washls/douyin-live-monitor">github.com/washls/douyin-live-monitor</a>
</p>

<p>
  <strong><a href="https://github.com/washls/douyin-live-monitor/releases/latest">下载 Windows 免安装版</a></strong>
</p>
</div>

## 下载与快速开始

Windows 用户可以直接从 [最新版下载页](https://github.com/washls/douyin-live-monitor/releases/latest) 下载 `douyin-monitor-v1.9.3.exe`，不需要安装 Python。

1. 双击 EXE 打开图形界面。任务栏只保留图形界面，不会创建终端窗口。
2. 打开“推送设置”，添加接收渠道，选择“全部推送”或“指定渠道”并保存。
3. 点击“新增主播”，填写支持的平台主播链接和便于识别的名称，程序会自动识别平台。
4. 点击“开始监控”。任务状态表会持续显示每个主播的检测结果。
5. 如需后台常驻，可在“监控设置”中把关闭窗口行为改为“隐藏到任务栏托盘”。

推送凭据只保存在本地配置中；通知内容发送到用户配置的接收服务。可先使用“测试所选渠道”或“测试当前推送范围”检查接入。

Windows 界面优先使用微软雅黑 UI，正文与列表采用一致的 10pt 字号，支持 100%–200% 显示缩放。短窗口中的详情和设置页可滚动查看。

推送设置页与渠道列表独立滚动：鼠标在渠道列表上时滚轮只滚动列表，在页面其他区域时只滚动页面。列表到达顶部或底部后，继续滚动仍保持页面位置；Shift 加滚轮可横向查看渠道列。

Windows 从任务栏或托盘恢复窗口时，界面完成绘制后一次显示，恢复后保留当前页面和滚动位置；最小化时继续提供窗口缩略图预览。

## v1.9.3 抖音检测提速

日常监控只查询直播间页面和用户资料。稳定离线时减少重复查询，房间页面异常、疑似下播或两路冲突时加强复核。首次检测从有效结果获取昵称，启动时不再单独访问主页获取昵称。

只有主播主页时，程序使用精简的资料请求，保留平台返回的匿名会话信息，减少连续空响应。账号和直播状态必须在当前响应中得到核实。遇到验证或登录重定向时会暂停该来源，等待恢复。

程序会在配置文件旁保存 `.douyin_room_cache.json`，仅包含账号的 SHA-256 摘要、网页版房间号和核验时间。重启后仍会核对主播身份和当前状态。缓存最多保存 100 条，30 天过期，验证成功后续期，同一房间每小时最多写入一次。文件损坏会重新学习，无法写入时只在内存中保留。清除缓存前请退出程序。

旧配置可以直接使用。回退时先退出新版，再运行 [v1.9.2](https://github.com/washls/douyin-live-monitor/releases/tag/v1.9.2)，旧版会忽略缓存。

## v1.9.2 抖音直播状态修复

修复主播未开播时，其他通道缺少数据导致明确的离线结果被忽略的问题。抖音资料接口返回空响应或非 JSON 时，会在允许刷新会话的情况下立即重试一次。

开播有可靠证据就提醒。直播中首次检测到离线时显示“下播待确认”，按原间隔复核。只有连续两轮明确离线才会确认下播，期间恢复开播或无法确认都会取消本次计数。相同场次不会因为一次短暂离线重新推送开播。

本版无需迁移配置。回退时先退出新版，再运行 [v1.9.1](https://github.com/washls/douyin-live-monitor/releases/tag/v1.9.1)。

## v1.9.1 Server酱 Max 推送

[官方公告](https://doc.max.ft07.com/announcements/sc3-sunset/)说明，Server酱³（SC3）将于 2027 年第一季度停服。已有渠道可以直接编辑，无需重复添加。

1. 在手机上安装并登录 Server酱 Max，打开监听器的“推送设置”，新增或编辑“Server酱 Max（兼容旧版）”渠道。
2. **使用 Max 新密钥**时，从 [Max 控制台](https://max.ft07.com) 的“Key 管理”复制以 `scx-` 开头的 SendKey，粘贴到“SendKey 或链接”。程序自动识别 UID，也支持包含密钥的 Max 兼容推送链接。仅粘贴专属域名或 `/v1/send` 地址无法鉴权。
3. **继续使用旧密钥**时，先用 SC3 主 SendKey 完成[官方接管](https://max.ft07.com/mo3)。接管后可保留原推送链接、主密钥或子密钥。旧密钥无法自动识别 UID 时，按提示补填。兼容期限以 Max“旧 Key 接管”页面为准。
4. 点击“确定”，选中渠道并点击“测试所选渠道”。确认手机收到消息后保存推送设置。若同一台手机同时选用新旧两个渠道，可能收到两份提醒。

命令行使用原有 `serverchan` 渠道。使用 Max 时，在该渠道的 `config.sendkey` 中填写新密钥，将 `push_url` 和 `uid` 留空。密钥和含密钥的链接请仅保存在本地，不要贴到公开反馈中。

## 多渠道推送

在“推送设置”中，同类型可添加多个接收目标。选择“全部推送”时，每条通知发往全部已配置目标。选择“指定渠道”时，只发往勾选目标。切换模式会保留自选名单，指定模式中新添加的目标默认未选。零选择时继续检测并明确显示“不发送推送”。

各目标独立提交一次请求，界面分别显示服务已受理、失败、结果未知或取消。某个目标失败不会阻止其他目标发送，同一事件不会在下一轮自动补发。服务已受理表示接口接受请求，实际送达还受接收服务和客户端状态影响。

推送设置与监控设置分别保存，停止监控后修改，下次启动生效。推送测试使用当前表单的独立快照，不自动保存设置。启动监控时会先校验并一起保存两页参数；窗口和登录自启仍需明确保存系统设置。

已填写推送 URL 或 SendKey 的 v1.8.1 配置自动转换为一个 Server 酱³目标；未配置推送的旧配置保留为空目标。首次保存新版格式时，在原配置旁保留 `*.pre-v1.9.0.bak`，备份含推送凭据，请与原配置同样保护。回退时退出新版，恢复备份为原配置，再运行 [v1.8.1](https://github.com/washls/douyin-live-monitor/releases/tag/v1.8.1)。登录自启使用新版 EXE 时需要重新保存设置。

### 配置接收渠道

| 渠道 | 必填内容 | 可选内容 |
|------|----------|----------|
| [Server酱 Max（兼容旧版）](https://max.ft07.com) | SendKey 或含密钥的完整推送链接 | 无法识别旧版密钥时补填 UID |
| [PushPlus](https://www.pushplus.plus/doc/guide/api.html) | Token | 群组编码 |
| [Bark](https://bark.day.app) | Device Key | 服务地址、分组；支持自建服务 |
| [飞书](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot?lang=zh-CN) | 群机器人 Webhook | 签名密钥、机器人要求的关键词 |
| [钉钉](https://open.dingtalk.com/document/robots/customize-robot-security-settings) | 已有群机器人 Webhook | 签名密钥、机器人要求的关键词 |
| [ntfy](https://docs.ntfy.sh/publish/) | Topic | 服务地址、Bearer Token；支持自建服务 |
| Webhook | 接收 URL | JSON 对象格式的认证或业务请求头 |

飞书、钉钉填写关键词后，关键词会加入对应通知正文。钉钉官方已提示群自定义机器人即将下线，已有机器人不受影响，新建能力以官方当前状态为准。自建服务支持显式 HTTP 地址，表单会提示传输方式；HTTPS 保持证书校验。

通用 Webhook 接收固定 JSON 字段：`event_type`、`title`、`body`（纯文本）、`live_url`。汇总通知没有单一观看链接时 `live_url` 为空。事件类型为 `live`、`repeat_live`、`stream_end`、`startup`、`daily_intimacy`、`monitor_alert`、`monitor_recovery`、`test`、`generic`。HTTP 2xx 表示接收端受理。

## v1.8.1

抖音支持直接添加 `https://live.douyin.com/房间号`，程序会解析对应主播，主播主页和直播间链接指向同一账号时自动去重。通知使用该主播已确认的网页版直播间地址；暂时无法取得地址时显示“主播主页”链接。页面受限或身份无法确认时自动重试。

快手根据当前目标房间的明确状态和有效播放地址判断直播，修复部分在播房间因主播资料中的默认状态而无法识别的问题。快手继续为实验支持，匿名访问受限、数据缺失或房间证据冲突时保持未知。

v1.8.0 配置可直接使用。回退时退出新版，恢复升级前保留的配置副本，再运行 [v1.8.0](https://github.com/washls/douyin-live-monitor/releases/tag/v1.8.0)；抖音主页和分享链接适用于旧版。使用登录自启的用户需要在新 EXE 中重新保存自启设置。

### v1.8.0 多平台支持

新增哔哩哔哩、虎牙和斗鱼直播状态监控，实验支持快手。各平台通过公开页面或接口查询，无需用户登录。主播列表和运行状态显示平台，开播、持续直播、下播以及故障恢复通知均标明平台，并使用对应平台的观看链接。

| 平台 | 支持的链接 | 支持情况 |
|------|------------|----------|
| 抖音 | 主播主页、直播间直链及现有分享链接 | 正式支持 |
| 哔哩哔哩 | `https://live.bilibili.com/房间号` | 正式支持，支持短房间号 |
| 虎牙 | `https://www.huya.com/房间号或别名` | 正式支持 |
| 斗鱼 | `https://www.douyu.com/房间号或别名` | 正式支持，轮播不触发开播提醒 |
| 快手 | `https://live.kuaishou.com/u/主播标识` | 实验支持，匿名访问可能受限 |
| 视频号 | 微信视频号 | 当前不支持免登录监控 |

访问受限、网络错误或页面结构变化时显示未知或异常，不会当作下播。平台限流只暂停对应平台的请求，其他平台继续检测。默认全局并发为 2，同平台同时最多执行一项检测；B站、虎牙、斗鱼至少间隔 30 秒，快手至少间隔 60 秒。主播较多时实际检测间隔可能增加，不保证固定秒数内收到开播通知。

直播房间与直播场次分别处理。平台提供可靠场次标识时可识别同房间再次开播；缺少标识时，须先确认下播再识别新开播。两次检测之间发生的短暂开下播可能无法发现。每日亲密度提醒仅汇总抖音主播。

旧抖音配置可以直接使用。首次保存升级配置时，程序在原配置旁创建 `config.json.pre-v1.8.0.bak`（自定义配置使用相同后缀），其中可能包含推送地址，请与原配置一同妥善保管。回退前退出程序，将升级前备份恢复为原配置，再运行 [v1.7.0](https://github.com/washls/douyin-live-monitor/releases/tag/v1.7.0)。旧版无法读取包含其他平台链接的新配置。使用登录自启的用户需在新 EXE 中重新保存自启设置。

自 v1.6.2 起，项目采用 PolyForm Noncommercial License 1.0.0，仅允许非商业用途。v1.6.1 及更早版本曾按 MIT License 发布，已经取得的 MIT 授权不受本次许可证变更影响。

## 主要功能

- 同时监控多个平台的主播，自动识别链接所属平台；每个主播独立检测，一个任务异常不会阻塞其他任务。
- 识别开播、持续直播和下播，通知标明平台并提供观看链接。
- 默认最多同时检测 2 个主播，检测任务错峰执行，适合长时间运行。
- 访问受限、空响应或解析失败时保持未知，不会直接误判为下播；限流只冷却对应平台。
- 抖音通过匹配主播的用户资料和直播间页面确认状态，可手动执行七路诊断。
- 未知状态采用渐进退避；明确结果会立即恢复正常检测间隔。
- 推送请求遇到超时或连接中断时不会自动重复提交，减少服务端已接收后再次推送的风险。
- 详细日志自动轮转，单个主播的本次运行日志可以在 GUI 中单独查看。
- 支持 Windows 任务栏托盘、登录自启和单实例保护。
- 支持 Windows 图形界面，也保留完整命令行模式。

## 图形界面使用说明

### 管理主播

在左侧选择主播后，可以在“主播详情”中修改名称、主播链接和启用状态。停用的主播会保留配置，但下次开始监控时不会创建任务。

同一平台的主播如果通过不同链接重复添加，程序会根据解析出的平台和目标标识识别重复项。不同平台的相同数字标识视为不同目标。持续监控保留已成功解析并加入监控的任务，后续解析出的重复项会被跳过；单次检测按配置顺序保留第一项。

### 查看任务状态和实时日志

“运行状态”表显示主播当前状态、最后检测时间和所用检测方法。表头与内容均居中显示。

双击任意主播行，可以打开该主播本次监控的实时运行日志。日志窗口不会混入其他主播的检测记录。停止监控后仍可查看本次日志，再次开始监控时会清空旧会话日志。

### 停止一个主播或全部主播

开始监控后，在“运行状态”中选中主播，再点击“停止所选主播”，只会结束该主播的本次监控，其他任务继续运行。该主播会保持“已停止”状态，在途检测结果也不会覆盖它。

顶部“停止全部”用于结束当前所有任务。重新点击“开始监控”时，所有仍处于启用状态的主播都会重新加入监控。

### 使用任务栏托盘和开机自启

Windows 版启动后会显示任务栏托盘图标。托盘菜单固定提供“打开主窗口”“开始监控”“停止监控”“当前在线主播数量”和“退出程序”。主窗口隐藏后，监控任务和实时状态仍会继续更新。

在“监控设置”的“窗口与系统”区域，可以选择关闭窗口时“退出主程序”或“隐藏到任务栏托盘”。旧配置默认使用“退出主程序”；隐藏主窗口后，只有通过托盘菜单选择“退出程序”并确认，程序才会停止全部监控线程并结束进程。

勾选“Windows 开机自启”后，程序会在当前用户登录 Windows 时静默进入托盘，并自动监控所有已启用主播。该设置跟随当前 EXE 路径；移动文件或升级到新文件名后，需要在新版本中重新勾选。

同一 Windows 会话只允许一个监控实例。再次双击 EXE 会打开已有窗口；如果命令行监控正在运行，GUI 会提示先停止现有实例。`--help`、`--version`、推送测试和主播配置命令不受影响。

## 通知规则

| 场景 | 默认行为 |
|------|----------|
| 首次检测到开播 | 立即发送一次开播通知 |
| 持续直播 | 每 10 分钟提醒一次，单次直播最多 3 次 |
| 切换直播间 | 按平台可靠场次标识识别新直播；抖音保留房间变化规则 |
| 检测到下播 | 发送下播通知，可以在设置中关闭 |
| 每日亲密度提醒 | 23:57、23:58、23:59 各发送一条，正文汇总当时已确认直播中的抖音主播 |
| 推送结果不明确 | 不自动重放相同请求，避免重复通知 |
| 抖音网络异常或资料空响应 | 等待 10、30、60、120、240、300 秒后重试，之后每 5 分钟重试。不会短于设置的检测间隔或平台冷却时间 |
| 其他平台启动网络解析失败 | 等待 10、30、60 秒后重试，此后每 5 分钟重试 |
| 启动或检测持续异常 | 所有平台持续异常满 15 分钟（900 秒）通知一次，之后继续重试。原因变化不重新计时 |
| 监控恢复 | 已触发异常通知后，首次确认直播状态时通知一次 |
| 链接无效或安全校验失败 | 暂停该主播并通知一次 |
| 单个主播连续异常 | 连续 10 次明确检测异常后暂停该主播并通知一次，其他任务继续运行 |

异常与恢复通知默认启用，使用当前推送范围。同一事件对每个接收目标只提交一次，即使失败或结果未知也不自动重发；断网时手机通知可能无法送达，请查看任务表和日志。故障记录仅保留在本次运行内，重启后重新计时。备用检测接口失败但整体检测成功、主动停止和重复主播跳过均不发送故障通知。

`--once` 只执行一轮，任一启用主播未取得结果时返回非零退出码，不进入持续重试。

每日亲密度提醒在多主播模式下按分钟合并，只包含抖音主播。即使多个主播同时直播，同一分钟也只会收到一条提醒，不会按主播数量重复发送。

## 配置说明

程序首次运行时会创建 `config.json`。推荐在 GUI 中修改设置，也可以关闭程序后手动编辑。

```json
{
  "channels": [],
  "push_mode": "all",
  "selected_channel_ids": [],
  "check_interval": 30,
  "notify_on_stream_end": true,
  "repeat_notify_interval": 600,
  "max_repeat_notifications": 3,
  "startup_notify": false,
  "enable_daily_intimacy_reminder": true,
  "max_concurrent_checks": 2,
  "close_action": "exit",
  "streamers": [
    {
      "id": "a1b2c3d4e5f6",
      "url": "https://www.douyin.com/user/xxxxx",
      "platform": "douyin",
      "label": "主播名称",
      "enabled": true
    }
  ]
}
```

| 字段 | 说明 | 默认值 |
|------|------|--------|
| `channels` | 接收目标列表，每项含 `id`、`type`、`name`、`config` | 空列表 |
| `push_mode` | 全部目标 `all` 或自选目标 `selected` | `all` |
| `selected_channel_ids` | 自选目标 ID；全部模式保留该名单 | 空列表 |
| `check_interval` | 每个主播的检测间隔，单位为秒 | `30` |
| `notify_on_stream_end` | 是否发送下播通知 | `true` |
| `repeat_notify_interval` | 持续直播提醒间隔，单位为秒 | `600` |
| `max_repeat_notifications` | 单次直播最多发送几次持续提醒 | `3` |
| `startup_notify` | 启动监控时是否发送汇总通知 | `false` |
| `enable_daily_intimacy_reminder` | 是否启用每日亲密度提醒 | `true` |
| `max_concurrent_checks` | 同时执行的检测数量，范围为 1 到 8 | `2` |
| `close_action` | 关闭窗口时退出程序或隐藏到托盘 | `exit` |
| `streamers` | 主播配置列表，最多保存 100 项；新增记录含自动识别的 `platform` | 空列表 |

建议将检测间隔保持在 30 秒或更长。过于频繁的访问更容易触发平台风控，也会增加本机和网络负担。

## 从源码运行

需要 Python 3.9 或更高版本。

```bash
git clone https://github.com/washls/douyin-live-monitor.git
cd douyin-live-monitor
python -m pip install -r requirements.txt
python gui_entry.py
```

Windows 也可以运行 `setup.bat` 安装依赖。

### 常用命令

```bash
# 打开图形界面
python gui_entry.py

# 持续监控全部已启用主播
python monitor.py

# 检测一次后退出
python monitor.py --once

# 测试当前推送范围
python monitor.py --test

# 查看接收目标或测试指定目标
python monitor.py --list-channels
python monitor.py --test-channel CHANNEL_ID

# 查看主播列表
python monitor.py --list-streamers

# 添加主播
python monitor.py --add-streamer "https://www.douyin.com/user/xxxxx" --label "主播名称"
python monitor.py --add-streamer "https://live.bilibili.com/123" --label "B站主播"

# 停用、启用或删除主播
python monitor.py --disable-streamer STREAMER_ID
python monitor.py --enable-streamer STREAMER_ID
python monitor.py --remove-streamer STREAMER_ID --yes

# 查看详细日志或保存原始响应
python monitor.py --verbose
python monitor.py --debug

# 查看版本
python monitor.py --version
```

命令行持续监控时，输入 `q` 并回车或按 `Ctrl+C` 可以停止全部任务。指定主播停止功能目前在 GUI 中提供。

给 EXE 传入上述命令行参数时会进入命令行模式。例如：

```powershell
Start-Process -FilePath .\douyin-monitor-v1.9.3.exe -ArgumentList '--once' -NoNewWindow -Wait
Start-Process -FilePath .\douyin-monitor-v1.9.3.exe -ArgumentList '--list-streamers' -NoNewWindow -Wait
```

正式 EXE 使用 Windows GUI 子系统，PowerShell 直接执行时不会自动等待。使用上面的 `Start-Process` 写法可以让命令行输出留在当前终端，并等待任务结束后再返回提示符。

## 日志与排障

程序目录中的 `monitor.log` 保存详细运行记录。单个日志文件最大 2 MB，最多保留当前文件和 2 个备份，总占用约 6 MB。

遇到状态异常时，可以按以下顺序检查：

1. 在 GUI 中双击对应主播，确认最近一次检测使用的方法和错误信息。
2. 运行 `python monitor.py --once --verbose`，观察一次完整检测过程。
3. 只有在需要分析接口原始响应时才使用 `--debug`。
4. 提交问题时可以附上相关时间段的日志，但请先移除推送 URL、Cookie 和其他个人信息。

`--debug` 会把接口响应保存到 `debug_dumps/`。这些文件可能含主播标识和接口参数，排查结束后请妥善保管或删除。

### 常见问题

#### 双击 EXE 后仍看到命令行窗口

请确认下载的是 v1.6.0 或更高版本的正式 EXE。默认双击只会创建 GUI 窗口和任务栏托盘图标；从已有终端带参数启动时，程序会连接该终端以显示命令行输出，这是预期行为。

#### 双击 EXE 后没有出现新窗口

程序可能已经隐藏在任务栏托盘中。再次双击 EXE 会唤醒已有窗口，不会启动第二套监控任务。也可以在 Windows 托盘区域找到蓝底红点图标，点击“打开主窗口”。

#### 推送测试失败

在“推送设置”中高亮对应渠道，点击“测试所选渠道”，按逐渠道结果检查地址、凭据和网络。飞书、钉钉采用关键词或签名安全模式时，还需填写相应关键词或密钥。自建服务需确认接收地址和认证头。Server酱用户请检查密钥是否启用、手机是否登录 Max，旧版用户还需确认[接管状态](https://doc.max.ft07.com/quickstart/sc3/)。

“结果未知”表示接口是否受理尚无法确认，程序不会自动补投同一事件。“服务已受理”表示接口接受了请求，客户端实际收到消息仍需在对应服务或设备中检查。

#### 主播明明开播却显示未开播

抖音接口和页面结构可能变化。请先查看该主播的实时日志。资料和直播间均无可靠证据时，本轮显示异常并继续重试。此时不会触发下播提醒。持续异常满 15 分钟后推送一次，恢复后再通知一次。

#### 如何回退版本

旧版 EXE 会继续保留在 [Releases](https://github.com/washls/douyin-live-monitor/releases)。更换密钥前请保留原配置副本。回退到 [v1.9.0](https://github.com/washls/douyin-live-monitor/releases/tag/v1.9.0) 前请退出新版，恢复使用 SC3 旧凭据的配置，或移除 Max 渠道。v1.9.0 不支持 Max 新密钥。更换 EXE 后如需登录自启，请重新保存自启设置。

## 数据与隐私

- `config.json` 可能包含完整推送 URL，不要公开上传。
- `monitor.log`、`debug_dumps/` 和 `.monitor_state.json` 可能包含主播标识或本机运行信息。
- 项目的 Git 忽略规则会排除本地配置、日志、调试响应和构建产物。
- 程序不会把主播配置上传到项目仓库，网络请求仅用于查询直播状态和发送已配置的通知。

## 构建与测试

```bash
python -m pytest -q
python -m ruff check .
python -m PyInstaller --clean --noconfirm douyin-monitor.spec
```

开发与 CI 依赖固定在 `requirements-dev.txt`。Windows CI 会在 Python 3.9 和 3.12 上运行测试、覆盖率报告、Ruff 和编译检查，并在 Python 3.12 上验证 PyInstaller 构建；覆盖率当前仅报告，不设置全局阈值。

正式 Windows EXE 使用 `douyin-monitor.spec` 构建。发布前应同时验证 GUI 双击启动、命令行参数、版本输出和关键监控流程。

## 检测方式

有网页版房间号时，抖音每轮先检查直播间。房间号和主播账号必须同时匹配。首次未确认开播时查询资料，稳定离线后每 5 轮或 120 秒复核一次，以先到者为准。页面异常时当轮查询资料，疑似下播的两轮都复核，两路冲突时优先采用可信开播证据，下一轮再核对。遇到安全验证或访问受限时，同一监控服务内的抖音主播会共同暂停受限的检测来源，等待 60、120、240、300 秒再尝试，仍可继续使用另一来源。明确限流时遵守平台冷却时间。

只有主页或分享链接且没有房间号时，每轮查询资料。若资料提供网页版房间号，程序会核对身份后记住它。确认在播时立即提醒，下一轮再核对新房间号。内部场次号不会作为网页版房间号，缺少场次号也能检查直播间。若资料接口持续不可用，可改用主播的直播间直链。

已核验的两路中任一路明确在播就判为开播；没有在播证据且至少一路明确离线时，判为未开播或进入下播复核。缺少字段、账号不匹配、空响应和验证页面均不能证明离线。未知不改变上一次确认的通知状态，但会中断连续离线计数。

Webcast 的 `info_by_user`、用户主页 HTML、IES 用户接口、Webcast 用户接口和 IES 分享页在实测中无法稳定提供状态，仅在手动七路诊断时查询，不参与判定。

需要排查时，运行 `python monitor.py --diagnose-douyin "主播主页或直播间链接"`，Windows EXE 也支持同名参数。命令仅匿名查询一次，输出各路状态、HTTP 状态码、耗时、重试次数和跳过原因，不加载推送配置、不发送通知。输出中的 `unknown` 表示无法确认，`skipped` 表示未发起该路请求。此命令不会启用原始响应保存。

在该命令后加上 `--observe-minutes 30` 可以只读观察日常双路检测，时长可设为 1 至 30 分钟。每轮结束后通常等待 10 秒，异常时按退避和冷却规则等待。此模式仅输出检测数据，不使用磁盘房间缓存，不执行通知和下播确认。

B站、虎牙和斗鱼读取明确直播状态，并将轮播识别为未开播；快手仅在页面具有明确证据时确认直播或离线。平台访问均为匿名查询，不读取浏览器登录信息。

检测依赖平台公开页面和接口行为，平台变更可能导致暂时不可用。遇到问题时请提供脱敏日志和可复现时间段，便于定位具体检测链路。

## 参与开发

欢迎提交 Issue 或 Pull Request。修改代码后，请至少运行测试和 Ruff 检查，并避免提交以下内容：

- 真实 `config.json` 和推送密钥
- 日志、调试响应和崩溃转储
- `build/`、`dist/` 等构建产物
- 含本机绝对路径的临时文件

## 许可与说明

自 v1.6.2 起，本项目采用 [PolyForm Noncommercial License 1.0.0](LICENSE)，源代码公开，但仅授权非商业用途。复制、修改或分发时必须同时保留许可证条款，以及 [NOTICE](NOTICE) 中以 `Required Notice:` 开头的项目声明和官方仓库地址。

此前已经发布的版本继续适用其发布时附带的许可证，新的许可证不会追溯撤销已经授予的旧版许可。使用本工具时，请遵守各直播平台及通知服务的条款，并自行评估自动化访问和通知服务带来的风险。

项目使用或参考了以下开源项目：

| 项目 | 用途 |
|------|------|
| [DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder) | 签名算法分析参考 |
| [requests](https://github.com/psf/requests) | HTTP 客户端 |
| [PyInstaller](https://github.com/pyinstaller/pyinstaller) | Windows 可执行文件构建 |
| [pystray](https://github.com/moses-palmer/pystray) | Windows 任务栏托盘 |
| [Pillow](https://github.com/python-pillow/Pillow) | 托盘图标绘制 |
| [Server酱 Max](https://max.ft07.com) | 手机消息推送服务，兼容 Server酱³ |

第三方依赖的许可证说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

历史版本和正式构建产物请查看 [Releases](https://github.com/washls/douyin-live-monitor/releases)。
