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

普通安装用 `python -m pip install .`。下载了发行版 wheel 时，可在虚拟环境中执行 `python -m pip install ./batonrun-0.5.0-py3-none-any.whl`。开发时也可以把仓库的入口直接放进 `PATH`。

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

在项目目录里，`start` 和 `fork` 默认使用当前目录，跨项目时用 `-C /path/to/project`。`-a` 是 `--agent` 的简写，也可以写 `antigravity`、`claude-code` 或 `codex-cli`。

### 接着上次的任务做

可以直接对 Leader 说「继续这个项目之前交给 Codex 的任务，先看上次的验收结果，再让它修复失败用例」。自己操作时，先在原项目目录找任务。

```bash
batonrun status
batonrun status -a codex
batonrun show --latest -a codex --last
batonrun resume --latest -a codex -m "请补上空答复的回归测试"
```

`status` 列出当前项目的活动任务，`status <任务号>` 查看一个任务的工作目录和会话，`list --all` 查跨项目历史。查询加 `--json`，项目概览返回数组，单任务返回对象。`task_status` 是任务状态，`status` 是最近一轮的结果，`next_action` 和 `hint` 提供下一步建议。

`--latest` 要求项目和 Worker 筛选后只有一个活动任务。匹配多个时，输出最多五个候选及查询命令，JSON 中有 `candidates` 和 `has_more`。改用任务号或唯一前缀即可。遇到正在执行的任务，先用 `watch` 跟踪。`resume --latest` 保留上次 Worker 的只读权限，其余情况默认 `write`。按任务号或原生会话号续聊时默认 `write`，只读复核加 `--permission read-only`。

### 从原生会话开始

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

4. **独立验收**。把示例任务号替换为上一步返回的 `task_id`。
   ```bash
   batonrun show t_xxxxxxxx --diff
   batonrun check t_xxxxxxxx -- pytest -q
   ```

5. **返工与复验**。测试失败时，查看上次命令和输出，把具体问题发回同一会话。
   ```bash
   batonrun show t_xxxxxxxx --check
   batonrun resume t_xxxxxxxx -m "test_empty_reply 失败，空答复应标记为 no_reply"
   batonrun show t_xxxxxxxx --diff
   batonrun check t_xxxxxxxx --repeat
   ```

6. **跨项目查看与收尾**：
   ```bash
   batonrun tasks
   batonrun status t_xxxxxxxx --set done --require-check --note "已复核改动，项目测试通过"
   ```

`show --check` 只读取最近一次独立验收，包含原命令、退出码、日志路径和输出末尾。加 `--json` 可读取参数数组 `command`。确认命令仍适用后，`check --repeat` 在任务工作目录按原参数执行，使用当前环境和本次超时设置。新命令写在 `--` 后面，分隔符后的参数全部交给子进程。

`show --diff` 和 `show --last` 默认取最近一轮 Worker 的补丁和答复，跳过后续的验收。`show --log` 和 `show --stderr` 分别读取最近一轮的标准输出和标准错误。加 `--turn N` 精确指定轮次，例如 `batonrun show t_xxxxxxxx --turn 2 --stderr`。

补丁比较该轮开始和结束时的工作区内容，新文件和二进制文件也使用 Git 补丁格式。子模块或直接 clone 进项目的嵌套仓库有内部改动时，会列出受影响的仓库，并用 `evidence_status=partial` 说明父仓补丁的覆盖范围。即使嵌套仓库损坏，也会尽量保留父仓其他文件的补丁。worker 成功后若 Git 证据收集失败，结果会保留 worker 的状态、会话和日志，用 `evidence_status=unavailable` 与警告说明原因。

### 多批次任务

给同一版本的 `start` 和 `fork` 加相同的 `--group`。同一个任务的后续轮次自动沿用分组。

```bash
batonrun start -a codex -C . --group release-1.2 -m "实现分组查询并补测试"
batonrun start -a claude -C . --group release-1.2 --permission read-only -m "复核分组查询和迁移逻辑"
batonrun tasks -C . --group release-1.2 --state awaiting_review
batonrun show --latest -C . -a codex --group release-1.2 --diff
batonrun tasks -C . --group release-1.2 --summary --json
```

`status --group NAME` 查看当前项目该组的活动任务。给已有任务设置分组用 `status TASK --group NAME`，移出用 `status TASK --clear-group`。在 `show`、`progress`、`watch`、`resume` 中，`--group` 配合 `--latest` 缩小选择范围，多个匹配时仍需指定任务号。

任务状态 `active` 表示尚未结单。`tasks --state` 按当前进度筛选，`status --json` 和 `tasks --json` 的 `workflow_state` 使用相同名称。

| 当前进度 | 含义 |
| --- | --- |
| `running` | 最新一轮仍在执行，包括独立检查。也可用 `tasks --running` |
| `awaiting_review` | Worker 已交付或最近的独立检查通过，等待 Leader 验收 |
| `interrupted` | 活动任务的最新一轮中断，可查现场 |
| `needs_attention` | 活动任务最近一轮报错、超时或缺少答复 |
| `not_started` | 任务已登记，尚无轮次 |
| `done`、`failed`、`archived` | 已结单、失败或归档。执行中的新轮次优先显示 `running` |

普通列表默认显示活动任务，`--all` 查看历史。`--state` 和 `--summary` 默认跨任务状态，可加 `--status active` 限定范围。`--summary` 统计全部匹配任务，`states` 按任务数分组，`turn_count` 包含 Worker 和独立检查，`failed_turn_count` 统计报错、中断、超时和空答复轮次。`cumulative_duration_sec` 是各已结束轮次记录时长之和，并行执行时会重叠。`tools_completed` 和 `commit_count` 对已结束的 Worker 轮次求和，同一提交跨轮次重新出现可能重复计入。`unknown_tool_turns` 和 `unknown_commit_turns` 单独列出缺少计数的轮次数。

分组复盘时可按下表读取 `tasks -C . --group release-1.2 --summary --json`。省略 `-C` 会汇总所有项目中同名的组。

| 要看什么 | 字段和口径 |
| --- | --- |
| 实现与验收 | `worker_statuses` 按已结束的 Worker 轮次统计，`successful_worker_turns` 和 `failed_worker_turns` 分列成功和未成功的轮次。`passed_checks`、`failed_checks` 和 `check_pass_rate` 单独统计独立检查，通过率为 0–1，没有检查时为 `null` |
| 并行耗时 | `wall_span_sec` 从最早轮次开始到最晚轮次结束，包含中间等待，只计算已结束的轮次。缺少起点时为 `null` |
| 网络重试 | `reconnect_count` 是重连总数，`reconnected_task_count` 按任务去重，`unknown_reconnect_turns` 表示缺少计数的轮次数 |
| 版本变更 | `commits_created` 按完整哈希去重，`unique_commit_count` 为已记录的不同提交数。旧记录可能只保留 5 条，`commits_complete=false` 表示有缺失，`partial_commit_turns` 统计列表被截断的轮次 |

### 自动与分组结单

单轮调研可用 `start --auto-done`。Worker 返回 `ok` 且退出码为 0 时自动结单。实现任务可在验收时用 `check --auto-done`，要求最近的 Worker 和本次检查均成功。默认保留 `active` 供 Leader 复核。自动结单只更新仍处于 `active` 的任务。

```bash
batonrun start -a codex --permission read-only --auto-done -m "核对 README 的环境要求"
batonrun check t_00000001 --auto-done -- python3 -m unittest
batonrun check t_00000002 --repeat --auto-done
batonrun status -C . --group release-1.2 done --require-check --dry-run --json
batonrun status -C . --group release-1.2 done --require-check --json
```

分组结单默认只处理当前目录登记的任务，可用 `-C` 指定项目、`-a` 限定 Worker。预览列出符合条件的 `eligible` 和被跳过的 `skipped` 及原因。执行时重新核对状态，`changed` 列出实际结单的任务号。运行中、已归档、已结单、失败、没有成功 Worker 或最近一次检查失败的任务会跳过。加 `--require-check` 时，最后一轮必须是通过的独立检查，返工前的检查无法用于结单。只需人工复核的批次可省略该选项。

### 运行环境与本地测试

`start`、`fork`、`resume` 和 `check` 共用以下选项。下面把编译和测试线程数配置传给本轮子进程，并在项目外创建临时目录。

```bash
batonrun start -a codex --group release-1.2 --permission write \
  --env GOMAXPROCS=2 --env UV_THREADPOOL_SIZE=2 --nice 10 \
  --isolated-tmpdir /var/tmp -m "实现 HTTP 健康检查并补测试"
batonrun check t_00000001 --env UV_THREADPOOL_SIZE=2 --isolated-tmpdir /var/tmp -- node --test
```

- `--env NAME=VALUE` 可重复，重名以最后一个为准。参数只传给本轮启动的进程。原生 CLI 内部的工具还受其环境策略约束。BatonRun 不将这些参数写入保存的命令，进程列表、Shell 历史和程序输出可能包含值，请仅传普通配置。
- `--nice 10` 将子进程的 niceness 增加 10，降低调度优先级。允许 0–19。需要限制线程数时使用目标程序支持的环境变量。
- Linux 下可用 `--cpus 0,2-3` 指定 CPU 亲和性。先用 `taskset -pc $$` 查看可用编号，指定的编号都应在该范围内。亲和性限定运行位置，线程数由程序控制。`--ionice-idle` 通过系统的 `ionice -c 3` 设置空闲 I/O 优先级，实际效果取决于磁盘调度器。
- `--isolated-tmpdir [BASE]` 在已存在的可写父目录下创建权限为 `0700` 的独立目录，默认父目录为 `/var/tmp`。同时设置 `TMPDIR`、`TMP`、`TEMP`，这三个变量与手工设置互斥。选择项目外且没有上级 Git 仓库的路径。轮次结束时清理临时目录，保留的产物请写入工作区。断电或整个进程组被强杀时可能留下临时文件。
- 降权测试可加 `--isolated-tmpdir-shared`，单独使用时在 `/var/tmp` 新建随机目录。配合 `--isolated-tmpdir BASE` 可指定父目录，测试账号需要能穿过所有父目录。共享目录使用 `1777`，其他本机账号也能列出文件名和创建文件，敏感文件请放在私有目录中。父目录权限保持不变。
- `check TASK --repeat` 复用原验收命令及其参数。本轮生效的环境、临时目录、优先级和时限按当前调用设置。

同一项目内，独立的 Codex `--permission read-only` 任务可共享工作目录和其中已安装的依赖。同一任务的两次派工仍然串行。传入 `--extra-arg`、`--add-dir`，使用其他权限或其他 Worker，以及执行 `check`、清理工作树时均独占目录。锁在共用同一个 `BATONRUN_HOME` 的 BatonRun 进程间生效。

Codex 的 `--permission write` 使用 `workspace-write`。HTTP 测试监听本机端口可能报 `listen EPERM 127.0.0.1`。Leader 先复核测试代码，再在允许监听的环境中用 `batonrun check TASK -- node --test` 验收。独立检查继承调用者权限。BatonRun 识别到相关监听错误时会在回执中提示这条路径。

### 长任务和多轮交接

| 场景 | 用法 |
| --- | --- |
| 从另一个终端看进度 | `batonrun progress --latest -C . --json` 选中项目中唯一的 active 任务，可加 `--agent codex`。多个候选时用 `batonrun list -C .` 选任务号。`show/inspect` 同样支持 `--latest`。进度包含工具运行秒数、总剩余时间 `remaining_sec` 和累计重连数 `reconnect_count` |
| 只找正在执行的一轮 | `batonrun progress --latest --running -C . --agent codex --json`、`watch --latest --running` 和 `show --latest --running` 固定匹配到的轮次。可以找到正在检查或只读续聊的已结单任务。多个匹配时用 `list --running -C .` 查看候选任务号 |
| 回顾历史参数 | `batonrun list --all --json` 等同于 `--status all`。`last_turn_action`、`last_turn_status` 和 `last_duration_sec` 属于最近一轮，运行中耗时在 `progress` 查。`permission` 和 `effective_effort` 属于 `last_worker_turn_number` 指向的工作轮，旧记录里的未知值为 `null` |
| 看 worker 最终答复 | 派工加 `--json --compact` 取得 420 字符预览和完整回复的文件路径 `last_md`，无文件时为 `null`。用 `batonrun show <任务号> --last` 读全文，或加 `--json` 取正文和轮次。默认跳过独立 `check`，`--turn N` 精确选轮。旧任务可回退到数据库中的成功回复 |
| 为长任务设时限 | `--timeout 1800` 限制等锁、派工准备和 worker 执行的总时长，进程清理和证据整理可能稍后结束。`--lock-wait 10` 单独限制等锁时间。`--idle-timeout 300` 可在 300 秒没有有效输出时结束 worker，默认关闭 |
| 给当前轮次加时间 | `batonrun extend <任务号> --turn 2 --add 900 --tool-idle-timeout 600` 原子更新两个时限。总时长增量并发累加，阶段阈值取最近一次对该阶段的设置。可以只改阶段阈值，0 关闭该阶段的限制。普通 `check` 只有工具阶段 |
| 程序中断后接回 | `progress` 或 `show` 会识别 `interrupted` 轮次。确认日志和工作区后，用 `resume <原任务号>` 续到已登记的原生 ID。fork 需取得不同的子 ID 才可续跑 |
| 结单后复盘或返工 | 对已完成任务，`resume --permission read-only` 保留 `done`，写入模式自动重开。`--reopen` 可显式重开。任务使用登记时的 worker 和工作目录 |
| 用摘要开一个新阶段 | `fork --seed-summary design.md --seed-summary review.md` 按传入顺序拼接，以文件名标出各段。手工摘要默认合计 32,000 个字符，包含文件名标题与分隔符。超出时整次派工报错，可调 `--seed-max-chars`。自动生成的上下文默认仍为 12,000 个字符 |
| 自动生成交接内容 | `fork --auto-seed --seed-max-chars 6000` 创建独立原生会话，使用最近成功的 worker 答复和目标工作树最近 3 条 Git 提交。未纳管的会话读取原生历史尾部，agy 检查当前分支。最近一轮失败或没有可用答复时可提供已复核的 `--seed-summary`。原生 fork 在已知单会话文件超过 256 KiB 或工作轮数超过 3 轮时给出提示，仍执行原生 fork |

独立验收会等待同一工作树中的派工结束。编辑器或其他进程在此期间写入的内容也会出现在本轮差异里。需要把改动归到单一 worker 时，首次派工加 `--worktree`。

长任务的进度和续时记录保存在每轮日志旁，轮询进度无需写入 SQLite。`status --set` 会更新任务数据库。若别的进程持续持有数据库写锁约 1 秒，命令会返回可重试的锁冲突错误。

后台派工时，给 `start` 或 `fork` 加 `--task-id-file PATH`。工作目录锁就绪、首轮登记后，该文件就会出现，内容是一行任务号。每次派工使用独立的新路径，已有文件会保留并报错。父目录须已存在。下例把任务号和最终 JSON 放在同一个临时目录中。

```bash
run_dir=$(mktemp -d)
batonrun start -a codex -C . --prompt-file review.md --permission read-only \
  --heartbeat-sec 600 --heartbeat-file "$run_dir/heartbeat.jsonl" \
  --task-id-file "$run_dir/task.id" --json --compact --summary-chars 2000 >"$run_dir/result.json" &
```

提示词含 Markdown、代码或 shell 变量时，可以用 `--prompt-file` 读取文件，也可以从标准输入传入。下面的单引号让反引号和 `$PATH` 原样到达 worker。

```bash
batonrun start -a codex -C . --permission read-only --prompt-file - <<'TASK'
请检查 `README.md` 里的安装步骤，确认 $PATH 示例是否适用于 bash。引用文件时请核实文件存在并给出本机绝对路径。
TASK
```

`progress --json` 的 `phase` 为 `tool` 或 `reasoning`，后者表示当前没有已报告的活动工具。`idle_elapsed_sec` 从最近一次有效输出起算，启动后尚无输出时从执行开始起算。`idle_timeout_sec` 是本阶段生效的阈值，`idle_remaining_sec` 是距阶段超时的秒数。改阈值会沿用已静默的时间。已关闭的倒计时、旧记录的未知时间或已结束的轮次显示 `null`。在执行中的有限总时限剩余 90 秒以内，`near_timeout` 为真。

`last_agent_message` 保留本轮最近一条可确认的公开阶段说明，合并为单行，最多 200 字。工具输出和最终答复各有自己的位置。原生事件尚未给出可确认的阶段说明时，该字段为 `null`。`last_agent_message_at` 是 BatonRun 收到说明的时间。`recent_activities` 按先后顺序列出最近三条工具活动，`last_activity` 是最近活动的 160 字预览。读取旧记录或损坏的快照时，最多回看 stdout 末尾 64 KiB 和 stderr 末尾 4 KiB。回看范围外的说明为 `null`。从日志找回说明时，原始接收时间也为 `null`。由日志重建的计数在窗口被截断时带有 `truncated=true`。并行工具有明确开始事件但缺少调用 ID 时，BatonRun 跟踪尚未结束的数量。无法判定哪一个调用仍在执行时，工具耗时显示为 `null`。

Codex 的 `error`、`turn.failed` 和已识别的重连诊断不会重置静默计时。`last_activity_at` 记录最近收到数据的时间，`last_productive_activity_at` 记录最近一次有效输出。会话文件的 `rollout_bytes` 和 `rollout_updated_at` 可用于观察落盘情况，单纯文件增长不会续时。

进度、心跳和回执包含 `last_reconnect_at`、`last_reconnect_message` 和 `consecutive_reconnects`。连续两次出现相同重连原因且没有新进展时，`stalled_reconnect_loop=true`，已启用的心跳和 `watch` 会提前报告。恢复输出后预警解除，重连总数保留。实际终止仍按配置的时限执行。

恢复 Codex 会话时，若本地会话文件超过 2.5 MiB，或上一轮出现未恢复的重连循环，BatonRun 会提示拆分任务。文件大小仅供参考。可以用 `start` 分开处理不同议题。上次交付可核实时，`fork --auto-seed` 可带入摘要。若上次中断或失败，先核实已有改动，再用 `fork --seed-summary FILE` 传入审阅过的交接说明。

### 定时查看长任务

`recent_agent_messages` 保留最近三条可确认的公开进度说明，每条最多 400 个字符，并带有接收时间 `at` 和裁剪标记 `truncated`。`tool_counts_by_type` 按原生工具类型累计已结束的调用，键包括 `shell`、`file_change`、`file_read`、`web_search`、`mcp` 和 `other`。例如，通过 shell 跑测试计入 `shell`。失败的工具也计入完成次数。旧快照只能从部分日志重建分类时，`tool_counts_partial` 为 `true`。

交互时可执行 `batonrun extend <任务号> --add 600` 续当前轮；定时脚本应传入观察时的 `--turn N`，以免延长下一轮。如需保存定时进展，将 `watch --jsonl` 的 stdout 重定向到文件即可。

在 `fork` 的运行中进度、完成结果和 `show --json --compact` 中，`fork_mode` 为 `native` 或 `context_seeded`。`seed_source` 可取 `manual`（文件）、`auto`（自动交接）或 `transcript`（适配器会话摘要）。`seed_summary_chars` 是实际发往子会话的摘要字符数，包含来源、工作目录等已注入的标题，不含包装标签和新任务。`seed_summary_truncated` 标出源内容的节选或预算裁剪。原生 fork 的字符数为 0；旧记录未保存的字段为 `null`。

Worker 的 `--json --compact` 回执和 `show TASK --turn N --json --compact` 都含 `tools_completed`、`reconnect_count`、`result_reason` 以及下列 Git 字段。完整 `show --json` 将 Git 摘要保存在每轮的 `git` 下。历史轮次未记录的值为 `null`。

| 字段 | 含义 |
| --- | --- |
| `head_before`、`head_after`、`branch_before`、`branch` | 执行前后的 HEAD 和分支 |
| `head_change` | `unchanged`、`initial`、`fast_forward`、`non_fast_forward`、`unborn` 或 `removed` |
| `commit_count`、`commits_created` | 结束 HEAD 相对开始 HEAD 新增可达的提交数，精简输出显示最近 5 条的哈希和最多 120 字的标题，`commits_omitted` 是省略条数。新轮次的完整 `git.commits_created` 保存全部新增可达提交 |
| `working_tree_clean`、`untracked_count` | 执行结束时整棵工作树是否干净、未跟踪文件数 |

切分支、合并和变基都可能引入已有提交。提交范围只反映本地历史变化，无法据此确认操作者或是否推送。Worker 已提交改动时，`changed_count` 仍能反映本轮的内容变化，工作树也可以是干净的。

`start`、`fork`、`resume`、`check` 和 `show` 的 `--json --compact` 默认预览 420 个字符。使用 `--summary-chars 2000` 调整上限，0 表示只取元数据。Worker 取开头，检查取输出尾部。`summary_chars` 是保存的摘要长度，`summary_truncated` 表示本次预览有裁剪。Worker 回复中的 `sandbox:` 链接会触发路径提示，原文保留在答复文件里。

精简输出展示前两条错误和警告。`error_count`、`warning_count` 是总数，`errors_omitted`、`warnings_omitted` 是未展示的条数。用 `show <任务号> --turn N --json` 读取完整列表。

```bash
# 在另一个终端观察某一轮，每 10 分钟输出一行 JSON。
batonrun watch t_00000001 --turn 1 --interval 600 --jsonl

# 单次查询，在合并 stdout 和 stderr 的调用器中取得一个 JSON 对象。
batonrun progress t_00000001 --turn 1 --json --include-timings
```

`watch` 在启动时固定任务号和轮次，立即输出一次，到汇报间隔再输出。检测到该轮结束会立即给出最后一条并退出，即使任务仍为 `active` 或已经有后续轮次。观察已结束的轮次只输出一次。省略 `--jsonl` 可阅读单行摘要，按 Ctrl-C 可停止观察。成功读取终态时命令返回 0，自动化从最后一行的 `status` 判断 Worker 结果。`watch --latest -C . --agent codex` 可在当前项目唯一匹配时使用。

前台执行 `start`、`fork`、`resume` 或 `check` 时，可加 `--heartbeat-sec 600`。Worker 即使保持安静，BatonRun 也会定期在 stderr 写一行 JSON，包含任务、轮次、阶段说明、已完成工具数和剩余时间。stdout 可单独接收最终结果。心跳同时给出阶段静默剩余时间 `idle_remaining_sec` 和重连次数 `reconnect_count`。

调用方合并 stdout 和 stderr 时，可用 `--heartbeat-file PATH` 把心跳、预警和派工提示单独写入 JSONL 文件。请选择已存在目录中的新文件名，每次运行独立创建，权限为 `0600`。仅指定文件时默认每 60 秒一次，短任务可能留下空文件。`--stream` 和等锁提示仍使用 stderr。

总时限或当前静默时限进入最后 25%（最多提前 120 秒）时，`watch` 和已启用的心跳会提前发一次提醒。常规汇报周期保持不变。收到有效输出或调整时限后，按新的截止时间计算。JSON 中 `timeout_alert=true` 表示本次触发预警，`timeout_alert_reasons` 列出新触发的原因。`near_timeout_reason` 和 `near_timeout_remaining_sec` 给出预警范围内最先到期的限制和秒数，单次 `progress` 也可读取。原有的 `near_timeout` 仍只表示总时限剩余 90 秒以内。

选择 `--effort xhigh` 或 `max` 且生效的推理静默限制大于 0、小于 600 秒时，会收到一次配置提示。启用心跳时该提示以 `event=warning` 输出，常规心跳和提前预警使用 `event=heartbeat`。

`progress`、`tasks/list`、`show/inspect` 和 `status` 的 `--timings` 把耗时单独写到 stderr。`--json --include-timings` 在主结果内返回 `timings_ms`，查询失败的 JSON 也带计时。`list --json` 返回数组，加内联计时后返回含 `tasks` 数组和 `timings_ms` 的对象。

同一个任务的每次 `resume` 沿用已登记的原生会话。Leader 读取 worker 的结果和 diff，运行项目的验收命令，再把失败用例或下一步要求作为下一轮 prompt 发回。worker 的 `ok` 表示这轮调用成功。Leader 按约定标准验收，涉及方案取舍时汇总依据，交由用户决定。`batonrun status <任务号> done --require-check` 会原子核对最近一轮是通过的独立 `check`，也可以写成 `status <任务号> --set done --require-check`。之后只要又派了一轮 worker，就要重新检查才能用此选项结单。纯文档审阅等手工验收可以用 `status <任务号> done --note "验收依据"`。

### 静默和宽限

总时限覆盖锁等待和执行。预计耗时 45–55 分钟的派工可预留 `--timeout 4200 --tool-idle-timeout 900 --reasoning-idle-timeout 0`。工具命令重定向输出后可能安静数分钟。阶段阈值未指定时沿用 `--idle-timeout`，显式传 0 可关闭该阶段的限制。普通 `check` 属于工具执行。超时结果的 `timeout_reason` 会标明 `total`、`idle`、`tool_idle` 或 `reasoning_idle`。

- `--grace-on-active 300` 允许一次 300 秒总时限宽限。最近 30 秒内有工具结束，且最新一次结束没有报告失败时，到期可获宽限。如果另一个工具正在运行，可以在截止前 120 秒内提前获得。
- `--grace-on-active 300 --max-grace 1200` 允许分次使用至多 1200 秒自动宽限。每次都要有一项新的、带标识的工具报告成功，最近一次完成距今至多 30 秒。提前触发的窗口取 120 秒与单次额度一半中的较小值。最后一次按剩余额度截短。`progress` 的 `grace_used_sec` 和 `max_grace_sec` 显示自动预算，手工 `extend --add` 单独计入 `extended_sec`。静默时限独立生效。
- 每 600 秒巡检时，可在 `remaining_sec < 900` 且确有剩余工作时，由 Leader 对固定的任务号和轮次执行 `extend`。如需调整工具静默时限，可同一条命令加 `--tool-idle-timeout 900`。持续静默的一条长测试可能没有新的成功事件。

### 错误与恢复

Codex 重连后正常结束并返回最终答复时，重连记录进入 `warnings`。收到 `turn.completed` 但缺少正文和有效回复文件时，结果为 `no_reply`。重连后缺失完成事件时，`status=error` 且 `result_reason=incomplete`，可先核对保留下来的答复。明确的供应商失败标记为 `provider_error`，已有回复文件也保留失败状态。

`batonrun status TASK --dirty-check --json` 在 `dirty_check` 中给出观察时间、当前工作树的 `staged`、`unstaged`、`untracked` 文件和最近的 Worker 轮次及公开说明。文件路径相对仓库根目录。工作树已删除时显示 `missing`。用 `show TASK --turn N --compact --json` 对照执行结束时的历史回执，确认中断后是否又有改动。

`start`、`fork` 或 `resume` 轮次失败、中断、超时或没有最终答复时，在命令结果及 `show` 中给出 `recovery`。`kind` 标明原因，`work_observed` 反映已记录的工具、回复及文件证据。网络断开时，即使工具和 Git 改动计数都为零，也可能已写入被忽略的文件，或已将请求送达上游。

先检查日志和工作目录。有已验证的工作会话时，`next_action=inspect_then_resume`，用 `resume <原任务号>` 交代剩余工作。缺少工作会话时，活动任务在首次派工收尾时自动标为 `failed`。确认需要重派后，可另开任务并为 `--task-id-file` 选择新的回执路径。已结束的重复任务可用 `batonrun status <旧任务号> archived --note "已重派至新任务号"` 记录去向。`status` 只更新任务记录。历史失败轮已有后续轮次时，恢复提示会指向后续记录。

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

`readonly` 是 `read-only` 的拼写别名。习惯使用 Codex 原生 `workspace-write` 时，派工参数写作 `--permission write`。可以用 `batonrun doctor` 查看各适配器接受的档位。

| BatonRun 权限档位 | `codex` | `agy` | `claude` | `opencode` |
| :--- | :--- | :--- | :--- | :--- |
| `read-only` | `-s read-only` | `--mode plan` | `--permission-mode plan` | 当前不支持，派工前报错 |
| `write`（默认） | `-s workspace-write` | `--mode accept-edits` | `--permission-mode acceptEdits` | 默认 |
| `auto` | `--approve-for-me` | `--mode auto` | `--permission-mode auto` | `--auto` |
| `yolo` | `--dangerously-bypass-approvals-and-sandbox` | `--mode auto --dangerously-skip-permissions` | `--permission-mode bypassPermissions --dangerously-skip-permissions` | `--auto` |

### 环境变量覆写（便于自定义路径与测试）

派工前找不到 CLI 时，JSON 的 `diagnostic` 给出 `agent`、配置的 `binary`、查找方式 `lookup`（`PATH` 搜索或 `path` 指定路径）及对应的 `override_env`。修复安装或路径后可重新派工。首次派工的二进制预检先于任务登记和工作树创建。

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
