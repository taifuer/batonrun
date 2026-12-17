# BatonRun

BatonRun 是轻量级 Agent CLI 协作工具，支持 Codex CLI、Antigravity CLI（`agy`）、Claude Code 和 OpenCode。你与 Leader 确定目标，Leader 规划工作、调度一名或多名 Worker，并独立检查改动。遇到分歧时，Leader 汇总各方依据和可选方案，由你决定如何处理。

[协作演示](https://baton.taifua.com/) · [快速使用](https://baton.taifua.com/usage.html) · [CLI 手册](docs/cli-guide.md) · [发行版](https://github.com/taifuer/batonrun/releases)

## 快速安装

需要 Python 3.10+、Git 和已配置的 Worker CLI。Linux 和 macOS 可直接运行，Windows 使用 WSL 2。以下示例使用当前分支，在本终端即可运行。

```bash
git clone --depth 1 https://github.com/taifuer/batonrun.git
cd batonrun
export PATH="$PWD/bin:$PATH"
batonrun doctor
```

也可以安装到虚拟环境中。最后一步把可选的 Leader Skill 安装到 Antigravity。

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

回到项目目录，运行 `batonrun status` 就能找回任务号、最近一轮的结果和下一步命令。下面用 `t_00000001` 代表实现任务，验收命令在它的工作树中运行。

```bash
batonrun status
batonrun show t_00000001 --diff
batonrun check t_00000001 -- python3 -m unittest -v test_bridge
```

如果测试失败，可以直接查看失败输出，续聊修复，再按原参数复验。

```bash
batonrun show t_00000001 --check
batonrun resume t_00000001 -m "空答复被判成成功。请修复状态映射并补回归测试。"
batonrun show t_00000001 --diff
batonrun check t_00000001 --repeat
```

当前项目只有一个活动任务时，可用 `batonrun resume --latest -m "继续修复"`。有多个任务时，加 `-a codex` 缩小范围或指定任务号。

同一项目的多个 Codex 只读任务可用 `--permission read-only` 并行评审。并行改代码时用 `--worktree` 隔离。为同一批任务加 `--group release-1.2`，用 `batonrun tasks -C . --group release-1.2 --summary` 查看交付、验收、重连、耗时和提交清单。

一次性调研可加 `start --auto-done`。实现任务可用 `batonrun check t_00000001 --auto-done -- python3 -m unittest`，Worker 和验收都成功才自动结单。中断后用 `batonrun status t_00000001 --dirty-check` 查看工作树和最近的进度说明。

需要取舍时，Leader 提交检查结果、各 Worker 的意见和理由。确认采用后，执行 `batonrun status t_00000001 done --require-check`，该选项会核实这个任务最近一轮是通过的独立检查。长任务可在另一个终端用 `batonrun watch t_00000001` 查看阶段进展和本轮结果。定时汇报、错误恢复和模型选择见[使用手册](docs/cli-guide.md)。

## 本地数据与隐私

提示词、答复、命令参数和 Git 补丁以明文保存在本机，默认目录是 `~/.batonrun`。派工时，所选 CLI 会按它的账户与网络配置处理任务内容。旧安装可用 `batonrun doctor --permissions` 检查目录和文件权限。[数据流与权限说明](docs/cli-guide.md#本地数据与隐私)

## 许可证

BatonRun 源码和 Leader Skill 采用 [MIT 许可证](LICENSE)。
