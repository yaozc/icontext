# 宿主归档能力

本机版本为 Codex CLI 0.172.0、Claude Code 2.1.332、Antigravity CLI 1.5.21。真实模型探针仅用合成输入，在临时工程运行。Hook 接收和 Transcript 读取的 fixture 与原生宿主事件交付分开核验。

| 能力 | Codex CLI 0.172.0 | Claude Code 2.1.332 | Antigravity CLI 1.5.21 |
| --- | --- | --- | --- |
| 手动 Skill 与跨 CLI resume | Markdown 路径和回归 fixture 可用，跨三端真实恢复待测 | 同左 | 支持手动路径，真实恢复待测 |
| 会话结束 | 正常退出实测触发 `SessionEnd`。持久会话携带 Transcript 路径，`--ephemeral` 会话没有路径。结束原因均为 `other` | 临时配置的真实 CLI 在认证失败退出时仍触发 `SessionEnd`，成功入队。正常完成模型会话的退出待测 | 官方 Hook 无 `SessionEnd`，手动归档 |
| 会话压缩 | `--with-compaction` 安装后，通过隔离载荷验证工程开关与入队。真实压缩操作待测 | 同左 | 未注册 |
| 原生主动归档 | `codex archive <id>` 与临时 app-server 的 `thread/resume` → `thread/archive` 均实测移动日志，本次没有观察到 `SessionEnd`。使用按会话 ID 补录。TUI 和 App 的其他归档路径待测 | 官方事件未提供独立主动归档原因 | 官方 Hook 未提供此事件 |
| 离线 Transcript | 真实持久会话的身份、工程、用户消息与验证证据已读取。原生主动归档和存储移动分别实测 | 从临时配置的真实退出日志读取 21813 字节，确认工程、会话身份及合成提示 | 本版只支持手动使用，离线存储契约待验证 |
| 只读 Headless Runner | `--sandbox read-only`、关闭 Hook、shell 和外部搜索的合成隔离和 JSON 探针通过 | 原生 CLI 返回退出码 1 和 `Not logged in`。隔离 Runner 继续关闭 | `agy --print --json-schema` 存在，当前用户级 MCP 配置的单次运行隔离无法确认，继续使用手动路径 |
| 防递归 | Runner 环境标记并关闭 Hook，接收脚本拒绝内部事件 | 配置同一环境标记，真实隔离探针待通过 | 未启用 |
| 调度 | macOS 登录域实测临时独立 LaunchAgent，消费延迟到期任务并完成卸载。缺少调度器时手动 drain | 可用同一调度器，Runner 仍需独立授权和探针 | 未启用 |

Codex 的 `SessionEnd` 默认同步执行，事件接收脚本只解析输入和入队。无法知道具体动作时保留 `unknown`。Claude 的 `clear`、`resume`、`logout`、`prompt_input_exit` 仅表示会话生命周期变化。普通 `Stop` 和上下文压缩不能证明任务完成。

Codex 原生退出测试使用经预先审查的临时 `SessionEnd` 定义。持久会话退出码为 0，真实 Hook 入队为 `unknown`，成功读取源 JSONL，Worker 输出 `.ai/context/` 文档并推进到 171465 字节的检查点。主动归档实验使用独立临时 Codex 配置，两个入口均移动了合成 JSONL。没有观察到回调，因此对主动归档提供定向离线补录。

macOS 调度验收使用随机服务标签，在当前 `gui/<uid>` 域执行 `plutil -lint` 和 `launchctl bootstrap`。启动时有一个尚未到期的队列任务。原进程退出后，launchd 启动的 Worker 将任务推进到 `skipped` 并核验 324 字节检查点。随后执行 `bootout`，复查服务已经卸载。

- Codex 事件、配置及信任流程见 [Codex Hooks](https://learn.chatgpt.com/docs/hooks)。结构化输出见 [Codex CLI 示例](https://developers.openai.com/cookbook/examples/codex/build_code_review_with_codex_sdk)。
- Claude 事件和结束原因见 [Claude Code Hooks](https://code.claude.com/docs/en/hooks#sessionend)。配置加载与覆盖见 [Claude Code 设置](https://code.claude.com/docs/en/settings)。
- Antigravity 已公布的事件见 [Antigravity Hooks](https://antigravity.google/docs/hooks)，非交互和结构化输出见 [Antigravity CLI Headless](https://antigravity.google/docs/cli/headless/)。

在隔离工程复验时，分别记录原生退出、主动归档、Transcript 落盘时序及模型配置。使用 `archive_cli.py probe-runner <agent>` 保存当前可执行文件和版本的探针结果。若版本变化、宿主认证异常或隔离证据缺失，Worker 会保留失败状态，手动命令仍可运行。

执行过一次全新 Codex CLI 的只读接续测试。只提供临时工程、Skill 和合成交接文档，真实 CLI 确认了 Git 分支及笔记所写第一步。Claude 和 Antigravity 的真实跨宿主接续仍待测。

实测过一次 Codex 真实模型归档。合成的 1,016 字节 JSONL 经 Hook 接收脚本、SQLite 队列和 Codex CLI 0.172.0 返回候选，写入 `.ai/context/`，Worker 校验文件指纹后推进检查点。该过程从测试脚本发送 `SessionEnd` 载荷。
