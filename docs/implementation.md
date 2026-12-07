# iContext V1 实施记录

依据 V1 开发基线，在现有 Markdown Skill 上增量开发。各阶段以隔离测试中的可观察结果验收。

| 阶段 | 文件与接口 | 验证 |
| --- | --- | --- |
| 核心 | `tools/knowledge_writer.py` 提供身份、摘要、候选写入、索引和旧资料迁移。Skill 只加载所需参考，使用同一候选协议。 | 并发指纹冲突、旧 Markdown、重建索引、路径和秘密过滤、六命令入口 |
| iCode | `tools/icode_readonly.py` 发现可用的工单和知识，只返回候选。Skill 按当前任务证据判断覆盖。 | 旧版本、事务错误、无 iCode 及证据来源 |
| 自动 | 队列负责领取、重试与覆盖记录。适配器验证宿主事件和 Transcript。Worker 通过已知只读 Runner 产生候选，写入统一走核心。 | 重复、截断、移动、故障恢复、真实退出与调度 |
| 归档 | 管理 CLI 负责有界补录与清理资格。退役以工程外快照及独立恢复验证为前提。 | 补录与清理分离、可恢复源码和清单 |

当前目录沿用 `.ai/handoff/` 和 `.ai/context/`。派生索引、身份和结项产物写在 `.ai/icontext/`。宿主能力以实测记录为准。

## 交付边界

- 核心 Skill 的六条命令独立运行。统一写入器复核文件指纹、工作区身份和允许的路径，保留旧版 Markdown 读取与显式迁移。
- 后台以 Codex 为首个实测宿主。项目授权绑定本地目录身份，并明确指定模型目的地。队列只保存处理状态和短期候选。结果必须通过统一写入器，随后才能推进已处理的 Transcript 检查点。
- iCode 只读接入复用安装目录的逻辑工单接口。已绑定的工单及工程文档按当前项目匹配，历史指针、外部路径和无法还原的工单不能自动证明覆盖。独立生成工程文档或快照时仍使用 iCode 原命令。
- 退役验收复核实际文件及 Git bundle。暂存改动和工作区改动分别恢复，备份目录限制为当前用户读取。已初始化的本地子模块可显式纳入备份，标准 Git LFS 对象从本地缓存读取并核验。仅在 reflog 中的提交、缺失对象或未核验的依赖会阻止退役就绪。

## 验证与审核

首轮在 macOS 上跑通 42 项测试。真实 Codex 验证、三端行为和未验证项见 [宿主归档能力](host-capabilities.md)。iCode 参考提交 `bf33546` 的实际只读入口另以临时 legacy 工单回读，storage v2 和 pending 失败由隔离测试覆盖。

独立审查覆盖会话越界、目录替换、模型目的地、归档完整性、退役备份及 iCode 证据归属。对跨任务、跨工程和持久化回放的问题加入回归验证。安装配置和 plist 在临时目录检验，宿主的现有全局配置不作为开发测试写入目标。

## 后续调整与验收

从本仓库根目录执行下列命令。测试使用临时工程、状态目录及队列。

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
sh -n install.sh
./install.sh --hooks all --with-compaction --dry-run
```

本轮在 macOS 和 Python 3.9.6 上通过 84 项测试。Shell 语法检查、安装预览、21 个 Python 文件的 3.9 语法解析和 10 份 Markdown 文档的本地链接检查均通过。

| 验收项 | 可观察结果 | 回归入口 |
| --- | --- | --- |
| 知识检索 | 旧目录与迁移后的同内容笔记只出现一次，删掉索引后可以重建。不同版本标明适用性，同主题分歧给出相关文档。 | `test_recall_acceptance.py` |
| 历史补录 | 按记录内会话 ID 或日期筛选。失败清单给出路径和原因，游标可以续跑，重复会话单独计数。预览不创建队列。 | `test_history_acceptance.py` |
| 压缩归档 | 安装预览中 Codex 和 Claude 均列出 `SessionEnd`、`PreCompact`。仅在工程开启压缩归档时入队，撤销开关后不入队。 | `test_compaction_install.py` |
| 结项与退役 | 源码、暂存区、子模块内容或结项文档变更后须重新复核并使用 `close`。备份可恢复但审查缺失时显示 `BACKUP_VERIFIED_REVIEW_REQUIRED`。备份失败时写入 `RETIRE_VERIFICATION_FAILED`，旧清单的 `READY_TO_RETIRE` 失效。 | `test_finalize_acceptance.py` |
| Git 恢复 | 隔离恢复使用生成的 bundle 验证子模块引用，包括仅在保留历史分支中的提交。LFS 对象按内容 SHA256 和大小回读，包含显式纳入的工作文件所需对象。缺失对象会中止备份发布。 | `test_retire_git_dependencies.py`、`test_retire_lfs.py` |
| iCode 结果 | 产物路径带回结项入口后，核验工程文档版本、工作清单中完成的工程章节和工单快照文件。草稿、阻塞项或找不到产物的操作记录为未核验或失败。 | `test_finalize_acceptance.py` |

退出与主动归档已分别检查。真实的 macOS 登录域会消费延迟任务，临时 LaunchAgent 已卸载。Codex 的两个原生主动归档入口均移动了日志，本次未观察到退出事件，使用按会话 ID 的补录入口可接续。Claude 的认证失败退出已入队，需可用登录态继续验证完成模型任务后的退出和跨宿主恢复。压缩归档目前验证到安装配置、真实接收脚本和隔离队列。见 [宿主归档能力](host-capabilities.md)。

在临时工程和临时数据目录执行了 iCode `bf33546` 的 `bak` 文件复制、清单生成和索引更新步骤，`latest` 及工单的 `backup_path` 均指向实际快照。iContext 回读核验了两个文件。修改其中一个快照文件后重新检查，结果从 `verified` 变为 `unverified`。iCode `doc` 为隔离产物验收，原生文档生成及模块文档快照的完整核验仍待实测。
