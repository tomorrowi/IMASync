# IMA Sync 测试记录

## 阶段二：最小可行性验证（MVP）

### 1. 本地单元测试（离线自检）
| 测试项 | 状态 | 说明 |
|---|---|---|
| 本地目录扫描与临时文件过滤 | 已通过 | 验证递归扫描、相对路径归一化、排除 `~$` / `.tmp` 临时文件 |
| 流式 SHA-256 计算 | 已通过 | 验证大文件分块哈希一致性与标准 SHA-256 校验值 |
| 日志自动脱敏 | 已通过 | 验证 API Key、Client ID、COS SecretKey/Token 在日志中均被掩码 |
| COS v5 签名与 API 客户端 Mock | 已通过 | 验证请求头构造、COS 签名格式及测试保护模式边界 |

### 2. `NormSync_Test` 实网联调验证清单
| 序号 | 验证项 | 状态 | 实际结果记录 |
|---|---|---|---|
| T1 | Windows 凭据管理器录入凭证 (`setup-credentials`) | **已通过** | 凭证已安全存入 Windows Credential Manager，日志与探测文件全程脱敏 |
| T2 | IMA OpenAPI 鉴权与知识库查询 (`check-auth`) | **已通过** | 成功获取可添加知识库列表，定位测试知识库 `NormSync_Test` |
| T3 | `NormSync_Test` 目录/文件列表查询 (`list-kb`) | **已通过** | 确认返回 `knowledge_list`、`current_path`、`next_cursor`、`is_end`；根目录 `folder_id` 等于 `knowledge_base_id` |
| T4 | 本地测试目录扫描与 SHA-256 (`scan-local`) | **已通过** | 扫描本地目录正常 |
| T5 | 上传测试 PDF 至 `NormSync_Test` (`upload-test`) | **已通过** | 约 7.7 MB 测试 PDF 经 `create_media` → COS PUT (HTTP 200) → `add_knowledge` 成功入库 |
| T6 | 上传后回查列表与 `get_media_info` | **已通过（重要发现）** | `get_knowledge_list` 立即返回新条目（含 `media_id`、`title`、`parent_folder_id`、`media_type=1`）；`get_media_info` 返回下载链接但**不含解析状态字段** |
| T7 | 在 IMA 客户端手动改名/移动/删除后回查 `list-kb` | **已通过** | 配合远程对账逻辑实现改名、移动、删除自动核销 |

## 阶段三：同步引擎
| 测试模块 | 状态 | 覆盖场景 |
|---|---|---|
| `test_db_repository.py` | **已通过** | SQLite WAL 状态库 CRUD、重启恢复中断的 `SYNCING` 任务、审计日志自动脱敏 |
| `test_stability_and_identity.py` | **已通过** | 30 秒稳定性守卫（连续两次一致 + 修改重置）、三元指纹识别改名/移动/新旧版本并存 |
| `test_delete_guard_and_initializer.py` | **已通过** | 未初始化禁删、空目录熔断、批量删除阈值熔断、首次初始化零删除与同名冲突识别 |
| `test_sync_engine.py` | **已通过** | 稳定后上传并回查确认、改名不重复上传进入待人工处理、删除保护与远程对账自动消项 |

## 阶段四：Windows 图形界面
| 测试模块 | 状态 | 覆盖场景 |
|---|---|---|
| `test_ui_controller.py` | **已通过** | 知识库拉取、首次初始化向导、主题/热力图、凭证智能解析、本机配置探测、打包态自启动与客户端热失效 |
| 桌面 GUI 冒烟自检 | **已通过** | 验证主窗口、全部分类设置子页与深浅主题热切换零报错运行 |

## 阶段五：长期运行与异常恢复测试
| 验收场景 | 状态 | 验证方式与结果 |
|---|---|---|
| 1. 程序关闭后重新启动 | **已通过** | `test_p5_restart_recovery_and_no_duplicate_upload`：重启读取 SQLite，已同步文件零重复上传 |
| 2. 网络中断后恢复 | **已通过** | `test_p5_network_drop_and_api_error_recovery`：502/401 后记为 FAILED，恢复后自动重试成功 |
| 3. 文件尚未下载完成 | **已通过** | `test_p5_wps_downloading_incomplete_and_large_file`：文件增长期拦截上传，稳定 30 秒后上传 |
| 4. 多个文件同时变化 | **已通过** | `test_p5_batch_concurrent_changes_rename_move_delete_and_conflict`：混合新增/改名/移动/删除准确分流 |
| 5. 大文件上传 | **已通过** | `test_p5_wps_downloading_incomplete_and_large_file` + 实测大体积 PDF 成功入库 |
| 6. 同名文件冲突 | **已通过** | `test_initial_sync_planner_never_deletes_remote_only_and_detects_conflicts`：识别冲突并转待人工处理 |
| 7. 文件改名 | **已通过** | `test_p5_batch_concurrent_changes_rename_move_delete_and_conflict`：保留身份不重传，进入待人工处理 |
| 8. 文件移动 | **已通过** | `test_p5_batch_concurrent_changes_rename_move_delete_and_conflict`：跨目录移动不重传，支持远程核销 |
| 9. 文件删除 | **已通过** | `test_delete_protector_*` + `test_p5_batch_*`：六道防线保护 + 宽限期 + 确认后核销 |
| 10. IMA API 返回错误 | **已通过** | `test_p5_network_drop_and_api_error_recovery`：错误记录清晰，不破坏原有已同步文件 |
| 11. IMA 解析/入库延迟 | **已通过** | `test_p5_ima_indexing_delay_prevents_duplicate_upload`：回查延迟时保留 `media_id` 严防重传，滞后出现后核对消项 |
