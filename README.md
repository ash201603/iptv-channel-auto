# MyTV 精选直播列表

用 Python 标准库从 CCSH、iptv-org、Collect-IPTV、best-fan/iptv-sources 及其他候选列表中筛选频道，生成供 MyTV 订阅的固定 `channels.m3u`。仓库不保存视频、不转码、不代理直播流。

## 更新方式

GitHub Actions 按北京时间每天 06:00 和 18:00 更新，也可在仓库的 **Actions → Update playlist → Run workflow** 手动触发。两次时间分别对应 UTC 22:00 和 10:00。GitHub 定时任务可能延迟；手动触发可用于即时更新。

源地址与频道别名分开保存在 `config/sources.json` 和 `config/channels.json`。目标清单覆盖央视主频道及可识别扩展频道、31 个省级行政区卫视、公开源中可识别的浙江广电频道和诸暨本地频道。每频道最多输出 3 条去重线路；无候选地址的频道会列在状态报告中，不会伪造地址。

## 发布与固定订阅地址

1. 将仓库推送到自己的 GitHub 账号，保持仓库公开。
2. 在 **Settings → Pages → Build and deployment** 中选择 **GitHub Actions**。
3. 在 **Settings → Actions → General → Workflow permissions** 中允许 Actions 写入 Pages（工作流自身只申请 Pages 部署所需权限）。
4. 在 **Actions** 中运行一次 **Update playlist**。只有生成、语法及频道匹配检查通过后，工作流才部署新页面；失败时不部署，线上上一版保持不变。
5. Pages 地址固定为：

   `https://ash201603.github.io/iptv-channel-auto/channels.m3u`

   更新仓库名时，订阅地址中的路径也要相应修改。

根目录页面会显示订阅地址、最后更新时间和每频道线路数。`status.txt` 记录各频道线路数量、缺源频道和按类型汇总的失败信息，不记录完整直播 URL。

## 本地生成

需要 Python 3.10 或以上版本，无第三方依赖：

```sh
python3 scripts/build_playlist.py
```

成功标志：命令退出码为 0，输出 `site/channels.m3u` 与 `site/status.txt`。发生错误时脚本不覆盖已有 M3U。

## MyTV 导入

1. 在电视上打开 MyTV，进入设置并选择“自定义直播源”。MyTV 的自定义设置页也可在能访问电视的设备浏览器中打开 `http://<电视IP>:10481`。
2. 粘贴上面的固定 HTTPS `channels.m3u` 地址并保存。
3. 返回频道列表，刷新或重启 MyTV；看到配置中的频道后逐个播放，并用左右键切换同一频道的备用线路。

成功标志：频道列表可加载、频道能开始播放，且同一频道有多条线路时可切换。GitHub Actions 的连通检查只代表 GitHub runner 当时的网络结果，不代表异地 Sony 电视的网络表现；最终验收必须在电视实际所在网络上完成。

## 筛选和安全约束

- 仅处理配置中列明的上游 M3U；Guovin/iptv-api 不作为运行时输入。
- 支持按别名规范化匹配、频道 ID 与名称冲突检查、频道排序、每频道最多 3 条线路，并保留可用台标与频道分组。状态文件区分已探测可达、runner 未验证及上游未标分辨率的线路。
- 每轮把上游候选与仓库内 M3U 一起比较；manifest 可达性、已知分辨率和不同主机优先，旧 M3U 只在质量相近时作为稳定性平手项，最多保留 3 条。
- 每轮最多探测 12 条、每频道最多 2 条。runner 超时、403 或 404（可能受地域影响）保留为未验证；只有明确 410 移除响应才按无效淘汰。manifest 可达不等于已确认真实直播或电视端可播放。
- 对所有来源显式配置 `output_eligible`。目前新增 vbskycn 依据其 GPL-3.0 与 README 的非商业使用范围参与公开列表；maitel2020、Free-TV/IPTV、kimwang1978/collect-txt 因没有明确再分发许可仍只采集、不发布。上游使用限制会显示在状态报告中。
- 拒绝私网、保留地址、组播地址、URL 用户名/密码、查询参数或片段，避免向异地电视发布不可直连或含令牌的地址。仅 Collect-IPTV 中裸 `?zzhed` 标记会在导入时剥除。
- 公开可访问不等同于获得再分发或直播授权。播放内容是否真实直播仍需电视端确认；对明确固定视频、回放、广告或测试内容继续过滤。

## 配置

- 编辑 `config/channels.json` 调整频道顺序、名称、分组、别名及可选域名限制。
- 编辑 `config/sources.json` 调整上游列表地址、格式、优先级、发布资格和是否启用。
- 改动后本地运行生成器，或在 GitHub Actions 手动执行更新。

