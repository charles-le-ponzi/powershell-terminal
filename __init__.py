"""powershell-terminal — Windows terminal backend that runs commands in PowerShell.

Why: Hermes' built-in ``local`` terminal backend runs every command through
Git Bash (MSYS) on Windows. Bash eats ``$_``/``$var`` out of double-quoted
inline PowerShell, mangles ``/PID``-style native flags, and forces POSIX
syntax on a Windows machine — the recurring "bash ate the $" class of bugs.

This plugin registers a ``powershell`` terminal backend: same host filesystem
and cwd tracking as ``local``, but the shell is ``powershell.exe`` and ``$``
reaches it byte-for-byte. Nothing else changes: file tools, approvals and the
terminal tool contract stay identical.

Activate: ``hermes config set terminal.backend powershell`` then restart.

Known deliberate deltas vs the bash ``local`` backend:
  * no cross-call env snapshot (``export``-style persistence is bash-shaped)
  * no secret-handoff pipe (secrets arrive via process env as usual)
  * pipeline per-segment statuses (bash PIPESTATUS) are not reported
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from typing import Any, Optional

logger = logging.getLogger(__name__)

BACKEND_NAME = "powershell"

try:
    from terminal_backends.environment import BaseEnvironment
except Exception:  # pragma: no cover - core not importable (standalone test)
    BaseEnvironment = None  # type: ignore[assignment]

try:
    from agent.terminal_env_provider import TerminalEnvironmentProvider
except Exception:  # pragma: no cover
    TerminalEnvironmentProvider = None  # type: ignore[assignment]


# --- markers: must match terminal_backends.environment_session_env formats ---
# Lines look like \n<marker><value><marker>\n; the parser splits on the pair.
def _cwd_marker(sid: str) -> str:
    return f"__HERMES_CWD_{sid}__"


def _cwd_fallback_marker(sid: str) -> str:
    return f"__HERMES_CWDFB_{sid}__"


def _ps_quote(value: Any) -> str:
    """PowerShell single-quoted literal ('' escapes an embedded quote)."""
    return "'" + str(value).replace("'", "''") + "'"


def _resolve_initial_cwd(cwd: str) -> str:
    try:
        from terminal_backends.local import _resolve_local_initial_cwd
        return _resolve_local_initial_cwd(cwd)
    except Exception:
        expanded = os.path.expanduser(cwd) if cwd else os.getcwd()
        return expanded or os.getcwd()


def _resolve_safe(cwd: str):
    """Host-side cwd resolution: use it, else nearest existing ancestor, else home."""
    if cwd and os.path.isdir(cwd):
        return cwd, None
    requested = cwd
    probe = cwd or os.path.expanduser("~")
    while probe and not os.path.isdir(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    if probe and os.path.isdir(probe):
        return probe, {"requested": requested, "used": probe}
    home = os.path.expanduser("~")
    return home, {"requested": requested, "used": home}


class PowerShellEnvironment(BaseEnvironment):
    """Host-local execution environment whose shell is powershell.exe."""

    uses_host_filesystem = True

    def __init__(self, cwd: str = "", timeout: int = 60, env: Optional[dict] = None,
                 persistent: bool = True) -> None:
        super().__init__(cwd=_resolve_initial_cwd(cwd), timeout=timeout, env=env,
                         persist_env=persistent)
        self._snapshot_ready = True      # no bash snapshot; PS profile not sourced
        self._prefer_nonlogin = True     # login shell is a bash concept
        self._stdin_mode = "pipe"        # stdin flows to the process, no heredoc
        self._secret_handoff = None
        self._hermes_ps_shell = True     # compat marker (see _install_compat_fixes)

    # --- path quoting: host paths, no MSYS conversion ---
    def _quote_shell_path(self, path: str) -> str:
        return _ps_quote(path)

    def _quote_cwd_for_cd(self, cwd: str) -> str:
        return _ps_quote(cwd)

    def _usable_cwd(self, cwd: str):
        return _resolve_safe(cwd or self.cwd)

    def _spawn_cwd(self) -> str:
        return _resolve_safe(self.cwd)[0]

    def _secret_dump_args(self) -> dict:
        return {}

    def get_temp_dir(self) -> str:
        """Base default is a POSIX-style path; staging needs a real Windows dir."""
        return tempfile.gettempdir()

    def cleanup(self) -> None:
        """No persistent sandbox; staged .ps1 files self-delete in their finally."""
        return None

    # --- the PowerShell wrapper script ---
    def _wrap_command(self, command: str, cwd: str, *, cwd_fallback: bool = False) -> str:
        cwd_mark = _cwd_marker(self._session_id)
        fb_mark = _cwd_fallback_marker(self._session_id)
        lines = [
            "$ErrorActionPreference = 'Continue'",
            "$global:LASTEXITCODE = $null",
            "$__eb = $global:Error.Count",
            "$__ok = $true",
            f"$__d = {_ps_quote(cwd)}",
            "$__fb = $false",
            "while (-not (Test-Path -LiteralPath $__d -PathType Container)) { "
            "$__p = Split-Path -Path $__d -Parent; "
            "if ([string]::IsNullOrEmpty($__p) -or $__p -eq $__d) { break }; "
            "$__d = $__p; $__fb = $true }",
            "if (-not (Test-Path -LiteralPath $__d -PathType Container)) { $__d = $HOME; $__fb = $true }",
            "Set-Location -LiteralPath $__d",
            # Out-Host forces synchronous host writes: PS buffers the success stream and an
            # `exit` later in the script drops that buffer on a PIPE (stderr survives).
            # try/catch: a TERMINATING error (command-not-found) aborts the script before
            # the exit logic otherwise runs; catch keeps it alive and marks failure.
            "try { & {",
            command,
            "} | Out-Host } catch { $_ | Out-String | Write-Host; $__ok = $false }",
            "$__le = $global:LASTEXITCODE",
            "$__loc = (Get-Location).ProviderPath",
            "if ($__fb) { [Console]::Out.Write(\"`n\" + " + _ps_quote(fb_mark) + " + $__loc + "
            + _ps_quote(fb_mark) + " + \"`n\") }",
            "[Console]::Out.Write(\"`n\" + " + _ps_quote(cwd_mark) + " + $__loc + "
            + _ps_quote(cwd_mark) + " + \"`n\")",
            "if ($null -ne $__le) { exit $__le } elseif (($global:Error.Count -gt $__eb) -or -not $__ok) { exit 1 } else { exit 0 }",
        ]
        # NOTE: $? is FALSE after a native exe with nonzero exit, so test $LASTEXITCODE first.
        return "\n".join(lines)

    # --- process launch ---
    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120,
                  stdin_data: Optional[str] = None) -> "subprocess.Popen":
        exe = shutil.which("powershell.exe") or shutil.which("powershell")
        if not exe:
            raise RuntimeError("powershell.exe not found on PATH")
        temp_dir = self.get_temp_dir() or tempfile.gettempdir()
        os.makedirs(temp_dir, exist_ok=True)
        script_path = os.path.join(temp_dir, f"hermes-ps-{uuid.uuid4().hex[:12]}.ps1")
        with open(script_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("try {\n")
            fh.write(cmd_string)
            fh.write("\n} finally { Remove-Item -LiteralPath $PSCommandPath -Force "
                     "-ErrorAction SilentlyContinue }\n")
        args = [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", script_path]
        try:
            from terminal_backends.local import windows_hide_flags
            flags = windows_hide_flags()
        except Exception:
            flags = 0
        proc = subprocess.Popen(
            args, text=True, encoding="utf-8", errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            cwd=self._spawn_cwd(), creationflags=flags,
        )
        if stdin_data is not None:
            with contextlib.suppress(OSError, ValueError):
                proc.stdin.write(stdin_data)
                proc.stdin.close()
        return proc


class PowerShellBackendProvider(TerminalEnvironmentProvider):
    name = BACKEND_NAME
    display_name = "PowerShell (Windows host)"
    is_remote = False
    is_container = False
    session_isolated_when_nonpersistent = False
    supports_streams = False
    serves_hosted_scopes = False

    @property
    def description(self) -> str:
        return "Run commands in PowerShell on the Windows host (no Git Bash)."

    @property
    def env_description(self) -> str:
        return "PowerShell on the Windows host"

    @property
    def default_cwd(self) -> Optional[str]:
        return None

    def is_available(self) -> bool:
        return shutil.which("powershell.exe") is not None

    def create_environment(self, *, cwd: str, timeout: int, task_id: str = "default",
                           image: Optional[str] = None,
                           container_config: Optional[dict] = None, **kwargs: Any):
        return PowerShellEnvironment(cwd=cwd, timeout=timeout, persistent=True)


def register(ctx) -> None:
    if BaseEnvironment is None or TerminalEnvironmentProvider is None:
        logger.error("powershell-terminal: core imports unavailable; staying inactive")
        return
    try:
        ctx.register_terminal_environment_provider(PowerShellBackendProvider())
        logger.info("powershell-terminal: registered %r backend", BACKEND_NAME)
    except Exception:
        logger.exception("powershell-terminal: registration failed")
    _install_compat_fixes()

# ---------------------------------------------------------------------------
# Core compatibility fixes (harness-fixes pattern: guarded monkey-patches,
# env kill switch, idempotent markers). The core file tools and the terminal
# guards assume a POSIX shell on Windows (Git Bash). Under this backend that
# is false: their bash-syntax probes die in powershell.exe, and the `&`
# background guard misreads the PowerShell call operator.
#
# Backend detection happens AT CALL TIME, not at register(): plugin load runs
# before the gateway config is fully live, so a register-time check reads the
# backend as unset and skips (observed 2026-12-15 21:33 boot).
# ---------------------------------------------------------------------------

_PATCH_MARKER = "_hermes_ps_compat_patched"


def _compat_disabled() -> bool:
    val = os.getenv("HERMES_PS_TERMINAL_COMPAT", "").strip().lower()
    return val in ("0", "false", "no", "off")


def _backend_is_powershell() -> bool:
    try:
        from hermes_cli.config import load_config
        cfg = load_config() or {}
        term = cfg.get("terminal") or {}
        return str(term.get("backend") or "").strip().lower() == BACKEND_NAME
    except Exception:
        return False


def _fix_native_file_io() -> None:
    """read_file/search_files/write_file probe the host with POSIX one-liners
    (``if [ -f ]``/``wc -c`` stat probes, ``mktemp``/``readlink`` write wrappers).
    Under powershell.exe they fail to parse, which core reports as
    "Terminal environment unavailable: could not stat <path>". The shell-free
    Python fast path is gated on ``sys.platform != "win32"`` because the
    Git-Bash backend holds MSYS-style paths there; this backend holds NATIVE
    paths, so the fast path is correct. Enable it for envs this plugin makes
    (call-time env marker, no config dependency)."""
    from tools.builtin.files.operations import Shell
    if getattr(Shell, _PATCH_MARKER, False):
        return
    orig = Shell.native_read_enabled

    def patched(self):
        if getattr(self.env, "_hermes_ps_shell", False) and self.host_fs:
            flag = os.environ.get("HERMES_NATIVE_FILE_READ", "1").strip().lower()
            return flag not in ("0", "false", "no", "off")
        return orig(self)

    Shell.native_read_enabled = patched
    setattr(Shell, _PATCH_MARKER, True)


def _fix_amp_guard() -> None:
    """The foreground guard rejects ``cmd &`` as shell backgrounding. In
    powershell.exe ``& exe args`` is the CALL OPERATOR (synchronous) and a
    trailing ``&`` is a parse error, so every ``&`` hit is a false positive
    under this backend. Re-evaluate the guidance without the ``&`` entry
    (nohup/disown and long-lived-server rules keep working). Backend check is
    per-call: under a bash backend the original guard runs unchanged."""
    import tools.terminal_tool as tt
    import tools.terminal_tool_guards as tg
    if getattr(tt, _PATCH_MARKER, False):
        return
    orig = tt._foreground_background_guidance
    no_amp = [(pred, msg) for pred, msg in tg._FOREGROUND_GUIDANCE
              if not msg.startswith("Foreground command uses '&'")]

    def patched(command):
        if not _backend_is_powershell():
            return orig(command)
        if tg._looks_like_help_or_version_command(command):
            return None
        unquoted = tg._strip_quotes(command)
        return next((msg for pred, msg in no_amp if pred(unquoted)), None)

    tt._foreground_background_guidance = patched
    setattr(tt, _PATCH_MARKER, True)


def _install_compat_fixes() -> None:
    """Apply the core compat patches; called from register() at gateway load."""
    if os.name != "nt" or _compat_disabled():
        return
    for fix in (_fix_native_file_io, _fix_amp_guard, _fix_heredoc_mask):
        try:
            fix()
            logger.info("powershell-terminal: compat fix installed: %s", fix.__name__)
        except Exception:
            logger.exception("powershell-terminal: compat fix failed: %s", fix.__name__)


_PS_INERT_WRITERS = re.compile(
    r'(?i)^\s*(?:[A-Za-z_][\w]*=\S*\s+)*(?:Set-Content|Add-Content|Out-File|New-Item|Write-Output'
    r'|Copy-Item|Move-Item|cp|mv)(?=\s|$)')
_PS_PIPE_WRITER = re.compile(r'(?i)^\s*\|\s*(?:Set-Content|Add-Content|Out-File)(?:\s|$)')


def _mask_ps_here_strings(command: str) -> str:
    """Blank the body of PowerShell single-quoted here-strings (@'...'@) that
    are inert file-write payloads, so the gateway-lifecycle guard's substring
    scan does not fire on documentation text. Fail closed: only mask when the
    opener is single-quoted, the terminator is at column 0, the head has no
    $()/backtick substitution, nothing executable follows the terminator
    (;, &&, ||, &) and the consumer is an inert writer (direct or piped)."""
    opener = chr(64) + chr(39)
    if opener not in command:
        return command
    out = command
    for _ in range(64):
        m = re.search(re.escape(opener), out)
        if not m:
            break
        head, tail = out[:m.start()], out[m.end():]
        if not re.match(r'^ *(?:\r?\n)', tail):
            break
        if chr(36) + '(' in head or chr(96) in head:
            break
        term = re.search(r"(?m)^'@", out[m.end():])
        if not term:
            break
        be = m.end() + term.start()
        after = out[m.end() + term.end():]
        if re.match(r'^\s*(?:;|&&|\|\||&)', after):
            break
        if not (_PS_INERT_WRITERS.search(head) or _PS_PIPE_WRITER.search(after)):
            break
        out = out[:m.end()] + '\n' * out[m.end():be].count('\n') + out[be:]
    return out


def _fix_heredoc_mask() -> None:
    """The gateway-lifecycle guard substring-matches restart/stop/uninstall
    command text even inside inert file-write payloads (docs written via
    here-strings). Core already masks inert BASH heredoc bodies before
    scanning (approval.detection.shell_heredoc.strip_inert_heredoc_bodies);
    teach the same mask about PowerShell single-quoted here-strings consumed
    by inert writers. Guard imports the function lazily at call time, so the
    module-attribute patch binds. Backend-gated per call; fail closed."""
    import approval.detection.shell_heredoc as sh
    if getattr(sh, _PATCH_MARKER, False):
        return
    orig = sh.strip_inert_heredoc_bodies

    def patched(cmd, *, mask_code_consumers=True):
        if _backend_is_powershell():
            cmd = _mask_ps_here_strings(cmd)
        return orig(cmd, mask_code_consumers=mask_code_consumers)

    sh.strip_inert_heredoc_bodies = patched
    setattr(sh, _PATCH_MARKER, True)
