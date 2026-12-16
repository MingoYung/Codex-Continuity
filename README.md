# Codex Continuity

在 Codex 桌面端追踪一项长期工程。打开目标栏能看到每组还差几项，换到新会话后，助手也能从同一份清单找回验收依据和下一步。

[试用预览](#离线试用) · [插件安装](#安装插件) · [目标栏接入](docs/desktop.md) · [交接原理](continuity/marketplace/README.md) · [许可](#许可)

![示例项目的目标栏，含六组任务、完成比例和状态筛选](docs/preview.png)

## 三个组件可以分开用

| 组件 | 适用场景 | 依赖 |
| --- | --- | --- |
| [目标管理 1.1.0](continuity/marketplace/plugins/continuity-goals/skills/continuity-goals/SKILL.md) | 拆分目标、按依赖和优先级选择下一项、登记验收证据 | Node.js 22.14 或以上 |
| [会话交接 1.0.9](continuity/marketplace/plugins/continuity/) | 记录检查点，在上下文多次压缩、连续重连等情况下核对是否需要交接 | Windows、Codex 桌面版、Python 3.12 和 py 启动器 |
| [可展开目标栏](src/) | 就地展开子目标，按状态筛选，查看进度、阻塞原因和最近更正 | 可选，使用兼容的 Code-Codex 界面包 |

这是一个独立的社区项目。目标管理可直接从命令行运行。会话交接是单独的插件。界面增强需接入兼容的本机启动器。

## 离线试用

从仓库根目录运行以下命令，使用虚构的资料库发布任务。预览无需登录，也不会更改正在使用的应用。

```powershell
npm run demo
Start-Process -FilePath ".\dist\目标栏交互预览.html"
```

点击目标正文切换展开和收起。点分组查看验收项，点「待本人」只看需要人确认的工作。筛选时分组右侧保留整体进度。按 Esc 收起。

### 用命令行试一份清单

想先确认下载的插件能独立运行，可以在仓库根目录执行 `npm run test:example`。这项检查只需要 Node.js 22.14 或以上，无需安装依赖或启动 Codex。它会将目标管理插件和示例复制到临时目录，核对进度从 0% 变为 25%、下一项变为 02，并在结束后清理临时文件。

示例会在本地生成一个新文件。若该路径已存在，初始化会停止。

```powershell
$g = ".\continuity\marketplace\plugins\continuity-goals\skills\continuity-goals\scripts\goals.mjs"
$file = ".\local\trial\PROGRESS.md"
node $g init --plan examples/release.json --file $file
node $g list --file $file
```

完成第一项实际检查后，用最新版本号记录证据。以下示例只对仓库里的示例资料做验证。

```powershell
$plan = Get-Content -LiteralPath examples/release.json -Encoding utf8 -Raw | ConvertFrom-Json
if ($plan.groups.Count -ne 2) { throw '需要两个任务组' }
$state = node $g report --file $file | ConvertFrom-Json
node $g set --file $file --id 01 --revision $state.revision --state done --mode 文件检查 --proof 'release.json 解析成功，已核对两组任务'
node $g report --file $file
```

此时 01 已完成，02 的前置条件得到满足。待本人和等待前置的步骤不会被当作可立即推进的任务。已有手工清单支持读取，自动写入仅用于本工具创建的清单。修改前检查版本，重新打开完成项须附更正原因。程序能核对字段和依赖，证据是否可信仍需由执行者判断。

## 安装插件

Windows 桌面版用户可以把仓库放在一个长期保留、当前账户可写的本地目录。先读[钩子清单](continuity/marketplace/plugins/continuity/hooks/hooks.json)和[数据说明](#数据与授权)。PowerShell 中使用桌面版随附的 Codex 命令行。

```powershell
$codex = Join-Path (Get-AppxPackage -Name OpenAI.Codex).InstallLocation 'app/resources/codex.exe'
$market = (Resolve-Path -LiteralPath '.\continuity\marketplace').Path
& $codex plugin marketplace list --json
& $codex plugin marketplace add $market --json
& $codex plugin add continuity-goals@local-continuity --json
& $codex plugin add continuity@local-continuity --json
& $codex plugin list --marketplace local-continuity --available --json
```

已有同名市场时先核对来源。若指向当前路径，跳过添加市场的命令。若指向其他工作目录，先在原目录核对版本和数据，避免覆盖。只需要清单管理时可跳过交接核心的安装。

首次启用交接核心时，在 Codex 设置里逐项审阅 7 个钩子。可在插件市场目录运行 `./manage.ps1 -Action Status` 核对状态。目标管理技能可按任务调用，不能保证每轮都自动使用。可以直接告诉助手「用 Continuity 目标管理拆分这个工程，按依赖推进，逐项验收后更新 PROGRESS.md」。

### 数据与授权

- 清单默认位于当前项目的 `PROGRESS.md`。在包含多个工程的目录里，用 `--file` 明确指定路径。使用实际工作资料前请先决定哪些文件可以提交到版本库。
- 交接核心使用本地会话记录、工作目录、版本控制状态和桌面接口。它会保存任务摘录和工程证据，满足条件时可请求创建接手会话、恢复名称、分组和 PR 关联。交接文字会成为下一次模型请求的一部分。先在测试项目里验证，勿把凭据写入清单。
- 本地交接账本保存在 Codex 用户目录的 `continuity` 下，目标备份与草稿在 `continuity-goals` 下。生成检查点草稿不会直接触发移交。先核对当前授权、实际运行状态和未完成项，再由当前会话提交。详见[技能说明](continuity/marketplace/plugins/continuity-goals/skills/continuity-goals/SKILL.md)。
- 使用目标栏时，其他本地会话首次点击「关联清单」读取项目根目录的清单。外部清单需单独配置。受管启动器未加载时，插件与清单功能仍可使用。

### 卸载与还原

如已安装目标栏增强，先按[界面还原说明](docs/desktop.md#还原)操作，再删除本地工作副本。插件可以分开移除，按需选择命令。

```powershell
& $codex plugin remove continuity-goals@local-continuity --json
& $codex plugin remove continuity@local-continuity --json
```

这些命令保留本地清单和交接记录。确认共享市场没有其他使用者后，才考虑单独移除市场登记。

## 开发与验证

需要 Python 3.12、Node.js 22.14 以上以及 Edge 或 Chrome。可用 `CHROME_PATH` 指向本机浏览器。推荐 Node.js 24。

```powershell
npm ci --ignore-scripts
npm run test:all
```

`npm test` 运行清单、界面和恢复测试。没有本机启动器和绑定时，依赖这些文件的检查会明确跳过。`npm run test:core` 运行交接核心的 Python 测试。`npm run test:handoff` 还会在临时目录里验证一次压缩和模拟接手。连接真实桌面内核的专项测试需另行运行，详见[验证范围](continuity/marketplace/README.md#验证范围)。

## 许可

本项目采用 [PolyForm Noncommercial 1.0.0](LICENSE)。允许在许可规定的非商业范围内使用、复制、修改、二次开发和分发。再分发时应随附许可文本或许可链接，保留适用的必要声明。商业用途需另行取得授权。准确条款以许可证原文为准。

Codex、Code-Codex、浏览器和其他外部依赖分别适用其原有条款。本仓库不再分发官方应用、启动器二进制、第三方界面包或用户数据。
