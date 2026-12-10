# BatonRun

BatonRun 是轻量级 Agent CLI 协作工具，支持 Codex CLI、Antigravity CLI（`agy`）、Claude Code 和 OpenCode。你与 Leader 确定目标，Leader 规划工作、调度一名或多名 Worker，并独立检查改动。遇到分歧时，Leader 汇总各方依据和可选方案，由你决定如何处理。

[协作演示](https://baton.taifua.com/) · [快速使用](https://baton.taifua.com/usage.html) · [CLI 手册](docs/cli-guide.md) · [发行版](https://github.com/taifuer/batonrun/releases)

## 快速安装

需要 Python 3.10+、Git 和已配置的 Worker CLI。Linux 和 macOS 可直接运行，Windows 使用 WSL 2。克隆正式版后即可检查本机环境。

```bash
git clone --branch v0.3.0 --depth 1 https://github.com/taifuer/batonrun.git
cd batonrun
./bin/batonrun doctor
```

要安装为 `batonrun` 命令，可在仓库根目录执行以下命令。最后一步把可选的 Leader Skill 安装到 Antigravity。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
batonrun doctor
batonrun install-skill --target agy
```

## 使用示例

把下面两个路径换成本机的工具和项目目录，然后发给你的 Leader。

> `/path/to/batonrun` 是本机的 Agent CLI 协作工具。请读它的 README，用 `bin/batonrun` 指挥 Codex 在 `/path/to/agent-bridge` 完成一个能调用 Codex 和 Claude Code 的协作 CLI。先查两家的输出事件，再设计统一的会话号、状态和答复字段。让 Claude Code 复核空答复用例，你在实现工作树独立验收。

全新任务用 `start --worktree`。接着已有讨论另开工作线时，Leader 用 `sessions` 找到原会话，首次派工用 `fork --worktree`。每项任务有自己的任务号、工作目录和会话，返工用对应任务号 `resume`。

Worker 回复后，Leader 在实现任务的工作树中验收。把下面的任务号和测试命令换成项目实际使用的值。

```bash
batonrun show t_00000001 --diff
batonrun check t_00000001 -- python3 -m unittest -v test_bridge
```

需要取舍时，Leader 提交检查结果、各 Worker 的意见和理由。确认采用后，执行 `batonrun status t_00000001 done --require-check`，该选项会核实这个任务最近一轮是通过的独立检查。长任务可在另一个终端用 `batonrun watch t_00000001` 查看阶段进展和本轮结果。定时汇报、错误恢复和模型选择见[使用手册](docs/cli-guide.md)。

## 本地数据与隐私

提示词、答复、命令参数和 Git 补丁以明文保存在本机，默认目录是 `~/.batonrun`。派工时，所选 CLI 会按它的账户与网络配置处理任务内容。旧安装可用 `batonrun doctor --permissions` 检查目录和文件权限。[数据流与权限说明](docs/cli-guide.md#本地数据与隐私)

## 许可证

BatonRun 源码和 Leader Skill 采用 [MIT 许可证](LICENSE)。
