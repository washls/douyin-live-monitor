<div align="center">
  <img width="104" src="assets/app_icon.png" alt="直播监听器">
  <h1>多平台直播监听器</h1>
  <p>在一个窗口查看多个平台的直播状态。主播开播时，程序会把观看链接发到手机或群聊。</p>
  <p>无需登录直播平台 · 支持 Windows 托盘运行和开机自启</p>
  <p>
    <strong><a href="https://github.com/washls/douyin-live-monitor/releases/latest">下载 Windows 免安装版</a></strong> ·
    <a href="docs/usage.md">使用指南</a> ·
    <a href="docs/development.md">从源码运行</a> ·
    <a href="https://github.com/washls/douyin-live-monitor/releases">更新记录</a>
  </p>
  <p>源码 v1.9.4 · PolyForm NC 1.0.0 · 仅限非商业用途</p>
</div>

<p align="center">
  <img src="assets/monitor-status.png" alt="运行状态示例，8 位主播中有 3 位正在直播，右侧显示选中主播的检测结果、推送和最近动态">
  <br>
  <em>v1.9.4 源码界面预览。选中主播查看最近动态，双击打开完整日志。</em>
</p>

## 快速开始

1. **运行程序**　下载并双击 Windows 正式版 [douyin-monitor-v1.9.3.exe](https://github.com/washls/douyin-live-monitor/releases/download/v1.9.3/douyin-monitor-v1.9.3.exe)，无需安装 Python。
2. **添加主播**　点击「新增主播」，粘贴[主播链接](#支持的平台与链接)。程序会自动识别平台，确认无误后点击「保存主播」。
3. **设置提醒（可选）**　在「推送设置」中点击「新增渠道」，按[渠道说明](docs/usage.md#配置接收渠道)填写信息，点击「确定」后[测试并保存](#选择推送渠道)。跳过这一步也能查看直播状态。
4. **开始监控**　点击右上角的「开始监控」，在「运行状态」中查看各主播的检测结果。

想在关闭窗口后继续监控？打开「监控设置」，在「窗口与系统」中选择「隐藏到任务栏托盘」，点击「保存设置」。

## 支持的平台与链接

| 平台 | 链接格式 | 说明 |
| --- | --- | --- |
| 抖音 | `https://live.douyin.com/房间号` | 也支持主播主页和分享短链，粘贴时只保留网址 |
| 哔哩哔哩 | `https://live.bilibili.com/房间号` | 支持短房间号 |
| 虎牙 | `https://www.huya.com/房间号` | 房间号可替换为别名 |
| 斗鱼 | `https://www.douyu.com/房间号` | 支持别名，轮播不会触发开播提醒 |
| 快手（实验性） | `https://live.kuaishou.com/u/主播标识` | 匿名访问可能受限 |

暂不支持微信视频号。默认每 30 秒检测一次，快手的检测间隔至少为 60 秒。主播较多或平台限流时，间隔可能延长，短暂开播也可能漏报。

## 选择推送渠道

支持 Server酱 Max（兼容旧版）、PushPlus、Bark、飞书、钉钉、ntfy 和 Webhook，可同时向多个渠道发送提醒。

「全部渠道」会向所有已配置的渠道发送通知。只想发给其中几个，就选「自选渠道」，在「发送」列勾选接收目标。点击「测试发送范围」，确认收到测试消息后点击「保存设置」。正式版 v1.9.3 中的对应按钮为「测试当前范围」和「保存推送设置」。

<p align="center">
  <img src="assets/push-settings.png" alt="推送设置示例，在六个渠道中勾选了 Server酱 Max、飞书和 ntfy，三个服务均已接收测试请求">
  <br>
  <em>示例中，只有手机、飞书群和桌面会收到提醒。两张截图均使用演示数据。</em>
</p>

## 什么时候会收到通知

- **开播**　首次检测到直播时发送观看链接。此后默认每 10 分钟提醒一次，每场最多追加 3 次。在「监控设置」中将「每场重复上限」（正式版为「最多重复提醒」）设为 `0` 可关闭重复提醒。
- **下播**　确认下播后发送通知。抖音需要连续两轮确认离线，网络错误或访问受限不会触发下播通知。
- **检测异常**　异常持续满 15 分钟时提醒一次，恢复后再通知一次。

## v1.9.4 源码更新

- 抖音开播时先核对房主。已确认开播、直达地址待核实时，通知会先附主播主页。同场补齐链接不会重复提醒。分享短链遇到临时错误会自动重试。
- 推送较慢时，其他主播仍会按计划检测。可发送的开播通知优先，同一主播发往同一渠道的通知保持先后顺序。[查看各类推送结果的含义](docs/troubleshooting.md#等待推送结果未知和未提交)。
- 取消启动时，两页草稿留在窗口里，原配置不变。保存前会检查文件是否被其他程序改过。切换登录自启配置前会显示原有登记并请你确认。

Windows 正式版仍为 v1.9.3。要提前使用这些修复，可以[从源码运行](docs/development.md#从源码运行)，也可以[自行构建](docs/development.md#构建与测试) `douyin-monitor-v1.9.4.exe`。

## 详细文档

- **日常使用**　[推送配置](docs/usage.md#多渠道推送) · [通知规则](docs/usage.md#通知规则) · [托盘与自启](docs/usage.md#使用任务栏托盘和开机自启)
- **排查问题**　[常见问题](docs/troubleshooting.md#常见问题) · [检测方式](docs/troubleshooting.md#检测方式) · [回退说明](docs/troubleshooting.md#版本回退) · [正式版 v1.9.3](https://github.com/washls/douyin-live-monitor/releases/tag/v1.9.3)
- **源码运行**　[Windows、Linux 和 macOS 使用说明](docs/development.md)（Python 3.9+） · [配置示例](config.example.json) · [构建与测试](docs/development.md#构建与测试)

[反馈问题](https://github.com/washls/douyin-live-monitor/issues)前请先移除日志和截图中的个人信息、密钥及推送地址。请勿上传 `config.json` 或其备份。

## 许可

本项目采用 [PolyForm Noncommercial 1.0.0](LICENSE)，仅限非商业用途。复制、修改或分发时请保留许可证和 [NOTICE](NOTICE) 中的必要声明及官方仓库地址。历史版本适用各自随附的许可证。使用时请遵守各平台及通知服务的条款。详见[第三方许可](THIRD_PARTY_NOTICES.md)与[致谢](docs/development.md#致谢)。
