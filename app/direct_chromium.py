"""Run Chromium directly -- no Playwright driver -- for worker mode.

In worker mode MicroOS never drives pages itself: clients borrow the browser
over the CDP gateway and bring their own Playwright. Playwright here was only
starting Chromium, and that costs a whole Node.js driver process (~90 MB RSS)
for the life of the service. On a small box (512 MB) that is the difference
between a browser fitting or not.

This launches the headless shell with the flags Playwright would have used
for a CDP-driven browser, waits until its DevTools endpoint answers, and
reports when the process exits so the pool can relaunch it.
"""

from __future__ import annotations

import asyncio
import glob
import os
import shlex
import shutil
import tempfile
from pathlib import Path

import httpx

# Chromium processes started here, so a hard shutdown can still kill them.
_LIVE_PIDS: set[int] = set()


def kill_all() -> None:
    """Kill every Chromium this module started (for exits that skip cleanup)."""
    for pid in list(_LIVE_PIDS):
        try:
            os.kill(pid, 9)
        except OSError:
            pass
        _LIVE_PIDS.discard(pid)


def reap_orphans() -> int:
    """Kill Chromium left behind by an earlier MicroOS that was killed outright.

    On Linux the kernel does this (PR_SET_PDEATHSIG); elsewhere a hard-killed
    MicroOS leaves its Chromium running. Only processes that were re-parented
    to init AND use our own profile directory are touched.
    """
    import subprocess  # noqa: PLC0415

    try:
        out = subprocess.run(["ps", "-Ao", "pid=,ppid=,command="], capture_output=True, text=True, timeout=5).stdout
    except Exception:  # noqa: BLE001
        return 0
    killed = 0
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or parts[1] != "1" or "--user-data-dir=" not in parts[2] or "microos-chromium-" not in parts[2]:
            continue
        try:
            os.kill(int(parts[0]), 9)
            killed += 1
        except (OSError, ValueError):
            pass
    if killed:
        print(f"[microos] reaped {killed} orphaned Chromium process(es) from an earlier run", flush=True)
    return killed


def _die_with_parent() -> None:
    """Linux: have the kernel kill Chromium if MicroOS itself dies (even SIGKILL).
    Playwright's driver pipe used to guarantee this; without it Chromium would outlive us."""
    try:
        import ctypes  # noqa: PLC0415

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        PR_SET_PDEATHSIG = 1
        libc.prctl(PR_SET_PDEATHSIG, 9)
    except Exception:  # noqa: BLE001 - not Linux: kill_all() and the parent watch cover it
        pass


def _browsers_dirs() -> list[Path]:
    dirs = []
    if os.getenv("PLAYWRIGHT_BROWSERS_PATH"):
        dirs.append(Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]))
    home = Path.home()
    dirs += [home / ".cache" / "ms-playwright", home / "Library" / "Caches" / "ms-playwright"]
    return [d for d in dirs if d.is_dir()]


def _revision(path: str) -> int:
    for part in Path(path).parts:
        if part.startswith(("chromium_headless_shell-", "chromium-")):
            try:
                return int(part.rsplit("-", 1)[1])
            except ValueError:
                return 0
    return 0


def find_chromium_executable() -> str | None:
    """MICROOS_CHROMIUM_EXECUTABLE, else the newest Playwright-installed headless
    shell (lighter than full Chromium), else full Chromium."""
    configured = os.getenv("MICROOS_CHROMIUM_EXECUTABLE", "").strip()
    if configured:
        return configured if os.path.exists(configured) else None
    shells: list[str] = []
    full: list[str] = []
    for d in _browsers_dirs():
        shells += glob.glob(str(d / "chromium_headless_shell-*" / "chrome-headless-shell-*" / "chrome-headless-shell"))
        shells += glob.glob(str(d / "chromium_headless_shell-*" / "chrome-linux" / "headless_shell"))
        full += glob.glob(str(d / "chromium-*" / "chrome-linux*" / "chrome"))
        full += glob.glob(str(d / "chromium-*" / "chrome-mac*" / "*.app" / "Contents" / "MacOS" / "*"))
    for candidates in (shells, full):
        existing = [c for c in candidates if os.access(c, os.X_OK)]
        if existing:
            return max(existing, key=_revision)
    return None


def chromium_args(cdp_port: int, user_data_dir: str, proxy_url: str | None, window: tuple[int, int], headless_shell: bool) -> list[str]:
    args = [
        # Loopback only. Outside apps reach it through the token-checked gateway.
        f"--remote-debugging-port={cdp_port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={user_data_dir}",
        # What Playwright passes for an automated, headless browser.
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-default-apps",
        "--disable-sync",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-breakpad",
        "--disable-client-side-phishing-detection",
        "--disable-component-extensions-with-background-pages",
        "--disable-component-update",
        "--disable-hang-monitor",
        "--disable-ipc-flooding-protection",
        "--disable-popup-blocking",
        "--disable-prompt-on-repost",
        "--disable-search-engine-choice-screen",
        "--metrics-recording-only",
        "--password-store=basic",
        "--use-mock-keychain",
        "--force-color-profile=srgb",
        "--hide-scrollbars",
        "--mute-audio",
        # Headless paints a narrow surface into wide recordings without these.
        f"--window-size={window[0]},{window[1]}",
        "--force-device-scale-factor=1",
    ]
    if not headless_shell:
        args.append("--headless=new")
    if proxy_url:
        # Every request goes through the egress proxy -- including loopback,
        # which Chromium would otherwise bypass (Playwright adds this too).
        args += [f"--proxy-server={proxy_url}", "--proxy-bypass-list=<-loopback>"]
    from stealth import stealth_launch_flags
    args += stealth_launch_flags()
    args += shlex.split(os.getenv("MICROOS_CHROMIUM_ARGS", ""))
    args.append("about:blank")
    return args


class DirectChromium:
    """One Chromium process with a DevTools port. `on_exit` fires if it dies."""

    def __init__(self, cdp_port: int, proxy_url: str | None, window: tuple[int, int], on_exit) -> None:
        self.cdp_port = cdp_port
        self.proxy_url = proxy_url
        self.window = window
        self.on_exit = on_exit
        self.proc: asyncio.subprocess.Process | None = None
        self.ready = False
        self._profile: str | None = None
        self._watch: asyncio.Task | None = None
        self._stopping = False

    @property
    def alive(self) -> bool:
        return self.ready and self.proc is not None and self.proc.returncode is None

    async def start(self, timeout_s: float = 30.0) -> None:
        exe = find_chromium_executable()
        if not exe:
            raise RuntimeError(
                "No Chromium found. Install it with `playwright install --only-shell chromium` "
                "or set MICROOS_CHROMIUM_EXECUTABLE."
            )
        reap_orphans()
        self._profile = tempfile.mkdtemp(prefix="microos-chromium-")
        headless_shell = "headless_shell" in exe or exe.endswith("chrome-headless-shell")
        args = chromium_args(self.cdp_port, self._profile, self.proxy_url, self.window, headless_shell)
        self.ready = False
        self._stopping = False
        self.proc = await asyncio.create_subprocess_exec(
            exe,
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            preexec_fn=_die_with_parent if os.name == "posix" and os.uname().sysname == "Linux" else None,
        )
        _LIVE_PIDS.add(self.proc.pid)
        deadline = asyncio.get_running_loop().time() + timeout_s
        async with httpx.AsyncClient(timeout=2) as client:
            while True:
                if self.proc.returncode is not None:
                    raise RuntimeError(f"Chromium exited during startup (code {self.proc.returncode})")
                try:
                    r = await client.get(f"http://127.0.0.1:{self.cdp_port}/json/version")
                    if r.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if asyncio.get_running_loop().time() > deadline:
                    await self.stop()
                    raise RuntimeError("Chromium didn't open its DevTools port in time")
                await asyncio.sleep(0.2)
        self.ready = True
        self._watch = asyncio.get_running_loop().create_task(self._wait_exit(self.proc))
        print(f"[microos] Chromium started directly (pid {self.proc.pid}, no Playwright driver): {Path(exe).name}", flush=True)

    async def _wait_exit(self, proc: asyncio.subprocess.Process) -> None:
        code = await proc.wait()
        _LIVE_PIDS.discard(proc.pid)
        self.ready = False
        if not self._stopping and proc is self.proc:
            print(f"[microos] Chromium exited (code {code})", flush=True)
            self.on_exit()

    async def stop(self) -> None:
        self._stopping = True
        self.ready = False
        proc = self.proc
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        if self._profile:
            shutil.rmtree(self._profile, ignore_errors=True)
            self._profile = None

    def crash_for_test(self) -> None:
        if self.proc and self.proc.returncode is None:
            self.proc.kill()


def direct_mode_enabled() -> bool:
    """Worker mode uses direct Chromium unless MICROOS_BROWSER_DRIVER=playwright."""
    driver = os.getenv("MICROOS_BROWSER_DRIVER", "").strip().lower()
    if driver in ("playwright", "direct"):
        return driver == "direct"
    return os.getenv("MICROOS_MODE", "").strip().lower() == "worker"

