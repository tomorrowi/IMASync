# IMA Sync

将本地目录（含 WPS 云盘同步目录或任意本地文件夹）中的文档与资料，单向镜像同步到腾讯 **IMA** 知识库的 Windows 桌面工具（v0.5.0）。

> **核心原则：本地目录单向控制 IMA，绝不允许 IMA 反向修改、覆盖或删除本地文件。**

---

## 核心特性

1. **多知识库 & 单库多目录管理**：可同时管理多个 IMA 知识库的同步任务，每个知识库支持绑定一个或多个本地目录，状态与删除保护彼此独立隔离。
2. **现代双主题桌面界面**：支持跟随系统 / 深色 / 浅色 / OLED 纯黑模式与 5 套主题强调色，内置 53 周同步活动热力图、可折叠侧边栏与半屏响应式布局。
3. **便捷的 IMA OpenAPI 凭证配置**：内置官网直达引导、剪贴板智能解析填入、本机 `~/.config/ima` 或 `IMA_OPENAPI_*` 环境变量一键导入，以及实时连通性验证。
4. **安全可靠的单向同步引擎**：Watchdog 实时监控 + 定时全量扫描 + 30 秒文件稳定性守卫 + 三元身份识别（改名/移动绝不重复上传）+ 六道防线删除保护（零自动删除、零静默覆盖）。
5. **系统托盘与开机自启动**：免管理员权限注册 Windows 开机自启动，支持最小化驻留系统托盘后台持续监控。
6. **隐私与安全隔离**：`Client ID` 与 `API Key` 仅加密存储在 Windows 凭据管理器（Credential Manager），配置导出不含任何密钥，日志自动脱敏并按 5 MB 自动轮转。

---

## 快速开始

### 方式一：直接下载 Windows x64 安装包 / 绿色便携版（推荐）

前往本仓库 **Releases** 页面下载最新构建产物：
- **标准安装版**：`IMA-Sync-Setup-<version>-win-x64.exe`（自动创建开始菜单与快捷方式，数据存于 `%LOCALAPPDATA%\IMASync`）
- **绿色便携版**：`IMA-Sync-Portable-<version>-win-x64.zip`（解压后双击 `IMA Sync.exe` 即用，内置 `portable.flag`，数据就近存于程序目录）

### 方式二：从源码运行（Python 3.11+）

```powershell
git clone https://github.com/tomorrowi/IMASync.git
cd IMASync
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m normsync
```

也可在配置好 `.venv` 后直接双击根目录的 `启动 IMA Sync.bat`。

---

## 首次使用步骤

1. **配置 IMA OpenAPI 凭证**：
   - 打开 **IMA Sync** → 进入「设置」→「IMA 凭证」。
   - 点击「前往 IMA 官网获取凭证 ↗」打开 [https://ima.qq.com/agent-interface](https://ima.qq.com/agent-interface) 扫码登录并生成 `Client ID` 与 `API Key`。
   - 复制后回到软件点击「从剪贴板智能填入」（若本机已通过 `ima-skills` / Claw 配置过，也可直接点击「一键导入本机配置」），再点击「保存并验证」。
2. **初始化知识库映射**：
   - 切换到「知识库」页，点击右上角 `+` 打开初始化向导，选择目标 IMA 知识库并添加一个或多个本地目录。
   - 核对双方差异预览清单（首次初始化严禁自动删除云端已有文件）后确认建库。
3. **开启自动同步**：
   - 回到「概览」页点击圆形主控按钮启动实时监控，即可自动同步新增文档。

---

## 自行打包 Windows x64 独立应用

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,build]"
.\packaging\build_win_x64.ps1
```

构建完成后将在 `release/` 目录生成：
- `IMA-Sync-Portable-<version>-win-x64.zip`（绿色便携版）
- 若本机已安装 [Inno Setup 6](https://jrsoftware.org/isinfo.php)，同步生成 `IMA-Sync-Setup-<version>-win-x64.exe` 安装程序。

推送 `v*` 格式 Tag（例如 `git tag v0.5.0 && git push origin v0.5.0`）时，GitHub Actions 会自动在 `windows-latest` 环境完成测试、x64 打包并发布到 Releases。

---

## 项目目录结构

```text
IMASync/
├── .github/workflows/       # GitHub Actions 自动化测试与 Windows x64 Release 流水线
├── assets/                  # 应用图标（app.ico）
├── packaging/               # PyInstaller .spec、Inno Setup 安装脚本与一键构建脚本
├── scripts/                 # 图标生成等辅助工具脚本
├── src/normsync/
│   ├── __main__.py          # GUI 启动入口（支持 --minimized）
│   ├── config.py            # 配置模型、安装/便携路径解析与跨机迁移
│   ├── credentials.py       # Windows Credential Manager 凭证管理与智能解析
│   ├── logging_utils.py     # 自动脱敏与轮转日志模块
│   ├── scanner/             # 本地目录扫描、流式 SHA-256 与稳定性守卫
│   ├── ima/                 # IMA OpenAPI 客户端与腾讯云 COS v5 直传
│   ├── db/                  # SQLite WAL 状态数据库与数据模型
│   ├── sync/                # 身份识别、六道删除保护、初始化对齐、Watchdog 与同步引擎
│   ├── system/              # Windows 开机自启动与单实例互斥锁
│   ├── ui/                  # 桌面主界面、双主题设计系统、弹窗与系统托盘
│   └── mvp_cli.py           # 命令行诊断与接口验证工具
├── tests/                   # 自动化单元测试与长期运行韧性测试
├── LICENSE                  # MIT 开源协议
└── README.md
```

---

## 安全与隐私说明

- `Client ID`、`API Key` 仅加密存储于本机 Windows 凭据管理器，绝不写入明文配置文件、代码或日志。
- 日志与数据库错误字段均经过正则 + 密钥注册双层脱敏过滤器处理。
- 仅调用腾讯 IMA 官方 OpenAPI（`/openapi/wiki/v1/*`），绝不读取客户端私有数据或窃取 Cookie。

## License

[MIT License](LICENSE)
