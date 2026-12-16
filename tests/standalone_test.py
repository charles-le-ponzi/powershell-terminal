"""Standalone evaluator for the powershell-terminal plugin.

Runs the PowerShellEnvironment through the real BaseEnvironment machinery and
checks the six contract behaviors. Exits 1 on any failure so rsidd eval scores 0.
"""
import importlib.util
import sys

PLUGIN = r"C:\Users\edoud\AppData\Local\hermes\plugins\powershell-terminal\__init__.py"

spec = importlib.util.spec_from_file_location("pst", PLUGIN)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
assert m.BaseEnvironment is not None, "core import failed"

env = m.PowerShellEnvironment(cwd="H:/HermesWorkspace", timeout=60)
failures = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f" | {detail}" if detail else ""))
    if not ok:
        failures.append(name)


r1 = env.execute("$x = 1..3 | ForEach-Object { $_ * 2 }; Write-Output $x", timeout=60)
out1 = (r1.get("output") or "").replace("\r\n", "\n").strip()
check("dollar-survives", r1.get("returncode") == 0 and "2" in out1 and "6" in out1
      and "4" in out1, repr(out1[:80]))

r2 = env.execute("Get-Location", timeout=60)
out2 = (r2.get("output") or "")
check("stdout-visible", r2.get("returncode") == 0 and "HermesWorkspace" in out2, repr(out2[:80]))
check("cwd-observed", r2.get("cwd_observed") is True and r2.get("cwd", "").endswith("HermesWorkspace"),
      str(r2.get("cwd")))

r3 = env.execute("cd C:/Windows; Get-Location", cwd=env.cwd, timeout=60, allow_cwd_fallback=True)
check("cd-tracked", env.cwd.replace("\\", "/").lower().startswith("c:/windows"), env.cwd)

r4 = env.execute("cmd /c exit 7", timeout=60)
check("native-exit-code", r4.get("returncode") == 7, str(r4.get("returncode")))

r5 = env.execute("thiscmd-does-not-exist-xyz", timeout=60)
check("missing-cmd-nonzero", r5.get("returncode") != 0, str(r5.get("returncode")))

r6 = env.execute("cd C:/HermesWorkspace/no/such/dir; Get-Location",
                 cwd="C:/HermesWorkspace/no/such/dir", timeout=60, allow_cwd_fallback=True)
check("dead-cwd-fallback", r6.get("returncode") != 0 and r6.get("cwd_observed") is True,
      repr((r6.get("output") or "")[:80]))

print(f"\n{6 - len(failures)}/6 passed")
sys.exit(1 if failures else 0)