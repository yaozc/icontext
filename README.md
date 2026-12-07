# icontext

Agent Skill for task handoff, session resumption, and durable project knowledge.

`icontext` 是一个面向长任务的 Agent Skill。换会话前可以保存任务进度，接手时可以核对现场后继续，任务形成稳定结论后可以沉淀为长期工程知识。

## 安装

把包含 `SKILL.md`、`references/` 和 `tools/` 的整个 `icontext` 目录放入宿主的 Skills 目录。Claude Code 可放到 `~/.claude/skills/icontext/`，Codex 可放到 `~/.codex/skills/icontext/`。其他支持 Agent Skills 的宿主使用各自的 Skill 目录。所有宿主产生的文档统一保存在项目的 `.ai/` 下。

## 快速使用

在对话中输入下面的一条命令。Codex 使用 `$icontext` 前缀，Claude Code 等宿主使用 `/icontext`，也可以直接用自然语言描述操作。

| 命令 | 什么时候用 | 结果 |
| --- | --- | --- |
| `icontext handoff` | 当前任务还没完成，准备换会话或稍后继续 | 将有效决定、当前进度、验证证据、剩余工作和第一步写入项目的 `.ai/handoff/` |
| `icontext resume .ai/handoff/current-task.md` | 打开新会话，要从指定的交接记录继续 | 先核对工作区、关键文件和验证证据，再继续已授权的工作 |
| `icontext extract 串口重连排查` | 已形成值得长期保留的根因、决定或验证方法 | 将可复用结论提炼到项目的 `.ai/context/`。省略主题时从当前对话提取 |

接续时，把示例里的 `current-task.md` 替换为 `handoff` 返回的实际路径。在支持斜杠调用的宿主中，可用 `/icontext handoff` 等对应命令。也可以直接说「用 icontext 保存当前任务的交接」。

## 交接提醒

长任务到达可独立验收的阶段、纠正了目标或版本混淆，或到达你指定的节点时，Agent 可以评估是否值得交接。适合交接时，它会在进度更新中说明切换收益和接手后的第一步，并继续已授权的工作。保存材料或新建会话需要你的指令。

你可以说「做完回归测试再提醒」或「本任务不再提醒」。提醒规则在宿主加载 Skill 后生效。

详细规则见 [交接与恢复](references/handoff.md) 和 [长期总结](references/extract.md)。

## 项目知识与归档

现有手动路径继续适用。Codex、Claude Code 和其他支持 Agent Skills 的宿主共享同一项目目录。安装或软链须包含 `tools/`，写入工具需要 Python 3.9+ 和 POSIX 文件锁。模型在当前对话中判断和编写候选，写入工具校验权限范围、内容和版本后落盘。无法运行 Python 时，可按原来的路径手动保存 Markdown。

| 命令 | 结果 |
| --- | --- |
| `icontext recall 握手超时` | 找到相关知识和证据，按当前版本核验适用性 |
| `icontext archive` | 按任务保存必要的交接或长期知识 |
| `icontext finalize --mode pause` | 保存项目当前状态和恢复入口 |
| `icontext finalize --mode close` | 生成项目结项文档和清单 |
| `icontext finalize --mode retire` | 评估退役条件。明确指定工程外备份目录后可创建并验证备份 |

交接位于 `.ai/handoff/`，长期知识位于 `.ai/context/`。iContext 的索引和项目身份在 `.ai/icontext/`，结项文件在其中的 `archive/`。旧版 `.codex/handoff/` 和 `.codex/context/` 支持兼容读取。迁移可先预览，源文件和冲突保留。

下面的命令假定当前目录是项目根，`ICONTEXT_SKILL` 指向实际安装的 Skill 目录。重建索引和候选协议见 [统一写入](references/writing.md)。

```bash
python3 "$ICONTEXT_SKILL/tools/knowledge_writer.py" recall "握手超时"
python3 "$ICONTEXT_SKILL/tools/knowledge_writer.py" index
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" migrate --dry-run
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" migrate --apply
```

iCode 可选。把 `--skill-root` 指向实际受信任的 iCode 安装目录，必要时用 `--data-root` 指定另一个可读数据目录。候选来源需要按工单范围和源码版本核验。项目结项可引用已确认的 iCode 工单、文档和备份。需要生成工单文档或备份时，在显式授权后通过已安装 iCode 调用其原命令。

```bash
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" icode --skill-root /path/to/icode "握手超时"
```

## 自动归档

手动 Skill 可以独立使用。自动运行层目前面向 Codex CLI 和 Claude Code 的 `SessionEnd`。Codex 事件的结束原因记为 `unknown`。Antigravity CLI 可使用手动 Skill，当前没有注册它的会话结束 Hook。按普通回复结束触发的 `Stop` 不参与归档。宿主实测和可用降级见 [能力矩阵](docs/host-capabilities.md)。

启用时用当前环境执行合成探针，并为当前工程明确选择官方模型目的地。会话记录中的服务商标识无法证明原端点，使用自定义网关的会话也需重新授权归档目的地。要允许另一个宿主处理，使用 `configure --fallback-runner <宿主>`，备选宿主也须通过探针。受限环境或认证变化时可以继续手动归档。来源 Transcript 只读，候选经过基础凭据过滤，SQLite 保存队列、处理状态和待落盘的短期候选。

```bash
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" configure --project "$PWD" --agent codex-cli
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" probe-runner codex-cli
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" configure --project "$PWD" --allow-model --runner-destination codex-cli
"$ICONTEXT_SKILL/install.sh" --hooks codex-cli --dry-run
"$ICONTEXT_SKILL/install.sh" --hooks codex-cli
```

按 Codex 的 `/hooks` 提示核查并信任新安装的命令。安装和卸载仅在明确执行时更新配置。运行状态目录由 `ICONTEXT_STATE_DIR` 指定，否则使用 `$XDG_STATE_HOME/icontext` 或 `~/.local/state/icontext`。没有调度器时，手动运行 `drain` 消费到期任务。模型启动失败、资料缺失或写入冲突时，先查看队列状态再重试。撤销工程授权可运行 `configure --remove`。

Codex 和 Claude 可安装 `PreCompact`，并对当前工程单独开启。压缩事件进入同一个队列，原因是 `context_compaction`。撤销该工程的压缩归档使用 `configure --no-archive-on-compaction`。

```bash
"$ICONTEXT_SKILL/install.sh" --hooks codex-cli --with-compaction --dry-run
"$ICONTEXT_SKILL/install.sh" --hooks codex-cli --with-compaction
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" configure --project "$PWD" --archive-on-compaction
```

```bash
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" status --project "$PWD"
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" drain
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" retry <job-id>
"$ICONTEXT_SKILL/install.sh" --uninstall-hooks codex-cli --dry-run
```

## 历史补录与退役

历史补录支持 Codex 和 Claude 的离线 JSONL。从真实会话 ID 或 UTC 文件修改时间筛出小批候选。预览报告的 `scanned_files` 和 `identified_files` 是本批尝试读取身份的文件数和成功识别数。`failures` 逐项报告不可读路径及原因。增加 `--enqueue` 将匹配项送入同一队列，把返回的 `next_cursor` 交给 `--after` 继续下一批。重扫以内容检查点去重。Codex 原生主动归档后可用会话 ID 定向补录。人工复核会话要点和附件后，可用 `cleanup-check --reviewed` 更新清理资格，原会话文件保持原样。

```bash
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" import-history --agent codex-cli --from 2026-12-01 --limit 20
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" cleanup-check <job-id>
```

退役评估列出 Git 引用、需要授权补入的文件和子仓库。备份时显式指定已存在的工程外目录，`--include` 可多次选择必要的额外文件。工具从生成的 Git bundle 建立隔离副本，验证历史、引用和暂存区补丁，并核对恢复后的工作文件指纹。备份含 `source.bundle`、有改动时的 `staged.patch`、`workspace/` 及验证清单。恢复时可先把 bundle 克隆至空目录查看其历史和 HEAD，再从 `workspace/` 还原对应的工作文件和清单标记的删除。

结项文档记录的源码基线必须与退役时的源码一致，包含同一 HEAD 下的暂存区、工作区和已初始化子模块内容变化。旧文档仍可随源码备份，清单会报告缺口并返回 `BACKUP_VERIFIED_REVIEW_REQUIRED`。备份失败则记录 `RETIRE_VERIFICATION_FAILED`。重新核对源码后通过 `close` 更新文档，再执行退役备份。

使用 `--include-submodules` 可递归备份已初始化的 Git 子模块，并用隔离克隆核验保留历史中的父仓库引用。Git 备份也会收集保留引用、暂存区及已纳入工作文件所需的标准 LFS 对象，按 SHA256 和大小独立回读。未初始化的子模块、找不到的历史提交或 LFS 对象、超出扫描上限的历史均会阻断发布。LFS 数据从工程的本地 Git 缓存取得。

回读 iCode 产物时，可用 `--icode-backup <快照目录>` 核验已有工单快照，也可明确选择 `--include .icode_output` 将工单纳入当前备份。授权执行 iCode `doc` 或 `bak` 后，可通过 `--icode-results <结果.json>` 登记结果。结项工具会核对产物并在清单保留失败记录。 [结项与 iCode 结果协议](references/finalize.md)

```bash
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" finalize --mode retire --project "$PWD"
python3 "$ICONTEXT_SKILL/tools/archive_cli.py" finalize --mode retire --project "$PWD" \
  --backup-dir /path/to/existing-backup-directory --include local-build-notes.md
```

项目确认验收后，可把下列内容放入本工程的 `AGENTS.md`，仅对相关任务使用。

```markdown
## Engineering Knowledge
- Consult .ai/icontext/INDEX.md or use icontext recall when prior decisions, failures, or validation may affect the task.
- Verify historical findings against current code and environment.
- Preserve durable knowledge when it can help future work, using existing iCode artifacts when applicable.
```

开发验证使用隔离 fixture。

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```
