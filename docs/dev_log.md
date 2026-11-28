# IMA Sync 开发日志

## 2026-11-26 — 第一阶段：技术调研完成
- 完成腾讯 IMA OpenAPI（`/openapi/wiki/v1/*`）公开生态与社区实践交叉核实。
- 明确 API 能力边界：查询知识库、查询文件列表、文件上传链路（`create_media` → COS → `add_knowledge`）具备高置信度证据；文件夹创建、改名、移动、原位更新、删除缺乏官方公开确认，需实测并做好“待人工处理清单”保底设计。
- 确定分层架构与渐进式路线（优先方案 C：OpenAPI + 人工协同保底）。
- 创建独立测试知识库 `NormSync_Test` 用于联调验证。

## 2026-11-26 — 第二阶段：最小可行性验证（MVP）开发启动
- 建立模块化项目目录结构（`src/normsync/{scanner,ima}`、`tests/`、`docs/`）。
- 凭证安全管理采用 Windows Credential Manager（`keyring`），严禁明文入库。
- 实现自动脱敏日志过滤器（`logging_utils.py`），确保密钥与临时 COS 令牌永不落盘。
- 实现纯 Python 腾讯云 COS v5（`q-sign-algorithm=sha1` + `x-cos-security-token`）直传上传器，避免额外重量级 SDK 依赖。
- 实现 `mvp_cli.py` 供本地实测 `NormSync_Test`，并限制测试阶段仅允许向 `NormSync_Test` 上传。

## 2026-11-26 — 第二阶段实网验证通过 & 第三阶段：同步引擎开发启动
- `NormSync_Test`（`ima_kb_demo_001`）实网联调一次性通过，测试 PDF 成功完成三步上传并入库。
- 实测核实关键接口事实：`get_knowledge_list` 返回 `media_id`、`title`、`parent_folder_id`、`media_type`，且根目录 `folder_id` 等于 `knowledge_base_id`；`get_media_info` 不含解析状态字段。
- 启动第三阶段：实现 SQLite WAL 状态库、文件稳定性守卫、三元身份变化识别、六道防线删除保护、首次初始化对齐、Watchdog 实时监控与同步引擎。

## 2026-11-26 — 第四阶段：Windows 图形界面完成
- 实现 `src/normsync/ui/controller.py`（线程安全业务控制器、配置持久化与跨机导出/导入迁移）。
- 实现 `src/normsync/ui/dialogs.py`（文件详情弹窗 + 关闭确认弹窗 + 首次初始化向导）。
- 实现 `src/normsync/ui/app.py`（Windows 11 高 DPI 主窗口、实时状态与指标卡片、差异与待人工处理清单、全部跟踪文件、脱敏同步日志）。

## 2026-11-26 — 第五阶段：长期运行与异常恢复加固完成
- 修复 Windows 11 批处理脚本编码/换行符问题、高 DPI 按钮裁切问题及异步线程异常回调闭包问题。
- 在 `AppController` 增加新文件 30 秒稳定期自动复检机制，放入新文件后无需等待定时扫描即可自动上传。
- 在 `SyncEngine` 增加上传后回查重试机制（默认 3 次）与延迟可见防重传保护（保留 `media_id` 转入 `MANUAL_REQUIRED`，稍后一键远程核对消项）。
- 完成第五阶段 11 项长期运行与异常恢复自动化测试套件（`tests/test_phase5_resilience.py`）。

## 2026-11-26 — v0.3.0 界面升级与系统集成（深色/浅色双主题 + 系统托盘 + 开机自启动）
- 引入 `customtkinter`、`pystray`、`Pillow`，实现极简圆角卡片与深色/浅色双主题热切换（含 Windows 11 原生深色标题栏与 `ttk.Treeview` 深度主题适配）。
- 新增 `src/normsync/system/autostart.py`（基于 `HKCU\...\Run` 免管理员权限开机自启动，支持 `--minimized` 静默启动到托盘）。
- 新增 `src/normsync/ui/tray.py`（Windows 系统托盘驻留与右键快捷菜单）。

## 2026-11-27 — v0.4.0 品牌升级为 IMA Sync & 多知识库/多目录管理
- 软件名称全面统一为 `IMA Sync`，全面将同步目录抽象升级为通用「本地目录」，同时兼容 WPS 云盘本地目录与任意本地文件夹。
- 扩展 `SyncConfig` 引入 `KbSyncTask`，支持配置多个 IMA 知识库同步任务，且每个知识库可绑定多个本地目录。
- 新增 53 周同步活动热力图、可折叠侧边栏与桌面半屏轻量响应式布局。

## 2026-11-28 — v0.5.0 开源发布与 Windows x64 独立应用打包
- 统一全软件 `IMA` 品牌大写规范，重构「设置」页为 5 个分类子页并全局修复高分屏鼠标滚轮速度。
- 新增 IMA OpenAPI 凭证状态检测、官网引导、剪贴板智能识别填入、本机 `~/.config/ima` 与环境变量一键导入及在线连通性校验。
- 修复凭证热更新、运行态参数热生效、日志轮转（`RotatingFileHandler`）与多目录空盘熔断边界问题。
- 新增 Windows x64 打包配置（PyInstaller + Inno Setup 安装包 + 便携 ZIP）及 GitHub Actions 自动发布流水线。
