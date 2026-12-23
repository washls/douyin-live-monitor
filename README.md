<div align="center">
  <img width="144" src="assets/app_icon.png" alt="直播监听器">
  <h1>多平台直播监听器</h1>
  <p>同时关注多个主播，开播时收到带观看链接的通知。无需登录直播平台。</p>
  <p>
    <strong><a href="https://github.com/washls/douyin-live-monitor/releases/latest">下载 Windows 免安装版</a></strong> ·
    <a href="docs/development.md">从源码运行</a> ·
    <a href="https://github.com/washls/douyin-live-monitor/releases">更新记录</a>
  </p>
  <p>v1.9.3 · PolyForm NC 1.0.0 · 仅限非商业用途</p>
</div>

## 快速开始

1. **打开程序**　下载并双击 `douyin-monitor-v1.9.3.exe`，无需安装 Python。
2. **设置推送**　在「推送设置」添加渠道，选择「全部推送」或勾选指定渠道。点击「测试当前推送范围」，确认收到消息后保存。
3. **添加主播**　点击「新增主播」，粘贴下表中的链接，填写方便辨认的名称。程序会自动识别平台。
4. **开始监控**　点击「开始监控」，在「运行状态」查看检测结果。双击主播所在行可查看实时日志。

想关掉窗口继续监控？在「监控设置」→「窗口与系统」选择「隐藏到任务栏托盘」并保存。

## 支持哪些链接

| 平台 | 可用链接 |
| --- | --- |
| 抖音 | 主播主页、分享链接或 `https://live.douyin.com/房间号` |
| 哔哩哔哩 | `https://live.bilibili.com/房间号`，支持短房间号 |
| 虎牙 | `https://www.huya.com/房间号或别名` |
| 斗鱼 | `https://www.douyu.com/房间号或别名`，轮播不会触发开播提醒 |
| 快手（实验性） | `https://live.kuaishou.com/u/主播标识`，匿名访问可能受限 |

暂不支持微信视频号。检测间隔受主播数量和平台限流影响，两次检测之间的短暂直播可能漏报。

## 什么时候会收到通知

支持 Server酱 Max（兼容旧版）、PushPlus、Bark、飞书、钉钉、ntfy 和 Webhook，可同时发送到多个渠道。

- **开播**　首次确认在播就发送观看链接。持续直播时，默认每 10 分钟再提醒一次，每场最多追加 3 次。
- **下播**　抖音需要连续两轮明确离线才确认下播。网络错误或访问受限时显示未知，不会据此发送下播通知。
- **检测异常**　持续异常满 15 分钟时提醒一次，恢复后再通知一次。

## 详细文档

- **日常使用**　[推送配置](docs/usage.md#多渠道推送) · [通知规则](docs/usage.md#通知规则) · [托盘与自启](docs/usage.md#使用任务栏托盘和开机自启)
- **排查问题**　[常见问题](docs/troubleshooting.md#常见问题) · [检测方式](docs/troubleshooting.md#检测方式) · [回退说明](docs/troubleshooting.md#版本回退) · [上一版 v1.9.2](https://github.com/washls/douyin-live-monitor/releases/tag/v1.9.2)
- **源码运行**　[Windows、Linux 和 macOS 使用说明](docs/development.md)（Python 3.9+） · [配置示例](config.example.json) · [构建与测试](docs/development.md#构建与测试)

[反馈问题](https://github.com/washls/douyin-live-monitor/issues)前请先移除日志和截图中的个人信息、密钥及推送地址。请勿上传 `config.json` 或其备份。

## 许可

本项目采用 [PolyForm Noncommercial 1.0.0](LICENSE)，仅限非商业用途。复制、修改或分发时请保留许可证和 [NOTICE](NOTICE) 中的必要声明及官方仓库地址。历史版本适用各自随附的许可证。使用时请遵守各平台及通知服务的条款。详见[第三方许可](THIRD_PARTY_NOTICES.md)与[致谢](docs/development.md#致谢)。
