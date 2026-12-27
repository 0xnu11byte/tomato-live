"""Initialize a dedicated writable volume before dropping container privileges."""
import os
import pwd

if os.getuid() == 0:
    account = pwd.getpwnam("tomato")
    os.chown("/var/data", account.pw_uid, account.pw_gid)
    os.setgroups([])
    os.setgid(account.pw_gid)
    os.setuid(account.pw_uid)

os.execvp("python", ["python", "-m", "uvicorn", "tomato.main:app",
                     "--host", "0.0.0.0", "--port", os.getenv("PORT", "8000"),
                     "--timeout-graceful-shutdown", "10"])
