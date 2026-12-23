# Chengmen 论文双语阅读器 · Codex 会话侧栏（实验版）

通过 MCP Apps 的 [thread 入口](https://github.com/openai/mcp-extensions/blob/main/docs/spec.md#thread-entrypoint) 在对话旁显示英文 PDF、中文对照和 LaTeX 工具。插件通过标准输入输出与本机 Python 进程通信。打开面板不会另启浏览器。

## 安装

需要 Python 3.10+（含 venv 和 pip）、支持 plugin 命令的 Codex CLI 和支持 MCP Apps 会话面板的桌面客户端。安装过程需联网下载依赖。请使用独立目录保留本仓库，不要覆盖正在使用的 Antigravity 安装目录。若已有提供同名 chengmen_panel 服务的试用版，请先停用旧面板插件，避免重名。

```sh
git clone --branch main --single-branch https://github.com/JiangtaoDing/chengmen-paper-viewer.git chengmen-sidebar
cd chengmen-sidebar
python codex/native-sidebar/install.py
```

Windows 上若 PATH 中的 codex 版本较旧，可在仓库根目录用 PowerShell 指定桌面端附带的可执行文件。

```powershell
$cli = Join-Path (Get-AppxPackage OpenAI.Codex).InstallLocation 'app/resources/codex.exe'
python codex/native-sidebar/install.py --codex $cli
```

脚本在 CODEX_HOME（默认 ~/.codex）下创建独立虚拟环境和本地插件市场，使用随仓库提供的前端文件并运行协议测试。生成的本机配置引用当前仓库的绝对路径，移动仓库后请重新安装。脚本不会改动仓库根目录的插件清单、安装脚本或 Antigravity 侧栏。

## 从旧版升级

如果看到 127.0.0.1 地址栏，当前打开的是网页。请先保存修改再关闭网页标签。在旧版安装目录之外克隆本仓库，执行上面的命令。若已安装此脚本生成的 chengmen-sidebar 版本，可在专用、无本地修改的克隆里执行 `git pull --ff-only` 后再运行安装命令。移除或停用与新面板重名的旧插件前，请先保存所有修改。Python 3.11 及以上可自动迁移标准旧版 chengmen_viewer 注册。自定义命令、环境变量、禁用状态或权限设置会保留。在这些情况下可直接说“用 chengmen_panel 打开当前论文”。不要在 Antigravity 的安装目录里覆盖安装。

## 打开与验证

安装后重启一次 Codex。在项目中直接说 **“打开当前论文双语阅读器”**。有多篇论文时可指定 PDF 文件名或绝对路径。插件通过 chengmen_panel 提供菜单及对话入口，同时在 Codex 用户配置里注册 chengmen_viewer 供只加载独立工具的会话使用。两者共享阅读器，只有前者添加菜单项。若宿主以卡片启动，前端会在支持时请求展开为原生面板。空参数会恢复最近的论文或显示选择界面。中文对照需要对应的 `*_zh.json` 文件。重新编译只更新 PDF，不会翻译新文本。修改正文后需要单独更新中文对照及定位信息，sync_paper_companion 用于校验。阅读器继续使用本机的 ~/.chengmen_paper_viewer 状态目录。源码编辑和编译会操作本地文件，请仅打开可信项目。

用 `codex mcp get chengmen_panel` 和 `codex mcp get chengmen_viewer` 检查注册。后者的标准启动参数以 `panel.py --direct` 结尾。若服务已启用但未出现菜单项，请检查当前客户端对 thread 入口的支持。服务注册成功仅说明后端已配置。Windows 隔离安装、协议测试和模拟宿主渲染已验证，真实桌面菜单、协同及编译仍待验证。

桥接代码基于本仓库 680e01f 的 mcp_app，移除了 Antigravity 专用的辅助面板请求。界面复用仓库根目录的阅读器代码。仅开发者重建前端时需要 Node.js 20+ 和 npm。可在此目录运行以下命令复测（Python 环境需已安装根目录 requirements.txt 中的依赖）。

```sh
npm ci --ignore-scripts
npm run build
node --test test_bridge.mjs
python test_panel.py
```

## 卸载

独立入口存放在 Codex 用户配置里，仅停用菜单插件不会移除它。先运行 `codex mcp get chengmen_viewer`，确认指向本仓库的 `panel.py --direct` 后再执行 `codex mcp remove chengmen_viewer`。若显示自定义服务，请保留该配置。再卸载菜单插件。

```sh
codex plugin remove chengmen-paper-viewer@chengmen-sidebar
codex plugin marketplace remove chengmen-sidebar
```

上述命令保留本地论文、阅读记录、仓库和虚拟环境。
