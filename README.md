# powershell-terminal

Hermes plugin that registers a `powershell` terminal backend on Windows, so
terminal commands run in **powershell.exe** instead of Git Bash.

## Why

Hermes' built-in `local` terminal backend runs every command through Git Bash
(MSYS) on Windows. Bash expands `$_` / `$var` out of double-quoted inline
PowerShell, mangles `/PID`-style native flags, and forces POSIX syntax on a
Windows machine. The recurring "bash ate the `$`" bug class disappears when
there is no bash in the kill/command path: this backend is the shell.

## What it changes

- `terminal.backend = powershell` runs every command through PowerShell on the
  host filesystem (same cwd tracking, same terminal-tool contract).
- File tools, approvals and everything else are untouched.

Deliberate deltas vs the bash backend: no cross-call env snapshot, no
secret-handoff pipe, no bash PIPESTATUS reporting.

## Install

```
hermes plugins install <this repo>        # or drop the dir into ~/.hermes/plugins/
hermes config set terminal.backend powershell
# restart the gateway (/restart in chat)
```

## Test

```
python tests/standalone_test.py           # 6/6 contract behaviors, exit 0 = green
```

Covers: `$` survives, stdout visible, cwd observed, `cd` tracked across calls,
native exit-code propagation, missing-command nonzero, dead-cwd fallback.

## Layout

- `__init__.py` — provider + `PowerShellEnvironment` (subclasses the core
  `BaseEnvironment`; only the shell-facing seams are replaced)
- `plugin.yaml` — manifest
- `tests/standalone_test.py` — evaluator (also wired as the rsidd eval contract)
- `.rsidd/eval.toml` — guarded-dev evaluator contract

## License

MIT — see LICENSE. Author: ponzles (with Hermes Agent).
## Core compatibility fixes

The core file tools and terminal guards assume a POSIX shell on Windows
(Git Bash). Under `powershell` those assumptions break, so `register()`
installs two guarded monkey-patches (kill switch: `HERMES_PS_TERMINAL_COMPAT=0`,
applied only when `terminal.backend = powershell`):

- **Native file I/O** — `read_file` / `search_files` / `write_file` probe the
  host with bash one-liners (`[ -f ]`, `wc -c`, `mktemp`/`readlink` write
  wrappers) that powershell.exe cannot parse, surfacing as "Terminal
  environment unavailable: could not stat <path>". The shell-free Python fast
  path is re-enabled for environments this plugin creates (paths are native
  Windows paths, not MSYS), so file tools work under PowerShell.
- **`&` guard** — the foreground guard rejects `cmd &` as shell backgrounding;
  in PowerShell `& exe args` is the synchronous *call operator* and a trailing
  `&` is a parse error, so the `&` rule is dropped for this backend while the
  nohup/disown and long-lived-server rules stay.

`hermes plugins validate` flags "no core override" for these patches — the
same accepted exception as the `harness-fixes` plugin. Restart the gateway
after enabling.
