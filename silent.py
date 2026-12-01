# -*- coding: utf-8 -*-
"""静默模式：后台跑计划任务，开机自启、不显示窗口，主程序里可随时终止。

设计要点
  1. 静默进程就是 `moli.py --silent`，用 pythonw.exe 启动（没有控制台窗口，也没有 Qt 界面）；
  2. 它和主程序共用同一份 data/：登录态、计划、设备身份都从 data/plan.json 读，
     所以主程序里登录过一次、保存过计划，静默进程就能直接用；
  3. 停机靠 data/silent/stop 标记文件（进程每次循环都看），主程序点"停止"即写标记，
     来不及再 taskkill；进程退出时自己删 pid 文件；
  4. 开机自启用 HKCU\\...\\Run 注册表项，值是 `"pythonw.exe" "moli.py" --silent`，
     关掉开关就删掉这个值（不动系统里别的东西）。
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SILENT_DIR = ROOT / "data" / "silent"
PID_FILE = SILENT_DIR / "pid"
STOP_FILE = SILENT_DIR / "stop"
STATE_FILE = SILENT_DIR / "state.json"
LOG_FILE = ROOT / "logs" / "silent.log"

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "MoliCloudSportsSilent"

# Windows 进程操作常量
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_DETACHED_PROCESS = 0x00000008
_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200


def _ensure_dir() -> None:
    SILENT_DIR.mkdir(parents=True, exist_ok=True)
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)


def pythonw_path() -> str:
    """优先用 pythonw.exe：它不弹控制台窗口（python.exe 会闪一个黑框）。"""
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    if candidate.is_file():
        return str(candidate)
    return str(exe)


def _run_command() -> str:
    return f'"{pythonw_path()}" "{ROOT / "moli.py"}" --silent'


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    handle = ctypes.windll.kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def read_pid() -> int | None:
    try:
        return int(PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def running_pid() -> int | None:
    pid = read_pid()
    if pid and pid_alive(pid):
        return pid
    return None


# ── 开机自启（注册表）────────────────────────────────────────────────────

def _winreg():
    import winreg  # noqa: PLC0415 - 只在 Windows 上用

    return winreg


def autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    winreg = _winreg()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, RUN_VALUE)
            return bool(str(value).strip())
    except FileNotFoundError:
        return False
    except OSError:
        return False


def autostart_set(enabled: bool) -> bool:
    """打开/关闭开机自启。返回是否成功。"""
    if os.name != "nt":
        return False
    winreg = _winreg()
    try:
        if enabled:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, _run_command())
        else:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                    winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass
        return True
    except OSError:
        return False


# ── 状态 / 启停 ──────────────────────────────────────────────────────────

def status() -> dict:
    _ensure_dir()
    pid = running_pid()
    plan_session = False
    plan_file = ROOT / "data" / "plan.json"
    try:
        plan = json.loads(plan_file.read_text(encoding="utf-8"))
        plan_session = bool((plan.get("session") or {}).get("token"))
    except (OSError, ValueError):
        plan_session = False
    return {
        "running": bool(pid),
        "pid": pid or 0,
        "autostart": autostart_enabled(),
        "command": _run_command(),
        "pythonw": pythonw_path(),
        "has_session": plan_session,
        "log": str(LOG_FILE),
        "dir": str(SILENT_DIR),
    }


def start(wait_seconds: float = 10.0) -> dict:
    """以静默方式拉起一个后台进程；已经在跑就直接返回。"""
    _ensure_dir()
    if running_pid():
        return status()
    try:
        STOP_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    flags = _DETACHED_PROCESS | _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(
            [pythonw_path(), str(ROOT / "moli.py"), "--silent"],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
    except OSError as exc:
        return {**status(), "error": f"启动失败：{exc}"}
    deadline = time.time() + max(0.0, wait_seconds)
    while time.time() < deadline:
        if running_pid():
            break
        time.sleep(0.25)
    return status()


def stop(wait_seconds: float = 8.0) -> dict:
    """让静默进程自己收尾退出；超时再强杀。"""
    _ensure_dir()
    pid = running_pid()
    if not pid:
        try:
            PID_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        return {**status(), "message": "静默进程本来就没在跑"}
    try:
        STOP_FILE.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass
    deadline = time.time() + max(0.0, wait_seconds)
    while time.time() < deadline:
        if not pid_alive(pid):
            break
        time.sleep(0.25)
    if pid_alive(pid):
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
        time.sleep(0.3)
    try:
        PID_FILE.unlink(missing_ok=True)
        STOP_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    return {**status(), "message": "已停止"}


def set_enabled(enabled: bool) -> dict:
    """界面上的一个开关：开 = 写自启 + 立刻起进程；关 = 停进程 + 删自启。"""
    ok = autostart_set(bool(enabled))
    if enabled:
        result = start()
    else:
        result = stop()
    result["autostart_ok"] = ok
    return result


# ── 静默进程本体 ─────────────────────────────────────────────────────────

def _json_write(path: Path, data: dict) -> None:
    try:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def run_headless() -> int:
    """静默进程入口：起本地循环 + 计划线程，等 stop 标记或 Ctrl+Break。"""
    _ensure_dir()
    handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)
    log = logging.getLogger("silent")

    try:
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except OSError as exc:
        log.error("写 pid 失败：%s", exc)
    _json_write(STATE_FILE, {"pid": os.getpid(), "started_at": time.strftime("%Y-%m-%d %H:%M:%S")})
    log.info("静默进程启动 pid=%s", os.getpid())

    try:
        import bridge            # 导入即启动本地事件循环 + 计划线程
    except Exception:            # noqa: BLE001
        log.exception("静默进程初始化失败")
        try:
            PID_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        return 1

    bridge = sys.modules["bridge"]
    planner = bridge.planner
    try:
        st = planner.status() if hasattr(planner, "status") else {}
        if isinstance(st, dict) and not st.get("has_session", bool((st.get("session") or {}).get("token"))):
            log.warning("计划里还没有登录态（token）：静默进程会每 5 分钟提示一次，"
                        "请先在主程序登录并保存计划")
    except Exception:            # noqa: BLE001 - 状态查询失败不影响运行
        log.debug("查询计划状态失败", exc_info=True)

    exit_code = 0
    try:
        while True:
            if STOP_FILE.exists():
                log.info("收到停止标记，静默进程退出")
                break
            _json_write(STATE_FILE, {"pid": os.getpid(),
                                     "heartbeat": time.strftime("%Y-%m-%d %H:%M:%S")})
            time.sleep(2.0)
    except KeyboardInterrupt:
        log.info("收到中断信号，静默进程退出")
    except Exception:            # noqa: BLE001
        log.exception("静默进程异常退出")
        exit_code = 1
    finally:
        try:
            planner.stop()
        except Exception:        # noqa: BLE001
            pass
        for path in (PID_FILE, STOP_FILE):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        log.info("静默进程结束")
    return exit_code
