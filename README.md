# RLC invocation monitor

In the experiments of this project, an LLM coding agent (Codex) on a Linux x86_64 server
reads the Non-Specific Repository (NSR) template, generates a game project (four `.rl` files,
traces and a README; the CMake files are copied unchanged from the NSR), builds it with
CMake/Ninja, runs `verify_all`, and edits the `.rl` files until every check passes.

The monitor records every RLC invocation that goes through the RLC entry points configured by
CMake: the arguments, stdout, stderr, exit status and a snapshot of the source code. Each record
says whether it is complete. The records are the input for a later error analysis that aims to
improve RLC's diagnostics. Error analysis, splitting the invocations into attempts, changing
RLC and running Codex end to end are not part of this directory.

Design principles, in order of priority: transparency (the compiler's stdout, stderr and exit
status are unchanged), completeness (every invocation in the controlled flow is recorded,
including failed and interrupted ones), traceability (every record leads back to the
experiment, the game and the exact source), concurrency safety (Ninja runs RLC in parallel)
and simplicity.

## Contents

```text
Error Collection/
├── README.md
├── .gitignore
├── rlc_monitor/
│   ├── rlc_wrapper.py        the wrapper that CMake puts in front of RLC
│   └── run_experiment.py     launcher: preflight, start, check
└── tests/
    ├── fixtures/nsr_original/  copy of the original NSR build files and Kuhn Poker example
    ├── unit/                   unit tests (run on macOS and Linux)
    └── integration/
        └── run_integration.py  integration tests (Linux x86_64 only)
```

All scripts use only the Python standard library (Python 3.9 or newer) and are run as
`python3 script.py`; none of them relies on an executable bit. No path is fixed in the code
except the fallback error log `/tmp/rlc_monitor_errors_<uid>.log`.

## How it works

When the monitor is enabled, CMake writes `build_cmake/rlc-monitored`:

```sh
#!/bin/sh
exec '<conda>/bin/python3' -I '<Error Collection>/rlc_monitor/rlc_wrapper.py' \
     --real-rlc '<real rlc>' --log-dir '<log dir>' --project-root '<project>' -- "$@"
```

(on one line in the generated file). `-I` keeps `PYTHONPATH` and the other `PYTHON*`
variables of the agent's environment from affecting the wrapper; the compiler still receives
the environment unchanged. CMake then uses `RLC_ENTRY` (the real compiler, or `rlc-monitored`
when monitoring is on) at the three places where the NSR names RLC, which covers all four call
sites:

| Call site | How RLC is reached |
|---|---|
| `game_build` | Ninja runs `RLC_ENTRY game_main.rl --clang=… -g -o …` |
| `fuzzer_build` | Ninja runs `cmake -P cmake/rulebook_game.cmake` (`MODE=ir`, `-DRLC=RLC_ENTRY`), whose `execute_process` writes RLC's stdout (the LLVM IR) to a file |
| `unit_test` | CTest runs `rlc-test … --rlc build_cmake/rlc-with-clang`; `rlc-with-clang` execs `RLC_ENTRY` |
| `trace_test` | CTest runs `rlc-action … --rlc build_cmake/rlc-with-clang` once per trace |

Agents may also run `rlc-action` and `rlc-random` by hand with
`--rlc build_cmake/rlc-with-clang` (the new AGENTS.md rule asks for exactly that, and not to run
`rlc` directly). Dependencies (`DEPENDS`) and the standard-library lookup keep using the real
compiler.

rl-language-core 0.4.18 compiles twice in every run of `rlc-test`, `rlc-action` and
`rlc-random`: first `--python -o <tmp>/wrapper.py`, then `--shared --pylib -o <tmp>/lib.so`
(only once if the first call fails). A `verify_all` from a clean build directory therefore makes
1 (`game_build`) + 1 (`fuzzer_ir`) + 2 (`rlc-test`) + 2 × N (`rlc-action`, N traces) RLC calls.
The integration tests measure and print these numbers.

The wrapper:

1. installs handlers for SIGINT, SIGTERM and SIGHUP that forward the signal to the compiler
   (signals the caller set to be ignored stay ignored);
2. creates `invocation_<timestamp>_<uuid>/` exclusively and writes `metadata.json` with
   `"status": "running"`;
3. snapshots the sources, then rewrites the still-running metadata with the snapshot fields;
4. runs the real compiler with the caller's stdin, working directory, environment and
   inherited file descriptors, capturing stdout and stderr (`Popen` + `communicate()`);
5. saves `stdout.txt` and `stderr.txt` and writes the final metadata;
6. writes the captured bytes to its own stdout and stderr and exits with the compiler's
   status, or, if the compiler died from a signal, re-raises the same signal on itself.

Every logging step is fail-open: a logging failure never changes stdout, stderr or the exit
status. The wrapper writes nothing of its own to stdout or stderr, except for a configuration
error.

## Enabling and disabling the monitor

All decisions are made when CMake configures the build directory.

### Real compiler: `RULEBOOK_RLC`

| Situation | Behaviour |
|---|---|
| `RULEBOOK_RLC` not set | unchanged NSR logic: a cached `RLC` is kept, otherwise `find_program` in `$CONDA_PREFIX/bin` |
| set, no `RLC` in the cache | used; `FATAL_ERROR` if it is not an absolute path to an executable file |
| set, same real path as the cached `RLC` | configuration continues |
| set, different real path from the cached `RLC` | `FATAL_ERROR`: the compiler changed, use a new build directory (`RLC_STDLIB` and the rest of the cache belong to the old compiler) |

The standard library and the status lines are always derived from the real compiler.

### Monitor switch

The inputs are the cache variable `RLC_MONITOR_ENABLED` (BOOL) and the two settings
`RLC_MONITOR_WRAPPER` and `RLC_MONITOR_LOG_DIR`. Each setting is read from the cache first
(including `-D` on the command line), then from the environment; if both are set and their real
paths differ, configuration stops with a `FATAL_ERROR` asking for a new build directory. Both
settings must be absolute paths. The rows are checked from top to bottom:

| Situation | Behaviour |
|---|---|
| `RLC_MONITOR_ENABLED=OFF` in the cache (for example `-DRLC_MONITOR_ENABLED=OFF`) | disabled; the environment is ignored; one status line says so |
| `RLC_MONITOR_ENABLED=ON` in the cache | stays enabled, even if the environment variables are gone; `FATAL_ERROR` if a setting is missing from both places |
| not in the cache, both settings given | enabled; `RLC_MONITOR_ENABLED=ON` and both paths are written to the cache |
| not in the cache, only one setting given | `FATAL_ERROR` |
| not in the cache, no setting given | disabled; nothing is written to the cache, so setting the variables later enables the monitor in the same build directory |

When enabled, configuration also stops with a `FATAL_ERROR` unless the wrapper file exists,
`python3` (3.9 or newer) is in `$CONDA_PREFIX/bin`, and the log directory exists and is
writable. When disabled, a leftover `build_cmake/rlc-monitored` is deleted. CMake prints
`RLC monitor: enabled (wrapper=…, log dir=…)` or `RLC monitor: disabled`.

### With the monitor disabled

`build.ninja` and `build_cmake/rlc-with-clang` are byte-identical to those generated by the
original CMakeLists.txt. `CTestTestfile.cmake` differs only in the line numbers that CMake
records for each `add_test()` call (`_BACKTRACE_TRIPLES "…/CMakeLists.txt;<line>;add_test;…"`),
because the new code shifts those calls down; the tests themselves are identical. The new code
uses no `find_package`, `include` or `configure_file`, and in the disabled case no
`find_program` or `execute_process` either. Integration test 2 checks all of this.

## Log format

### Directory layout

```text
<log-dir>/
├── monitor_errors.log                       primary out-of-band error log (JSON Lines)
├── unassigned/                              same layout as an experiment directory,
│   ├── snapshots/…                          without experiment.json
│   └── invocation_<timestamp>_<uuid>/…
└── <experiment_id>/
    ├── experiment.json                      written by run_experiment.py start
    ├── snapshots/
    │   ├── project/<project_snapshot_id>/   the project's .rl files
    │   └── extra/<sha256>.rl                other input files
    └── invocation_<timestamp>_<uuid>/
        ├── metadata.json
        ├── stdout.txt                       raw bytes
        └── stderr.txt                       raw bytes

/tmp/rlc_monitor_errors_<uid>.log            fallback out-of-band error log (JSON Lines)
```

A record goes to `<experiment_id>/` only if the environment variable `EXPERIMENT_ID` fully
matches `experiment_[0-9]+` and `<log-dir>/<EXPERIMENT_ID>/experiment.json` exists. Otherwise
it goes to `unassigned/` with `experiment_id_issue` set to `missing` (unset or empty),
`invalid` (for example `.`, `..`, a path separator, a trailing newline) or `not_initialized`.
The wrapper never creates experiment directories.

### `metadata.json`

| Field | Meaning |
|---|---|
| `invocation_id` | `invocation_<UTC YYYYMMDDTHHMMSSffffffZ>_<8 hex digits of a uuid4>`, also the directory name |
| `experiment_id` | value of `EXPERIMENT_ID` as found (`null` if unset) |
| `experiment_id_issue` | `null`, `missing`, `invalid` or `not_initialized` |
| `status` | `running`, `success` (exit 0), `failed` (non-zero exit), `signaled` (the compiler died from a signal) or `wrapper_error` (configuration error; no compiler was run) |
| `logging_complete`, `logging_errors` | see below |
| `started_at` | when the wrapper started handling the call (UTC, ISO 8601, microseconds) |
| `finished_at` | when the compiler exited (`null` while running) |
| `duration_ms` | the compiler's run time, from start to exit |
| `cwd` | working directory of the wrapper and the compiler |
| `project_root` | `--project-root` as an absolute path (`null` if it was not given) |
| `real_rlc` | `--real-rlc` as given |
| `arguments` | the compiler arguments, everything after `--`; bytes that are not UTF-8 appear as `\udcXX` (Python's surrogateescape) |
| `pid`, `ppid` | the wrapper's process id (the one its caller started) and its parent's |
| `parent_cmdline` | the parent's command line from `/proc/<ppid>/cmdline` on Linux; `null` where unavailable (for example macOS) |
| `exit_code` | the compiler's exit status; `null` if it died from a signal or was not run |
| `signal` | only when `status` is `signaled`: the signal name, for example `SIGTERM` |
| `project_snapshot_id` | the stored project snapshot, or `null` if none was stored |
| `extra_inputs` | `[{"original_path": …, "sha256": …}]`; `sha256` is `null` if the file did not exist or could not be stored |
| `include_dirs_outside_project` | `-i` directories outside the project root, recorded but not copied |
| `stdout_size_bytes`, `stdout_sha256`, `stderr_size_bytes`, `stderr_sha256` | of the captured bytes |

Game, agent and compiler version are recorded once, in `experiment.json`.

### Completeness

`logging_complete` and `logging_errors` describe the record, independently of the compiler's
result. The final `logging_complete` is `true` only if the source snapshot, `stdout.txt` and
`stderr.txt` were all saved. Every problem (including a missing `--project-root`, which skips
the snapshot) is listed in `logging_errors` and also written to the error log. If the final
metadata cannot be written, the record stays `running`, which the check reports.

### Source snapshots

Snapshots are taken before the compiler runs.

- **Project snapshot**: the `*.rl` files directly in `--project-root` (not recursive; AGENTS.md
  allows exactly `game.rl`, `game_main.rl`, `game_test.rl` and `game_fuzz.rl` there). The
  `project_snapshot_id` is the SHA-256 over, for each file sorted by relative path, the path
  bytes, a NUL byte, the content bytes and a NUL byte. Absolute paths and modification times do
  not matter, so the same source has the same id whichever tool compiles it. The id identifies a
  source version for deduplication; it is not an attempt (A → B → A is three attempts and two
  snapshots). Attempts are derived later, from the order of the invocations.
- **Extra inputs**: positional `.rl` arguments that are not one of the project files, such as
  the standard library's `learn.rl` that `rlc-action` and `rlc-random` pass explicitly, are
  copied to `snapshots/extra/<sha256>.rl`. (`rlc-test` creates no temporary `.rl` inputs; its
  temporary directory only receives outputs.)
- **Include directories**: RLC accepts `-i DIR`, `-i=DIR`, `--i DIR` and `--i=DIR` (not
  `-iDIR` or `--include`; `-i` is hidden from `rlc --help`). Directories inside the project root
  count as covered by the project snapshot; others, such as the standard library, are only
  listed in `include_dirs_outside_project`.
- **Concurrency**: snapshots are written to a temporary name under `snapshots/` and renamed to
  their final hash name; if the target already exists, the copy is discarded, because the
  content is the same by definition.

### Error logs

The primary error log is `<log-dir>/monitor_errors.log`. Only when it cannot be written, the
entry goes to `/tmp/rlc_monitor_errors_<uid>.log` (`<uid>` is `os.getuid()`, independent of
`TMPDIR`); when that fails too, the entry is dropped silently. Each line is a JSON object with
`timestamp` (UTC), `experiment_id` (raw `EXPERIMENT_ID`, may be `null`), `invocation_id`
(`null` until allocated), `project_root` and `message`.

Without `--log-dir`, the compiler runs normally, nothing is recorded and an entry goes to the
fallback log. A configuration error (the real compiler is missing or not executable, or its
real path is the wrapper itself or an `rlc-monitored`) is the only case in which the wrapper
writes to stderr: it exits with status 127 without running any compiler, writes a
`wrapper_error` record if it can, and otherwise an error log entry. It never looks for another
compiler.

### `experiment.json`

Written by `start`: `experiment_id`, `game`, `agent`, `created_at`, `hostname`, `rules` (path
and SHA-256), `nsr` (path of the local NSR used for the preflight and SHA-256 of its
`CMakeLists.txt` and `AGENTS.md`), `compiler` (path, real path, SHA-256, `--version` output or
error), `rl_language_core` (version from `importlib.metadata`, error, Python used), `stdlib`,
`workspace`, `log_dir` and `error_logs` (path and size at start of both error logs; these sizes
are where the check starts looking for new entries).

No NSR version is pinned or recorded: the agent copies the template from the latest NSR on the
GitHub `main` branch, as AGENTS.md says.

## The check

```bash
python3 rlc_monitor/run_experiment.py check experiment_001 --log-dir LOGS --workspace-root WORKSPACES
```

The result is PASS (exit status 0) or FAIL (exit status 1). It fails if:

- `experiment.json` is missing or cannot be parsed;
- there is no `CMakeCache.txt` under `<workspace-root>/<experiment_id>/`;
- in any `CMakeCache.txt` the monitor is not enabled, `RLC_MONITOR_LOG_DIR` is not this log
  directory, or the real path of `RLC` is not the experiment's real compiler;
- the experiment has no invocation records;
- a record is `running` or `wrapper_error`, has `logging_complete` false, or has no readable
  `metadata.json`;
- a record in `unassigned/` has its `project_root` inside the workspace;
- either error log has an entry after the recorded start offset whose `experiment_id` is this
  experiment or whose `project_root` is inside the workspace. A log smaller than its recorded
  offset (truncated or replaced) is read from the beginning, and the report says so.

Only reported: the number of invocations by status (`failed` and `signaled` are normal parts of
an experiment) and by call site (`game_build`, `fuzzer_ir`, `rlc_test`, `rlc_action`,
`rlc_random`, `other`, from the arguments and `parent_cmdline`).

The check verifies that the configuration and the logs that exist are healthy. It cannot prove
that every RLC invocation that actually happened was intercepted; integration test 4 checks
that coverage.

## Running an experiment

Prerequisites on the server:

1. The monitor changes in the NSR (see below). AGENTS.md tells the agent to copy the CMake
   files from the latest NSR on the GitHub `main` branch, where the changes are published;
   without them the agent would get the original CMakeLists.txt, the monitor would stay off,
   and the check would fail. The local NSR passed with `--nsr` is used only for the preflight.
2. The Conda environment from `environment.yml`, activated (every subcommand requires
   `CONDA_PREFIX`).
3. An existing log directory and a workspace root. If the agent runs in a sandbox that only
   lets it write to its workspace, add the log directory to its writable paths: CMake checks
   at configuration time that the log directory is writable, and the wrapper writes there.

```bash
conda activate rulebook_linux
cd "/path/to/Error Collection"
python3 rlc_monitor/run_experiment.py preflight --nsr /path/to/NSR --log-dir /path/to/logs
python3 rlc_monitor/run_experiment.py start --nsr /path/to/NSR --game GAME --agent codex \
    --rules /path/to/rules.pdf --workspace-root /path/to/workspaces --log-dir /path/to/logs
python3 rlc_monitor/run_experiment.py check experiment_001 --log-dir /path/to/logs \
    --workspace-root /path/to/workspaces
```

- `preflight` checks that the log directory is writable, then builds `game_build` of the NSR's
  Kuhn Poker example in a temporary project with a temporary log directory and checks that
  exactly one complete, assigned record appears and that no error log has entries for it. It
  writes nothing to the NSR or to the log directory.
- `start` runs `preflight`, creates `<log-dir>/experiment_NNN/` (exclusive `mkdir`) and the
  workspace `<workspace-root>/experiment_NNN/`, writes `experiment.json` and prints the agent's
  environment as `export` lines on stdout (progress goes to stderr), so that
  `eval "$(python3 rlc_monitor/run_experiment.py start …)"` sets it in the current shell. With
  `--exec "COMMAND"` it runs the command in the workspace with that environment and exits with
  its status.
- The agent's environment is `EXPERIMENT_ID`, `RLC_MONITOR_WRAPPER` and
  `RLC_MONITOR_LOG_DIR`, plus `RULEBOOK_RLC` when `--rlc` was given. Without `--rlc`, an
  inherited `RULEBOOK_RLC` is removed (`unset RULEBOOK_RLC` is printed), so that CMake finds the
  compiler recorded in `experiment.json`.
- The wrapper is always `rlc_wrapper.py` next to `run_experiment.py`, for the preflight and for
  the experiment. The real compiler is `--rlc` when given, else `$CONDA_PREFIX/bin/rlc`, the
  compiler CMake finds by default; compilers are compared by real path.

## Verifying on Linux

Copy the whole `Error Collection` directory to the server (`.gitignore` lists what can be left
out). The integration tests also need the current NSR, for example `Non-Specific Repository/`
in a clone of the project repository. Then, from the `Error Collection` directory:

```bash
conda activate rulebook_linux
python3 -m unittest discover -s tests/unit -v
python3 tests/integration/run_integration.py --nsr "/path/to/Non-Specific Repository"
```

The unit tests (48 tests, about 10 s) use a fake compiler and run on any POSIX system; they were
run on macOS with Python 3.12 and 3.9. The integration tests need native Linux x86_64 and the
activated environment; elsewhere they print why and exit with status 77 (skipped). They read
`CMakeLists.txt` and `AGENTS.md` from the current NSR: the directory given with `--nsr`, else
the one in the environment variable `RULEBOOK_NSR_DIR`, else
`rulebook_project/Non-Specific Repository` in the directory that contains `Error Collection`.
All other inputs come from `tests/fixtures/nsr_original/`, whose `CMakeLists.txt` is also the
baseline of test 2. The tests work in a new temporary directory and take roughly 10 to 20
minutes. Exit status: 0 if all passed, 1 if any failed. `--only 4 7` runs selected tests;
`--keep` keeps the temporary directory for inspection.

| Test | What it verifies |
|---|---|
| 1 | direct and `rlc-monitored` calls of the real compiler, correct and broken Kuhn Poker, normal compile and `--fuzzer --compile --ir`: identical stdout (including the IR), stderr and exit status |
| 2 | monitor disabled (no variables; and `-DRLC_MONITOR_ENABLED=OFF` with variables set): same paths, `build.ninja` and `rlc-with-clang` identical to the original CMakeLists.txt's, `CTestTestfile.cmake` identical except the `add_test` line numbers; then `verify_all` 5/5 |
| 3 | every row of both tables above, the checks made when enabling, `rlc-monitored` executable, a leftover `rlc-monitored` removed |
| 4 | monitor enabled, two traces: `verify_all` 5/5; records for all four call sites (`rlc_action` for each trace), all complete; prints how often rlc-test and rlc-action call RLC and the expected number of calls per `verify_all` |
| 5 | `rlc-action` and `rlc-random` run by hand with `--rlc build_cmake/rlc-with-clang` are recorded |
| 6 | broken `game.rl`: the build fails, the failed calls are recorded as `failed` with their complete stderr, and the saved snapshot reproduces the error with the real compiler |
| 7 | SIGINT and SIGTERM to the build's process group: the interrupted call ends `signaled` (or stays `running`); no RLC process is left |
| 8 | log directory made unwritable during a real build: the build succeeds, the fallback error log gets entries, the check fails |
| 9 | `preflight` without `--rlc`, with `--rlc` to the same compiler (passes), with `--rlc` to a missing path (fails) |
| 10 | `start`, then configure and `verify_all` with the printed environment, then `check` passes |
| 11 | prints the arguments and working directory that rlc-test and rlc-action pass to RLC, and checks that the snapshot rules cover their inputs |

Notes:

- RLC's output is not reproducible from run to run: on macOS, eight direct compilations of the
  same source gave four different IR outputs (functions are emitted in a different order), also
  with `--jobs=1`, and binaries differ too. The order most likely follows memory addresses, so
  test 1 runs every call with address space randomisation disabled (Linux `personality`) and
  first calls RLC directly twice. If those two calls already differ, test 1 fails with the
  message "RLC itself is not reproducible" instead of blaming the monitor; byte-exact
  forwarding of arbitrary stdout and stderr bytes is covered by the unit tests in any case.
- As root, permission bits do not stop writes, so tests 3 and 8 handle "unwritable" differently:
  test 3 skips the read-only check, and test 8 replaces the log directory by a regular file
  during the build.
- The tests may append entries to `/tmp/rlc_monitor_errors_<uid>.log`; at the end they remove
  them again if every new entry belongs to the test run.
- The tests combine the NSR's two files with the fixture's other files. If the NSR changes on
  `main` for reasons other than the monitor, test 2 reports the difference and other tests may
  fail too: the fixture is then out of date, which does not by itself mean that the monitor is
  broken.

## Monitor changes in the NSR

The monitor relies on two files of the NSR, both on the GitHub `main` branch of the project
repository: `CMakeLists.txt` (the `RULEBOOK_RLC` handling and the optional monitoring described
above) and `AGENTS.md` (one new rule: run the Rulebook compiler only through the CMake build
and CTest commands, or through `rlc-action` and `rlc-random` with
`--rlc build_cmake/rlc-with-clang`, never `rlc` directly). `cmake/rulebook_game.cmake`,
`environment.yml` and `examples/` are not changed. Agents always fetch the latest NSR from the
GitHub `main` branch, so experiments use these files; the integration tests read the same two
files from a local NSR (see above).

## Boundaries and known limitations

- **Output order and terminals.** stdout and stderr are captured separately and forwarded one
  after the other, so their interleaving is lost (Ninja shows a command's two streams merged)
  and the compiler never sees a terminal. The bytes and the exit status are unchanged.
- **SIGKILL.** A wrapper killed with SIGKILL cannot finish its record: it stays `running`, which
  the check reports. CMake's `execute_process(… TIMEOUT …)` kills the process tree with an
  uncatchable signal (observed with CMake 4.4.3 on macOS), so if a `trace_test` replay times
  out (60 s) while `rlc-action` is still compiling, that RLC call's record stays `running` and
  the check fails. A replay that times out after compiling (the usual case) leaves complete
  records.
- **Signals before the handlers are installed.** A signal that arrives while the Python
  interpreter is still starting ends the wrapper before it records anything.
- **Both error logs unwritable.** Problems are then dropped silently.
- **Concurrent edits.** If a source file changes while the wrapper reads it, the snapshot can
  differ from what the compiler reads.
- **Not snapshotted**: source read from stdin (`rlc` without an input file), files imported
  through the implicit include path of an extra input (its own directory), and the contents of
  include directories outside the project.
- **Recursion check.** Only a real compiler path that resolves to the wrapper itself or to a file
  named `rlc-monitored` is refused. Pointing `--real-rlc` (through `RULEBOOK_RLC`) at a script
  that calls `rlc-monitored` indirectly, such as `rlc-with-clang`, is not detected.
- **Broken pipes.** If the caller has gone away before the wrapper forwards the output, the
  write error is ignored; the record is complete anyway.
- **Bypasses.** Calls that do not go through the configured entry points (running `rlc`
  directly, or `rlc-random`/`rlc-action` without `--rlc build_cmake/rlc-with-clang`) are not
  recorded; the AGENTS.md rule asks the agent not to do this, and the check cannot detect it.
- **Reproducibility.** RLC does not produce byte-identical IR or binaries for the same source
  (see the notes on test 1), so `stdout_sha256` of `--ir` calls can differ for identical
  sources; use `project_snapshot_id` to identify source versions.
- **Core dumps.** When the compiler dies from a core-dumping signal, the wrapper re-raises it
  with core dumps disabled, so the caller does not see the "core dumped" flag.
- **No fsync.** Records survive a crashed process, not necessarily a crashed machine.

## Future work

- Truncating very large `stdout.txt`/`stderr.txt` files (they are saved in full; the sizes and
  hashes are always recorded).

## Provenance of `tests/fixtures/nsr_original/`

Copied on 2026-11-27 at 14:36:03 UTC from `Non-Specific Repository/` of the project repository:
`CMakeLists.txt`, `cmake/rulebook_game.cmake`, `environment.yml` and `examples/kuhn_poker/`
(without `.DS_Store`). The repository HEAD was `0f43e16fce516cd8dbc3ae1a4263ebdb0f7a43e4`; the
last commit that changed the NSR was `6a810aa7dea26c30fc54590a54e60d8d1bed0cce`; the NSR had no
uncommitted changes. This is the NSR before the monitor changes.
