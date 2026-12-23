# PlatformIO pre-build script: stamps the firmware with a version string (FW_VERSION).
# Order: FW_VERSION env var > `git describe` (v1.3, or v1.3-4-gabc1234 between tags, +dirty if edited) > "dev".
import os, subprocess
Import("env")

ver = os.environ.get("FW_VERSION", "").strip()
if not ver:
    try:
        ver = subprocess.check_output(
            ["git", "describe", "--tags", "--always", "--dirty=+"],
            cwd=env.subst("$PROJECT_DIR"), stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        ver = ""
ver = ver or "dev"
print("Roost firmware version:", ver)
env.Append(CPPDEFINES=[("FW_VERSION", env.StringifyMacro(ver))])
