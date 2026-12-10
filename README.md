# BatonRun

BatonRun 是轻量级 Agent CLI 协作工具，支持 Codex CLI、Antigravity CLI（`agy`）、Claude Code 和 OpenCode。你与 Leader 确定目标，Leader 规划工作、调度一名或多名 Worker，并独立检查改动。遇到分歧时，Leader 汇总各方依据和可选方案，由你决定如何处理。

[协作演示](https://baton.taifua.com/) · [快速使用](https://baton.taifua.com/usage.html) · [CLI 手册](docs/cli-guide.md) · [发行版](https://github.com/taifuer/batonrun/releases)

## 快速安装

需要 Python 3.10+、Git 和已安装、配置好的 Worker CLI。Linux 和 macOS 可直接运行，Windows 使用 WSL 2。在仓库根目录执行以下命令，最后一步会把可选的 Leader Skill 安装到 Antigravity。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
batonrun doctor
batonrun install-skill --target agy
```

## 使用示例

把下面两个路径换成本机的工具和项目目录，然后发给你的 Leader。

> `/path/to/batonrun` 是本机的 Agent CLI 协作工具。请先读它的 README，用里面的 `bin/batonrun` 指挥 Codex 接着上次的讨论，在 `/path/to/meeting-room` 的独立工作树实现会议室预约冲突检测。让 Claude Code 独立设计边界用例。你来检查改动、运行测试，两场之间要不要留 10 分钟换场由我决定。

Leader 用 `sessions` 找到原会话，首次独立派工用 `fork --worktree`，另一个 Worker 可用 `start --worktree` 领取独立任务。每项任务有自己的任务号、工作目录和会话。后续用对应任务号 `resume`。希望把回信写回原对话时，可以直接 `resume` 原会话 ID。

Worker 回复后，Leader 在实现任务的工作树中验收。把下面的任务号和测试命令换成项目实际使用的值。

```bash
batonrun show t_00000001 --diff
batonrun check t_00000001 -- python3 -m unittest -q test_booking
```

需要取舍时，Leader 提交检查结果、各 Worker 的意见和理由。确认采用后，执行 `batonrun status t_00000001 done --require-check`，该选项会核实这个任务最近一轮是通过的独立检查。长任务可在另一个终端用 `batonrun watch t_00000001` 查看阶段进展和本轮结果。定时汇报、错误恢复和模型选择见[使用手册](docs/cli-guide.md)。

## 本地数据与隐私

提示词、答复、命令参数和 Git 补丁以明文保存在本机，默认目录是 `~/.batonrun`。派工时，所选 CLI 会按它的账户与网络配置处理任务内容。旧安装可用 `batonrun doctor --permissions` 检查目录和文件权限。[数据流与权限说明](docs/cli-guide.md#本地数据与隐私)

## 许可证

BatonRun 源码和 Leader Skill 采用 [MIT 许可证](LICENSE)。
