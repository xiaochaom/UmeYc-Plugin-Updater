# UmeYc-Plugin-Updater

[English](README.en.md) · 简体中文

Steam Deck 游戏模式的 Decky 插件更新助手。把已安装的插件与它的 GitHub 仓库关联后，即可手动或每日检查更新，也能用手机传送 ZIP 下载地址。

## 使用

1. 在 Decky 打开 `UmeYc-Plugin-Updater`，选择 **添加监听插件**，再选一个尚未监听的已安装插件。若插件清单声明了 GitHub 仓库，地址会自动填入，也可以修改；否则可手动输入公开的 GitHub 仓库或 Releases 地址，或让同一 Wi-Fi 下的手机扫码发送。核对后在 Deck 上点 **保存**。
2. 点 **手动检查**，或打开 **每日检查**。Decky 的后端运行时每 24 小时检查一次；Deck 休眠或关机期间不会检查，也不会自动安装。手动、单插件和每日检查发现可安装的更新时，都会发一条 Decky 通知。每个插件只提醒一次；安装到已提醒的版本或更高版本后，再查到可安装的新版才会再次提醒。重启不会清除去重记录。
3. 监听列表每个插件占一行，有可安装的更新时右上角显示绿点。点插件名打开详情，可单独 **检查更新**、编辑来源或移除监听。有更新时可在详情查看版本及发布说明，再点 **更新** 下载并验证 ZIP。下载连接中断或超时时会自动重试一次；验证通过后还需要在 Decky 的原生弹窗确认安装。
4. **扫码安装插件**：扫码后在手机粘贴公开 HTTPS 的 ZIP 成品地址。回到 Deck，下载并检查 ZIP，核对插件名和版本后再安装。也可直接在 Deck 输入链接。手机不会触发下载或安装。

ZIP 下载或校验失败时，弹窗会显示原因，并发一条 Decky 通知。排查后可直接重试。

点 **手动检查** 后，按钮下方会显示检查进度、成功和失败数量、可更新数量，以及失败原因。检查时间有更新不代表所有插件都检查成功。

### GitHub 登录（可选）

从 v0.1.11 或更早版本升级后，请在原授权过期时重新扫码一次。新版会把 GitHub 签发的续期凭证保存在本机。访问令牌过期或剩余时间不足 5 分钟时，下一次检查会自动续期。遇到网络故障，请在网络恢复后再次检查。扫码等待期间如果断网，保持弹窗打开即可在授权码有效期内自动重试。

点首页 **登录 GitHub**，用手机扫二维码打开 GitHub，并输入 Deck 上的设备码。插件仅请求读取公开信息的授权，不读取私有仓库，也不在 Deck 上收集密码。授权后检查 Release 会使用 GitHub 账号额度；退出会删除 Deck 上的本地令牌，恢复匿名检查。若要撤销 GitHub 端的授权，到 [已授权的 OAuth Apps](https://github.com/settings/applications) 移除该应用。

最多可监听 200 个插件。GitHub 匿名额度通常是每个出口 IP 每小时 60 次请求，共享代理可能更早用完。手动和每日检查都会在额度用完时保存进度，按 GitHub 提供的时间等待恢复，再检查剩余插件；首页会显示剩余数量和续查时间。手动发起的分批检查即使没开启每日检查，也会在 Decky 运行时自动续查。

DeckyClash 等 TUN 代理使用 `198.18.0.0/15` 的 Fake-IP 时，GitHub Release 检查和下载无需额外配置。此兼容仅适用于 GitHub 官方 Release 域名，仍校验 HTTPS 证书。使用其他 ZIP 来源时仍需使用公开 HTTPS 地址；如该域名被解析成 Fake-IP，可将它加入代理的 `fake-ip-filter`。

扫码只在打开对应弹窗时启动局域网输入页；链接一次有效、5 分钟过期。请只在可信的 Wi-Fi 和设备上扫码，避免发送带鉴权令牌的链接。结构校验和哈希校验不意味着插件代码可信，只安装你信任的发布者。通过 Decky 安装可能替换现有同名插件，请按目标插件文档备份重要设置。

插件默认跟随 Steam 界面语言：中文显示简体中文，其他语言显示英文。也可在首页 **界面语言 / Language** 手动选择，或切回 **跟随系统**。插件弹窗、扫码页和更新通知使用当前语言；GitHub 发布说明保留原文，Decky 原生安装确认使用 Steam 界面语言。

## 版本对比原理

- 读取本地 `package.json` 的 `version`，与 GitHub 最新公开正式 Release 的标签按 SemVer 比较（接受 `v` 前缀）。不支持猜测日期版、未知版本、同版本重新打包或把预发行版当正式版。
- 仅检查 Release 上传的 ZIP 成品，不使用 GitHub 自动生成的 **Source code (zip)**。有多个 ZIP 时优先匹配 `<插件名>.zip`，无法唯一选择就不自动选。
- 更新执行前校验 ZIP：必须是单插件 Decky 成品，插件名要与本地一致，`package.json` 版本要匹配 Release 标签且比本地新。若 GitHub 提供 SHA-256，也校验其摘要。版本、标签或成品不规范时不猜测；可核对发布者后使用扫码安装。
- Decky 安装完成后重新读取本地版本，不会把“弹出安装确认”误报为安装成功。

本版本支持公开 GitHub 仓库、公开 HTTPS 下载链接（含 HTTPS 重定向），ZIP 上限 128 MiB、解包上限 512 MiB。安装使用 Decky Loader 自身的安装入口（不是 Decky 插件 SDK 的公开接口），如果 Loader 版本变更导致不可用，更新 Loader 后重试。ZIP 临时文件约 30 分钟后清理，打开确认弹窗后请及时操作。

## 构建和安装

需要 Node.js 20+、pnpm 10 和 Python 3.9+。

```sh
pnpm install --frozen-lockfile
pnpm typecheck
pnpm test
pnpm package
```

用户可从 [GitHub Releases](https://github.com/xiaochaom/UmeYc-Plugin-Updater/releases/latest) 下载 `UmeYc-Plugin-Updater.zip`，在 Decky 的开发者设置使用 **从 ZIP 安装插件**，也可复制 ZIP 成品链接，使用 **从 URL 安装插件**。自行构建的安装包位于 `out/UmeYc-Plugin-Updater.zip`。发布时推送与 `package.json` 版本一致的附注标签（例如 `v0.1.8`）；GitHub Actions 会使用标签附注作为发布说明，测试通过后上传编译好的 ZIP 和校验和。

官方发布的安装包包含公开的 **Client ID**，用户无需配置。维护者可用仓库的 Actions 变量 `UMEYC_GITHUB_CLIENT_ID` 覆盖默认值。自行构建时，可在运行 `pnpm package` 时传入同名环境变量，值应为在 [GitHub Developer Settings](https://github.com/settings/developers) 中开启了 **Enable Device Flow** 的 **OAuth App** 的 Client ID。不要配置或分发 Client Secret。未配置 Client ID 的本地构建只能匿名检查。

界面与局域网扫码交互参考 [UmeYc-Portal](https://github.com/xiaochaom/UmeYc-Portal)。
