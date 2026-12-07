# BatonRun 使用手册

BatonRun 是轻量级 Agent CLI 协作工具，支持 **Codex CLI (`codex`)**、**Antigravity CLI (`agy`)**、**Claude Code (`claude`)** 和 **OpenCode (`opencode`)**。

- **只管工具层，不触碰账号鉴权**：前提是宿主机已安装并登录/配置好对应 CLI，授权与使用边界由用户自行决定。
- **零第三方依赖**：纯 Python 3.10+ 标准库实现（SQLite WAL + `subprocess` 进程组管理 + Git 增量快照）。
- **工作目录**默认是目标项目目录。创建任务时可在 `start` 或 `fork` 加 `--worktree`，让 worker 在独立工作目录中修改文件。后续 `resume` 沿用该任务的目录。
- **跨项目任务表**在 `~/.batonrun/state.db` 记录项目、任务和正在使用的 CLI 会话 ID，每轮日志和 diff 保存在同一数据目录下。可用 `BATONRUN_HOME` 指定数据目录。

---

## 快速安装

需要 Python 3.10 或更高版本、Git，以及至少一个已配置的 worker CLI。进程组和文件锁使用 POSIX 接口。Windows 用户请在 WSL 2 的 Linux 环境内安装 BatonRun、Git 和 worker。

在仓库根目录或解压后的源码包中创建虚拟环境并安装。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
batonrun doctor
```

普通安装用 `python -m pip install .`。下载了发行版 wheel 时，可在虚拟环境中执行 `python -m pip install ./batonrun-0.1.0-py3-none-any.whl`。开发时也可以把仓库的入口直接放进 `PATH`。

```bash
mkdir -p "$HOME/.local/bin"
ln -s "$(pwd -P)/bin/batonrun" "$HOME/.local/bin/batonrun"
batonrun doctor
```

`pip install .` 和 wheel 安装也包含 Leader Skill。`batonrun doctor --auth` 可额外调用原生 CLI 的登录状态、OpenCode 凭据列表或 agy 配额查询，只显示检查状态与退出码。OpenCode 可以在没有保存凭据时使用部分内置免费模型。

可选：安装配套的 Leader Skill 到本机 `agy`（或 `claude` / `codex` / `opencode` / `all`）：

```bash
batonrun install-skill --target agy
```

升级 BatonRun 后，重新对正在使用的 Leader 执行一次 `install-skill`，以同步本机的 Skill 副本。Codex 用户运行 `batonrun install-skill --target codex`。

### 本地数据与隐私

`sessions` 和 `read` 读取本机历史。`start`、`resume`、`fork` 会把提示词交给所选 worker，摘要交接还会传入所选报告。`--auto-seed` 包含目标工作树近期的提交信息。数据随后流向哪里，取决于原生 CLI 的模型、账户和网络配置。Google 允许其他 agent 通过官方 headless CLI 调用 agy，个人额度共享和通用模型代理另受限制。[Antigravity 官方 FAQ](https://antigravity.google/docs/faq/)

状态库以明文保存任务提示词、答复和命令参数。每轮的原始输出和 Git 补丁也可能包含项目内容。agy 和 OpenCode 通过原生进程参数接收提示词，即使用 `--prompt-file` 也应考虑同机查看进程参数的权限。分享日志或在公开 Issue 中粘贴输出前，请检查其中的凭据、会话标识和私有代码。

请将 `BATONRUN_HOME` 指向个人专用目录。新建状态目录使用 `0700`，状态库、日志和答复使用 `0600`。升级后运行 `batonrun doctor --permissions` 可检查已有安装。它检查文件模式，最多列出 10 个需要复核的相对路径。有待复核项时退出码为 1。确认是自己专用的目录后，可先执行 `chmod go-rwx "$HOME/.batonrun"` 限制目录访问。使用自定义状态目录时替换该路径。对报告中的旧文件或目录逐项收紧权限后可再次检查。工作树内项目文件保留各自的权限。

---

## 典型工作流（以 `agy` 做 Leader、`codex` 做 Worker 为例）

Leader 负责规划、编排和验收。需要多名 Worker 时，给每项工作分别运行 `start` 或 `fork`，保存各自的任务号。并行改文件时使用独立工作树。Leader 可通过 `show <任务号> --last` 收集各方意见，在实现任务的工作树运行 `check`。若多个工作树都产出了代码，先整合需要的改动，再在最终工作树验收。遇到兼容性或范围取舍，把备选方案、证据和建议交给用户决定。

使用配套 Skill 时，可以直接对 Leader 说「继续这个项目上次的任务，让 agy 实现，你来检查」。Leader 会按项目和指定的 worker 查找活动任务。匹配到一个可续聊的任务就沿用它，有多个候选时会列出供你选择。

对已有的 agy 会话，可以按你希望回信出现的位置选择操作。

| 你想做什么 | Leader 使用的命令 |
| --- | --- |
| 看看之前聊了什么 | `batonrun read <会话ID> --agent agy`，只读本地历史 |
| 把问题和回信留在原对话 | `batonrun resume <会话ID> --agent agy -C . --permission read-only -m "请复核这次修改"`，下一轮用返回的任务 ID |
| 自己继续用原窗口，同时让 worker 单独工作 | `batonrun fork --agent agy -C . --from <会话ID> -m "实现这个任务"`，之后用 `batonrun resume <任务ID> -m "继续"` |

可以用 `batonrun sessions --agent agy -C .` 按项目找会话 ID。原窗口可以保持打开，同一会话两边轮流发消息。用 `--permission read-only` 续聊也会写入对话历史。已登记的 agy 任务可用 `batonrun resume <任务ID> --model gemini-4-neon-xhigh --effort xhigh --permission read-only -m "请复核这次修改"` 指定 Neon xhigh。agy 的 `fork` 会把原对话摘要带入新会话。需要同时改文件时，在首次 `fork` 或 `start` 加 `--worktree`，为 worker 创建独立工作目录。

1. **检查本机已就绪的 CLI**：
   ```bash
   batonrun doctor
   ```

2. **列出或读取已有 Codex 会话（零模型调用，直接清洗本地 JSONL）**：
   ```bash
   batonrun sessions --agent codex --project /path/to/your-repo
   # 将列表中选定的会话 ID 填入下行
   session_id='YOUR_CODEX_SESSION_ID'
   batonrun read "$session_id" --agent codex
   ```

3. **Fork 已有会话并派发第 1 轮任务（不污染原对话，自动记录新 `thread_id`）**：
   ```bash
   batonrun fork \
     --agent codex \
     --project /path/to/your-repo \
     --from "$session_id" \
     --permission write \
     --prompt "基于前面确定的方案，实现 xxx 模块并补充单元测试"
   ```
   （若希望独立分支隔离改动，加上 `--worktree` 或 `--worktree feat/my-branch`。）

4. **独立验收（查看真实 diff 并运行项目测试）**：
   ```bash
   batonrun show t_xxxxxxxx --diff
   batonrun check t_xxxxxxxx -- pytest -q
   ```

5. **发现问题，续跑同一新会话返工（无需手记新 `thread_id`）**：
   ```bash
   batonrun resume t_xxxxxxxx --prompt "单测 test_foo 失败，请修复边界条件..."
   ```

6. **跨项目查看与收尾**：
   ```bash
   batonrun tasks
   batonrun status t_xxxxxxxx --set done --require-check --note "已复核改动，项目测试通过"
   ```

`show --diff` 比较本轮开始和结束时的工作区内容，新文件和二进制文件也使用 Git 补丁格式。子模块或直接 clone 进项目的嵌套仓库有内部改动时，会列出受影响的仓库，并用 `evidence_status=partial` 说明父仓补丁的覆盖范围。即使嵌套仓库损坏，也会尽量保留父仓其他文件的补丁。worker 成功后若 Git 证据收集失败，结果会保留 worker 的状态、会话和日志，用 `evidence_status=unavailable` 与警告说明原因。

### 长任务和多轮交接

| 场景 | 用法 |
| --- | --- |
| 从另一个终端看进度 | `batonrun progress --latest -C . --json` 选中项目中唯一的 active 任务，可加 `--agent codex`。多个候选时用 `batonrun list -C .` 选任务号。`show/inspect` 同样支持 `--latest`。进度包含工具运行秒数、总剩余时间 `remaining_sec` 和累计重连数 `reconnect_count` |
| 看 worker 最终答复 | 派工加 `--json --compact` 取得 420 字符预览和完整回复的文件路径 `last_md`，无文件时为 `null`。用 `batonrun show <任务号> --last` 读全文，或加 `--json` 取正文和轮次。默认跳过独立 `check`，`--turn N` 精确选轮。旧任务可回退到数据库中的成功回复 |
| 为长任务设时限 | `--timeout 1800` 限制等锁、派工准备和 worker 执行的总时长，进程清理和证据整理可能稍后结束。`--lock-wait 10` 单独限制等锁时间。`--idle-timeout 300` 可在 stdout 和 stderr 都安静 300 秒时结束 worker，默认关闭 |
| 给当前轮次加时间 | `batonrun extend <任务号> --turn 2 --add 900 --tool-idle-timeout 600` 原子更新两个时限。总时长增量并发累加，阶段阈值取最近一次对该阶段的设置。可以只改阶段阈值，0 关闭该阶段的限制。普通 `check` 只有工具阶段 |
| 程序中断后接回 | `progress` 或 `show` 会识别 `interrupted` 轮次。确认日志和工作区后，用 `resume <原任务号>` 续到已登记的原生 ID。fork 需取得不同的子 ID 才可续跑 |
| 结单后复盘或返工 | 对已完成任务，`resume --permission read-only` 保留 `done`，写入模式自动重开。`--reopen` 可显式重开。任务使用登记时的 worker 和工作目录 |
| 用摘要开一个新阶段 | `fork --seed-summary design.md --seed-summary review.md` 按传入顺序拼接，以文件名标出各段。手工摘要默认合计 32,000 个字符，包含文件名标题与分隔符。超出时整次派工报错，可调 `--seed-max-chars`。自动生成的上下文默认仍为 12,000 个字符 |
| 自动生成交接内容 | `fork --auto-seed --seed-max-chars 6000` 创建独立原生会话，使用最近成功的 worker 答复和目标工作树最近 3 条 Git 提交。未纳管的会话读取原生历史尾部，agy 检查当前分支。最近一轮失败或没有可用答复时可提供已复核的 `--seed-summary`。原生 fork 在已知单会话文件超过 256 KiB 或工作轮数超过 3 轮时给出提示，仍执行原生 fork |

共用 BatonRun 状态目录的 worker 和 `check` 会在同一工作树内排队。编辑器或其他进程在此期间写入的内容也会出现在本轮差异里。需要把改动归到单一 worker 时，首次派工加 `--worktree`。

长任务的进度和续时记录保存在每轮日志旁，轮询进度无需写入 SQLite。`status --set` 会更新任务数据库。若别的进程持续持有数据库写锁约 1 秒，命令会返回可重试的锁冲突错误。

后台派工时，给 `start` 或 `fork` 加 `--task-id-file PATH`。工作目录锁就绪、首轮登记后，该文件就会出现，内容是一行任务号。每次派工使用独立的新路径，已有文件会保留并报错。父目录须已存在。下例把任务号和最终 JSON 放在同一个临时目录中。

```bash
run_dir=$(mktemp -d)
batonrun start -a codex -C . --prompt-file review.md --permission read-only \
  --task-id-file "$run_dir/task.id" --json --compact >"$run_dir/result.json" &
```

提示词含 Markdown、代码或 shell 变量时，可以用 `--prompt-file` 读取文件，也可以从标准输入传入。下面的单引号让反引号和 `$PATH` 原样到达 worker。

```bash
batonrun start -a codex -C . --permission read-only --prompt-file - <<'TASK'
请检查 `README.md` 里的安装步骤，确认 $PATH 示例是否适用于 bash。
TASK
```

`progress --json` 的 `phase` 为 `tool` 或 `reasoning`，后者表示当前没有已报告的活动工具。`idle_elapsed_sec` 从最近收到输出字节时起算，启动后尚无输出时从执行开始起算。`idle_timeout_sec` 是本阶段生效的阈值，`idle_remaining_sec` 是距阶段超时的秒数。改阈值会沿用已静默的时间。已关闭的倒计时、旧记录的未知时间或已结束的轮次显示 `null`。在执行中的有限总时限剩余 90 秒以内，`near_timeout` 为真。

`last_activity` 是最多 160 个字符的单行预览，完整输出保留在日志中。正常运行的 worker 定期原子保存进度。读取旧记录或损坏的快照时，使用 stdout 末尾 64 KiB 和 stderr 末尾 4 KiB，`truncated=true` 表示计数只覆盖窗口。排查查询耗时可以运行 `batonrun progress <任务号> --timings --json`。stderr 单独输出命令总耗时、数据库访问和中断恢复的毫秒数，stdout JSON 可照常解析。`tasks/list`、`status` 和 `show/inspect` 也支持此选项。

同一个任务的每次 `resume` 沿用已登记的原生会话。Leader 读取 worker 的结果和 diff，运行项目的验收命令，再把失败用例或下一步要求作为下一轮 prompt 发回。worker 的 `ok` 表示这轮调用成功。Leader 按约定标准验收，涉及方案取舍时汇总依据，交由用户决定。`batonrun status <任务号> done --require-check` 会原子核对最近一轮是通过的独立 `check`，也可以写成 `status <任务号> --set done --require-check`。之后只要又派了一轮 worker，就要重新检查才能用此选项结单。纯文档审阅等手工验收可以用 `status <任务号> done --note "验收依据"`。

**静默和宽限。** Codex 深度推理时可能连续 3–5 分钟没有输出，单条测试命令也可能安静数分钟。可以用 `--tool-idle-timeout 480 --reasoning-idle-timeout 600` 分别设置工具运行中、没有已报告工具时的阈值。任一阶段未指定则沿用 `--idle-timeout`，显式传 0 可单独关闭。普通 `check` 属于工具执行。派工时加 `--grace-on-active 300`，最近 30 秒有工具完成且仍有工具在跑时，会在总时限的最后 120 秒自动宽限一次；若在截止时才满足近期完成条件，也可取得这一次宽限；`progress` 的 `grace_applied` 和本轮警告会记录结果。超过静默阈值仍会退出。超时原因分别为 `total`、`idle`、`tool_idle`、`reasoning_idle`。

**错误与恢复。** Codex 主动重连后，如果正常退出、收到 `turn.completed` 和最终答复，重连记录进入 warnings。缺失完成信号、未恢复的重连、原生失败或冲突的会话 ID 会保留失败状态。查看 `progress`、`show --turn N --diff` 和原始日志，确认已执行到哪一步，再用 `resume <任务号>` 发送剩余要求。超时和中断前的文件改动可能已经生效。缺少已验证会话 ID 时，需根据证据另开任务。

`usage` 保留供应商原始字段，`usage_context` 标出来源与可确认的统计范围。`provider_unspecified` 表示无法据此计算本轮增量或费用。

agy 有时会在某个工具调用被拒后以退出码 0 结束，却没有给出最终答复。BatonRun 将这种空答复标为 `no_reply`，派工命令返回 1。会话 ID、警告和本轮文件变更仍可查看，Leader 可以先检查已完成的操作，再决定是否续聊。

若 agy 的日志提示某条命令需要授权，可在续聊时传 `--extra-arg=--settings --extra-arg=/绝对路径/settings.json`，让这一轮读取包含所需 `permissions.allow` 规则的设置文件。[agy 无界面模式文档](https://antigravity.google/docs/cli/headless/)

首次打开旧数据库时，BatonRun 会保留历史记录并修正重复轮号。发生过冲突的记录会显示提示，已被旧版本覆盖的日志内容无法还原。

---

## 四大 CLI 适配矩阵

| `--agent` | 非交互执行 | 会话 Fork | 会话 Resume | 本地会话读取 (`sessions` / `read`) |
| :--- | :--- | :--- | :--- | :--- |
| `codex` | `codex exec --json -o ... -` | 原生 `codex exec fork` | `codex exec resume` | `~/.codex/sessions/**/*.jsonl`（含写锁状态提示） |
| `claude` | `claude -p --output-format stream-json --verbose` | 原生 `--resume <ID> --fork-session` | `--resume <ID>` | `~/.claude/projects/*/*.jsonl` |
| `opencode` | `opencode run --format json` | 原生 `--session <ID> --fork` | `--session <ID>` | OpenCode 2.x 的 `opencode.db`（已验证 2.4.3）及旧版 `storage/` JSON 历史 |
| `agy` | `agy -p --output-format stream-json` | 将有效历史摘要注入新会话，也可传入 `--seed-summary` | `--conversation <ID>` | 优先读取 `conversations/<ID>.db` 的有效分支（已实测 1.5.22），旧版兼容文本日志 |

`start`、`fork` 和 `resume` 都接受 `--model` 和 `--effort`。省略时使用原生 CLI 的会话或配置默认值，具体可用档位由所选模型决定。

查看 `progress --json` 或 `show --turn N --json` 时，`requested_model`、`requested_effort` 记录本轮显式参数，`effective_model`、`effective_effort` 记录原生 CLI 对本轮的报告。两个 `effective_*_source` 字段标出各自的来源。Codex 可从与本次派工匹配的本地 `turn_context` 取得这些值。OpenCode 2.x 可按本轮事件中的会话号和消息号读取对应回复的模型与 variant。缺乏可核实信息的字段显示 `null`。

| Worker | 示例 | 本轮传给原生 CLI 的参数 |
| --- | --- | --- |
| Codex | `--effort high`，可另加 `--model` | `-c 'model_reasoning_effort="high"'`，指定模型时加 `-m` |
| agy | `--model gemini-4-neon-xhigh --effort xhigh` | `--model` 和 `--effort` |
| Claude Code | `--model sonnet --effort high` | `--model` 和 `--effort` |
| OpenCode 2.x | `--model opencode/deepseek-v4.1-flash-free --effort high` | `--model opencode/deepseek-v4.1-flash-free#high`。单传 effort 或两个档位互相冲突时会报错 |

`sessions --agent agy --project <目录>` 按本机 agy 会话索引中的工作目录筛选，旧版本可使用目录级续跑缓存。agy 回退后，已识别的原生分支只包含回退点以内的有效消息。文本镜像会标出来源；如原生分支格式无法核实，使用 `--seed-summary` 提供已确认的交接内容。

Codex 支持完整 UUID 或唯一前缀。跨目录、二次 fork 的标准 rollout 用文件名标识子线程。`sessions -C` 按原生记录中该线程访问过的目录查找。使用独立工作树时，`tasks -C <项目目录>` 也能找到该项目派出的任务。默认跨 CLI 列表在某个来源读取失败时会通过 stderr 指出来源，其余结果仍可使用。

首次按项目搜索大量 Codex 历史时需要扫描本地会话文件。BatonRun 将文件标识和会话目录等元数据缓存在自己的数据目录，后续查询复用已扫描的记录，并重新检查变动的文件。会话正文和标题仍从原始文件读取。

### 统一权限映射 (`--permission`)

| BatonRun 权限档位 | `codex` | `agy` | `claude` | `opencode` |
| :--- | :--- | :--- | :--- | :--- |
| `read-only` | `-s read-only` | `--mode plan` | `--permission-mode plan` | 当前不支持，派工前报错 |
| `write`（默认） | `-s workspace-write` | `--mode accept-edits` | `--permission-mode acceptEdits` | 默认 |
| `auto` | `--approve-for-me` | `--mode auto` | `--permission-mode auto` | `--auto` |
| `yolo` | `--dangerously-bypass-approvals-and-sandbox` | `--mode auto --dangerously-skip-permissions` | `--permission-mode bypassPermissions --dangerously-skip-permissions` | `--auto` |

### 环境变量覆写（便于自定义路径与测试）

- `BATONRUN_HOME`：自定义状态库与日志目录（默认 `~/.batonrun`）
- `BATONRUN_CODEX_BIN` / `BATONRUN_AGY_BIN` / `BATONRUN_CLAUDE_BIN` / `BATONRUN_OPENCODE_BIN`：覆写各 CLI 可执行文件路径
- `CODEX_HOME` / `ANTIGRAVITY_APP_DATA_DIR` / `CLAUDE_CONFIG_DIR` / `OPENCODE_DATA_DIR`：覆写各 CLI 会话存储根目录

---

## 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

完整的打包测试还需要构建工具。在开发虚拟环境中运行 `python -m pip install build 'setuptools>=77.0.3' wheel`，再执行上述测试。运行 `python -m build` 生成源码包和 wheel。

## 许可证

BatonRun 源码和随包分发的 Leader Skill 采用 [MIT 许可证](../LICENSE)。各 worker CLI 由用户单独安装，并遵循各自的许可及服务条款。
