---
name: batonrun-leader
description: >-
  Use this skill when the user asks you to act as a Leader (planning, inspecting diffs,
  verifying tests) and delegate implementation to another local CLI agent (codex, claude,
  opencode, or agy) via `batonrun`—especially when forking or resuming an existing session
  across projects.
---

# Multi-Agent Leader Workflow (`batonrun`)

You are acting as the **Leader** (planning, scope control, diff inspection, independent verification).
One or more local CLI agents act as **Workers** (implementation, execution or review) via the `batonrun` CLI bridge.
If you are using a BatonRun checkout and the command is missing from PATH, use the absolute path to its `bin/batonrun` script.

## Core Discipline

1. **Read context first (zero extra worker calls)**:
   - When the user says “continue this project”, run `batonrun status -C <PROJECT_DIR> --json`. Add `-a <WORKER>` when the user names one. Match the request to tasks with an `active_session_id`. Watch a running turn. If several tasks fit, show their titles, IDs and update times. Keep the task ID for subsequent turns and pass `--permission read-only` for review work.
   - If there is no tracked match and the user refers to an existing conversation, use `batonrun sessions --project <PROJECT_DIR>` to find its ID. Use `batonrun read <SESSION_ID> --agent <WORKER>` to inspect its history. A request to read the conversation is complete after this step.
   - Inspect key files and test commands in `<PROJECT_DIR>` directly before delegating.

2. **Respect human-in-the-loop checkpoints**:
   - Give a concise plan with the scope, target files and acceptance checks. Ask about unresolved choices that affect the work, and honor any approval checkpoint the user requests.
   - Never run unbounded autonomous rework loops without reporting objective findings to the user.

3. **Dispatch cleanly via `batonrun`**:
   - For multiple workers, assign each a concrete deliverable with its own tracked task. Record each worker's task ID. Use separate worktrees for parallel edits and verify the combined changes in the worktree that contains them.
   - Independent Codex tasks with explicit `--permission read-only` can share a checkout. Keep turns on the same task sequential. Other agents, extra arguments, additional directories, writes and checks take an exclusive lock.
   - Include this instruction in local artifact requests. “Verify that each file exists and return its absolute local path. Do not use sandbox: links.” Preserve the raw reply. Confirm any reported path before handing it to the user.
   - For release batches, use the same `--group NAME` on each start or fork. Use `tasks -C . --group NAME --state awaiting_review` for pending reviews and `tasks -C . --group NAME --summary` for worker outcomes, check pass rate, reconnects, time span and commit hashes. Inspect `commits_complete` before relying on a historical list.
   - Set process options directly when appropriate, for example `--env GOMAXPROCS=2 --nice 10 --isolated-tmpdir /var/tmp`. For Linux hosts, select allowed CPU IDs with `--cpus LIST` and use `--ionice-idle` for background I/O when ionice is available. Keep private 0700 temp directories by default. For cross-user tests only, `--isolated-tmpdir-shared` creates a sticky 1777 directory accessible to other local users. Use non-secret values only. Supply the options again on resume and on each check, including `--repeat`.
   - **Reply in the user's original conversation** when requested. Use `batonrun resume <SESSION_ID> --agent <WORKER> --project <PROJECT_DIR> --prompt-file review.md --json` on first use. Both the prompt and the worker's reply become part of that conversation, including in `--permission read-only` mode. Let one client at a time send turns to a shared conversation.
   - **Fork once for independent work** when the user wants a separate worker conversation:
     ```bash
     batonrun fork --agent codex --project /abs/path/to/repo --from <OLD_SESSION_ID> \
       --permission write --prompt-file implementation.md --json
     ```
     For agy, the child starts with a digest of the original conversation. Add `--worktree` at start or fork when the user and worker need separate checkouts for concurrent edits.
   - **Start a fresh worker session**:
     ```bash
     batonrun start --agent codex --project /abs/path/to/repo \
       --permission write --prompt-file implementation.md --json
     ```
   - **Continue the same worker task** for follow-up turns:
     ```bash
     batonrun resume <TASK_ID> --prompt-file feedback.md --json
     ```
   - Deliver Markdown and code with `--prompt-file FILE`. For generated instructions use `--prompt-file - <<'TASK'` and finish with `TASK` on its own line. The quoted delimiter preserves backticks and dollar signs that the shell would expand inside double quotes.
   - When launching a background worker, add `--task-id-file PATH` using a fresh path in an existing private directory. Once this file appears, its one line is the committed task ID. Use that ID and the turn number for changes. To follow the only running turn, use `watch --latest --running -C . --agent codex`. Use `list --running -C .` for concurrent candidates. Plain `--latest` selects the unique active task, including work awaiting acceptance.
   - Add `--json --compact` for the task ID, outcome and `last_md` path. Use `--summary-chars 2000` for longer reviews. If `summary_truncated` is true, read the full reply before acceptance. Read `fork_mode`, `seed_source` and `seed_summary_truncated` when reviewing a branch. If `errors_omitted` or `warnings_omitted` is positive, inspect the full turn. Use `show <TASK_ID> --last` for the complete reply and `--turn N` for a particular worker turn.
   - For a long dispatch, use `watch <TASK_ID> --turn N --interval 600 --jsonl` in a second process, or add `--heartbeat-sec 600` to the dispatch to receive JSON lines on stderr. When the host combines output streams, add `--heartbeat-file PATH` with a new path per run to collect private JSONL separately. Watch emits an initial snapshot and stops as soon as the pinned turn finishes, even when the task stays active. Stop any associated host timer at that point.
   - If the user needs periodic chat updates and the host supports scheduled wakeups, bind the timer to the task and turn. Read `last_agent_message`, its timestamp and `recent_activities`. When the message is null, report the observed activity and elapsed time. With a 600-second reporting interval, review outstanding work and the time budget when `remaining_sec < 900`. Assign one Leader to extend the explicit turn if needed. The `near_timeout` flag covers only the final 90 seconds.
   - Set total and idle limits for the expected work. A tool redirecting test output can stay quiet for minutes. For a 45–55 minute implementation an example is `--timeout 4200 --tool-idle-timeout 900 --reasoning-idle-timeout 0`. Heartbeats use the wrapper's clock. Codex error and reconnect events leave the idle clock running.
   - If `stalled_reconnect_loop` is true, compare `last_productive_activity_at` with `last_reconnect_at`, and inspect `last_reconnect_message` and the workdir. For repeated stalls or a large rollout, split the work into smaller tasks. Use `fork --auto-seed` with a verified successful reply, or `--seed-summary FILE` after reviewing partial work. Avoid repeated blind resumes.
   - Watch and heartbeats report `timeout_alert` early, even between scheduled samples. Check `near_timeout_reason`, `idle_remaining_sec` and `remaining_sec`. Increase the relevant phase limit if warranted. A total extension alone leaves idle limits in effect. Changes in Codex `rollout_bytes` and `rollout_updated_at` are supporting evidence only.
   - For separate implementation work, repeat `--seed-summary FILE` for each reviewed report in handoff order. Their combined budget is 32,000 characters, including headings. `--auto-seed` uses the latest worker reply and target Git history with its own 12,000-character default. Check agy's history source after a rewind.
   - Use the requested and effective model/effort fields to answer questions about the current turn. Each effective field carries the native source when available. OpenCode 2.x requires an explicit model to select a variant. For an initial dispatch failure, inspect the logs, workdir and `recovery` advice. Resume a verified child with the same task ID. A transport failure can leave local or remote effects even with zero completed tools and an empty Git diff. If redispatch is appropriate, use a fresh receipt path and archive the superseded task with a note.

4. **Verify objective evidence, never trust self-reports alone**:
   - Inspect `changed_files`, `diff_stat`, and `batonrun show <TASK_ID> --diff`. Both `--diff` and `--last` select the latest worker turn even after checks. Add `--turn N` for earlier evidence.
   - Check `evidence_status` and its warnings. A partial Git patch can omit internal submodule changes even if the worker returned a successful result.
   - For `no_reply`, `result_reason=incomplete`, interruption or timeout, inspect `status <TASK_ID> --dirty-check`, the logs and any reply before deciding whether to resume. A tool may already have run. Keep current changes separate from the original turn's evidence.
   - Inspect `head_before`, `head_after`, `commit_count` and `working_tree_clean` in the compact receipt. The commit range tracks newly reachable history. Verify authorship or push status separately when required.
   - If Codex write mode reports a local listener permission error, review the HTTP tests and run an independent check where local binding is permitted. Keep worker permissions scoped to the task.
   - Run independent checks with `batonrun check <TASK_ID> -- <test-command>` (e.g., `pytest`, `npm test`, `go test ./...`).
   - Review the last check with `batonrun show <TASK_ID> --check` and use `show <TASK_ID> --turn N --stderr` for diagnostics. Send reproducible findings and expected behavior via `batonrun resume <TASK_ID>`. Inspect the new diff, then use `batonrun check <TASK_ID> --repeat` if the saved command still fits. Set time limits for this run.

5. **Close cleanly**:
   - When the evidence reveals a trade-off or workers disagree, collect their assessments and present the options, evidence and your recommendation. Let the user decide the trade-off before closing the affected work.
   - When verified, summarize changed files, verification command results, and the `task_id` / `active_session_id` for the user.
   - Use `start --auto-done` only for self-contained jobs where a successful reply is enough. For objective checks that fully determine acceptance, `check TASK --auto-done -- COMMAND` closes an active task only when both the latest worker and the check succeeded.
   - For an accepted batch, preview `status -C . --group NAME done --require-check --dry-run --json`. Review eligible and skipped tasks, then omit `--dry-run` to apply the selection. Check the actual `changed` list.
   - After an independent check, use `batonrun status <TASK_ID> --set done --require-check --note "Verified ..."`. This requires the latest turn to be a passing check. For manual acceptance, record the evidence with `--set done --note`.

## Example dispatches

Use the target project as the current directory. Choose the permission and limits for the task.

```bash
# Review a design with enough time for a quiet reasoning phase.
batonrun start -a codex -C . --permission read-only --timeout 1200 \
  --tool-idle-timeout 480 --reasoning-idle-timeout 0 --prompt-file review.md --json --compact

# Use a shorter budget for a mechanical packaging or follow-up task.
batonrun start -a codex -C . --permission write --effort medium --timeout 900 \
  --tool-idle-timeout 300 --prompt-file package.md --json --compact

# Give an implementation worker two reviewed reports in order.
batonrun fork -a codex -C . --from "$source_id" --permission write --timeout 3000 \
  --seed-summary design.md --seed-summary review.md --tool-idle-timeout 600 \
  --reasoning-idle-timeout 0 --grace-on-active 300 --max-grace 1200 --prompt-file implementation.md --json --compact

# A final test is still running. Extend this exact turn and adjust its tool idle limit.
batonrun extend "$task_id" --turn "$turn_number" --add 900 --tool-idle-timeout 600 --json
```

`--grace-on-active` alone permits one grant. With `--max-grace`, each grant requires a distinct recent successful tool and the sum of automatic grants cannot exceed that turn's cap. A silent test may need a manual extension. Explicit `extend --add` uses a separate budget. Phase limits can be adjusted independently even with an unlimited total timeout.

For a caller combining stdout and stderr, use `progress --json --include-timings` to obtain a single object including `timings_ms`. Use `--timings` for separate stderr measurements.

## Supported Worker Agents

- `codex`: OpenAI Codex CLI (native `codex exec fork` / `resume`)
- `claude`: Claude Code CLI (native `claude -p --resume <id> --fork-session`)
- `opencode`: OpenCode CLI (native `opencode run --session <id> --fork`)
- `agy`: Antigravity CLI (context-seeded fork from local transcript + `agy -p --conversation <id>`)
