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