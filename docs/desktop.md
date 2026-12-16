# 在 Windows 上接入目标栏

界面增强使用随兼容版 Code-Codex 启动的界面包。安装前先用 `npm run demo` 体验。命令行清单和会话交接可独立使用。

## 适用范围

当前适配器在 Windows、Codex 桌面版 26.1212.4238.0 和 Code-Codex 0.6.27 的受管布局上测试。它依赖本机已有的 `code-codex-managed.exe`、版本标记以及支持工作区预览的界面包。其他版本或普通发行版可能缺少这些文件。没有兼容版本时仍可使用两个独立插件和离线预览。

本项目不提供 Code-Codex 安装程序，不修改官方 Codex 应用资源。目标栏依赖桌面内部布局，更新后需重新检查。不要把另一台电脑构建的完整界面包复制到本机。

## 检查和安装

在仓库根目录运行以下命令。需要 Node.js 22.14 或以上和本机浏览器。

```powershell
npm ci --ignore-scripts
npm run configure
npm run check
npm run install:local
npm run status
```

1. `configure` 从当前用户安装目录的 `Programs/Code-Codex` 读取版本，核对文件类型和适配器结构，为已选文件生成 `local/target.json`。本地摘要只用来识别后续变动，文件来源需要自行确认。
2. 如果存在多个界面包，用 `npm run configure -- explorer-v0.6.27-right-10px.js` 指定实际使用的文件名。已有配置时脚本会保留它。不要把已叠加增强的界面包设为干净基线。
3. `check` 读取本机桌面资源，检查目标栏结构，生成候选包并执行回归。遇到不匹配会停止。核对测试结果和本地文件后再执行安装。
4. 安装时，原始界面包保存在 `local/restore/integration`，安装记录在 `local/installation.json`。保留该目录，以便检测后续外部改动并还原。
5. 保存工作后从兼容的启动器完整重开 Codex。在有目标的会话里点击正文展开，再点击「关联清单」。没有清单时可解析目标文字里的序号列表或复选框。原有编辑、暂停和清除操作仍由宿主界面提供。

`npm run status` 分别输出磁盘状态、桌面启动路径和外部同步进程。核对 `desktop.status`，运行中的旧窗口可能还在使用升级前的版本。Windows 也可能无法提供完整的启动路径。最终以实际点击展开为准。

## 关联外部清单

默认 `sources` 为空。若清单位于项目根目录外，可在安装前把以下示例条目放入本地配置的 `sources` 数组，保留其他字段。请替换全部示例值。用正斜杠可以避免 JSON 转义错误。

```json
{
  "thread": "00000000-0000-0000-0000-000000000001",
  "contains": "发布资料库",
  "workspace": "C:/Projects/library",
  "source": "C:/Projects/release-plan/PROGRESS.md"
}
```

同一条绑定会校验会话标识和目标关键词。外部同步程序只读取指定的清单，每 2.5 秒检查一次变动，按需把分组、状态和任务文字写入目标工作区的 `.codex-goal-*.json`。这些文字可能包含敏感信息，请把缓存加入**目标工作区**的忽略规则。配置更改后重新检查和安装。在切换绑定前，先在原配置下还原以清理旧缓存。

当前登录会话内可以用 `node tools/manage.mjs stop` 暂停同步，`node tools/manage.mjs watch` 恢复。使用根目录清单无需启动同步进程。

## 还原

- `npm run revert:update` 回退最近一次增强升级。需要该次升级保存的上一版界面包和安装记录。
- `npm run restore` 恢复安装前的原始界面包，停止外部同步，移除仍与同步记录一致的缓存，保留项目清单。

校验发现外部修改时，先确认当前启动器、界面包和备份的版本关系。不要用旧版本文件覆盖已经升级的宿主。还原后在下一次正常启动时核对界面。
