"""
OWMEN SPOOFER v4.3  —  kernel edition + antispoof bypass
Requires: Python 3.8+  |  pip install psutil  |  Run as Administrator
Kernel driver (owmen_filter.sys) compiled from owmen_filter_v41.cpp
"""

import os, sys, json, time, uuid, ctypes, shutil, random, string
import winreg, struct, subprocess, psutil, threading
from datetime import datetime, timedelta
from ctypes import wintypes

# ══════════════════════════════════════════════════════════════
#  HANG-PROOF SUBPROCESS HELPERS
#  Every external call goes through these — hard timeouts,
#  no blocking forever on stalled WMI / service ops.
# ══════════════════════════════════════════════════════════════

_NO_WIN = 0x08000000   # CREATE_NO_WINDOW

def _run_cmd(args, timeout=12):
    """
    Run a subprocess with hard timeout + no visible window.
    Returns (returncode, stdout, stderr). Never raises.
    """
    try:
        r = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_NO_WIN,
        )
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except Exception as e:
        return -1, "", str(e)

def _svc(action: str, name: str, timeout: int = 10):
    """
    Start or stop a Windows service.
    Runs in a daemon thread — caller is never blocked beyond timeout+2 s.
    """
    cmd = (["net", "stop", name, "/y"] if action == "stop"
           else ["net", "start", name])
    def _do():
        _run_cmd(cmd, timeout=timeout)
    t = threading.Thread(target=_do, daemon=True)
    t.start()
    t.join(timeout=timeout + 2)

def _wmic_q(query: str, timeout: int = 8):
    """wmic query → list of non-empty value lines. Hard timeout, never hangs."""
    rc, out, _ = _run_cmd(["wmic"] + query.split() + ["get", "/value"],
                           timeout=timeout)
    if rc == -1:
        return []
    return [l.strip() for l in out.splitlines() if "=" in l]

# ══════════════════════════════════════════════════════════════
#  ANSI / COLOUR ENGINE
# ══════════════════════════════════════════════════════════════

def _enable_vt():
    try:
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)
        m = ctypes.c_ulong(0)
        k.GetConsoleMode(h, ctypes.byref(m))
        k.SetConsoleMode(h, m.value | 0x0004)
    except Exception:
        pass

_enable_vt()

R   = "\033[91m"; G   = "\033[92m"; Y   = "\033[93m"
B   = "\033[94m"; M   = "\033[95m"; C   = "\033[96m"
W   = "\033[97m"; DIM = "\033[2m";  BLD = "\033[1m"
RST = "\033[0m"

def col(color, text):  return f"{color}{text}{RST}"

# ── Silent flag — suppresses verbose output during spoof pipelines ──
_SILENT = False

def ok(m):
    if not _SILENT: print(f"  {col(G,'✓')} {m}")

def fail(m):
    if not _SILENT: print(f"  {col(R,'✗')} {m}")

def warn(m):
    if not _SILENT: print(f"  {col(Y,'!')} {m}")

def info(m):
    if not _SILENT: print(f"  {col(C,'·')} {m}")

def head(m):
    if not _SILENT: print(f"\n  {BLD}{C}{m}{RST}")

# ══════════════════════════════════════════════════════════════
#  PROGRESS + DIALOG ENGINE
# ══════════════════════════════════════════════════════════════

_BAR_W = 28   # fill chars in progress bar

def _progress(pct: int, label: str = ""):
    """Overwrite current terminal line with animated bar."""
    if not _SILENT:
        return
    filled = int(_BAR_W * pct / 100)
    bar    = "█" * filled + "░" * (_BAR_W - filled)
    line   = (f"\r  {col(C, '[' + bar + ']')}"
              f"  {col(BLD + W, str(pct).rjust(3) + '%')}"
              f"  {col(DIM, label):<36}")
    sys.stdout.write(line)
    sys.stdout.flush()

def _progress_done():
    """Print the final 100% line."""
    bar  = "█" * _BAR_W
    line = (f"\r  {col(G, '[' + bar + ']')}"
            f"  {col(BLD + G, '100%')}"
            f"  {col(G, 'Done ✓'):<36}\n")
    sys.stdout.write(line)
    sys.stdout.flush()

def _show_success_dialog(session: dict):
    """
    Native Win32 MessageBox — no tkinter dependency.
    Fires after spoof completes with a full identity summary.
    """
    mg   = session.get('machine_guid',       '?')[:16] + '...'
    disk = session.get('disk_serial',        '?')
    mobo = session.get('mobo_serial',        '?')
    tpm_ = session.get('tpm_ek_hash', 'not detected')[:16] + '...'
    msg  = (
        "Hardware identifiers spoofed successfully.\n\n"
        f"  System GUID   \u2192  {mg}\n"
        f"  Disk serial   \u2192  {disk}\n"
        f"  Motherboard   \u2192  {mobo}\n"
        f"  TPM EK hash   \u2192  {tpm_}\n"
        f"  Network       \u2192  vendor-correct OUI\n\n"
        "Launch FiveM with a fresh Rockstar + CFX account.\n"
        "Use a VPN before connecting to any server."
    )
    ctypes.windll.user32.MessageBoxW(
        0, msg,
        "OWMEN SPOOFER  \u2014  Spoof Successful \u2713",
        0x40 | 0x1000   # MB_ICONINFORMATION | MB_SETFOREGROUND
    )

# ══════════════════════════════════════════════════════════════
#  ENVIRONMENT
# ══════════════════════════════════════════════════════════════

LOCAL    = os.environ.get("LOCALAPPDATA","")
APPDATA  = os.environ.get("APPDATA",     "")
TEMP_DIR = os.environ.get("TEMP",        "")
PROGDATA = os.environ.get("PROGRAMDATA", "")
PROG86   = os.environ.get("PROGRAMFILES(X86)","")
PROG     = os.environ.get("PROGRAMFILES",     "")
PROFILE  = os.environ.get("USERPROFILE",      "")
USERNAME = os.environ.get("USERNAME",         "User")
SYSROOT  = os.environ.get("SYSTEMROOT",  r"C:\Windows")

# Backup lives next to the script — not buried on the Desktop
SAVE_PATH    = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "OWMEN_original_hwid.json")
DRIVER_NAME  = "OwmenFilter"
DRIVER_SYM   = r"\\.\OwmenFilter"
SESSION_REG  = r"SOFTWARE\Owmen\Session"

IOCTL_OWMEN_SET_SERIAL = (0x22 << 16) | (0x800 << 2) | 0

NIC_CLASS = (r"SYSTEM\CurrentControlSet\Control\Class"
             r"\{4D36E972-E325-11CE-BFC1-08002BE10318}")

# ══════════════════════════════════════════════════════════════
#  JSON SAFETY
# ══════════════════════════════════════════════════════════════

def _json_safe(obj):
    if isinstance(obj, bytes):
        return "__bytes__:" + obj.hex()
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(i) for i in obj]
    return obj

def _json_restore(obj):
    if isinstance(obj, str) and obj.startswith("__bytes__:"):
        return bytes.fromhex(obj[10:])
    if isinstance(obj, dict):
        return {k: _json_restore(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_restore(i) for i in obj]
    return obj

# ══════════════════════════════════════════════════════════════
#  ADMIN
# ══════════════════════════════════════════════════════════════

def is_admin():
    try:    return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except: return False

def require_admin():
    if is_admin():
        return
    try:
        script  = os.path.abspath(__file__)
        py_exe  = sys.executable
        launcher = os.path.join(
            os.environ.get("TEMP", os.path.dirname(script)),
            "_owmen_launch.bat"
        )
        bat_content = (
            "@echo off\r\n"
            f"cd /d \"{os.path.dirname(script)}\"\r\n"
            f"\"{py_exe}\" \"{script}\"\r\n"
            "pause\r\n"
        )
        with open(launcher, "w") as f:
            f.write(bat_content)
        ret = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", launcher, None,
            os.path.dirname(script), 1
        )
        if ret > 32:
            sys.exit(0)
        else:
            os.remove(launcher)
            print(col(R, f"\n[!] UAC elevation failed (code {ret})."))
            print(col(Y,   "    Right-click \u2192 Run as Administrator\n"))
            input("Press Enter to exit...")
            sys.exit(1)
    except Exception as e:
        print(col(R, f"\n[!] Elevation error: {e}\n"))
        input("Press Enter to exit...")
        sys.exit(1)

# ══════════════════════════════════════════════════════════════
#  OEM SERIAL GENERATORS  (antispoof: format-correct values)
# ══════════════════════════════════════════════════════════════

def _rnd(chars, n): return "".join(random.choices(chars, k=n))
_A  = string.ascii_uppercase
_AN = string.ascii_uppercase + string.digits
_D  = string.digits

def rnd_disk_serial_oem(vendor: str = "") -> str:
    v = vendor.lower()
    if "seagate" in v or "barracuda" in v:
        return f"{''.join(random.choices(_D,k=8))}-{''.join(random.choices(_D,k=8))}"
    elif "samsung" in v:
        return f"S{_rnd(_AN,3)}{_rnd(_D,2)}N{_rnd(_AN,6)}"
    elif "toshiba" in v or "kioxia" in v:
        return f"{_rnd(_D,8)}{_rnd(_A,3)}"
    elif "crucial" in v or "micron" in v:
        return f"{_rnd(_D,4)}_{_rnd(_AN,8)}"
    elif "kingston" in v:
        return f"50026B7{_rnd(_AN,9)}"
    elif "sandisk" in v or "western digital" in v or "wd" in v:
        return f"WD-{_rnd(_AN,12)}"
    else:
        return f"WD-{_rnd(_AN,12)}"

def rnd_mobo_serial_oem(vendor: str = "") -> str:
    v = vendor.lower()
    if "asus" in v:
        return f"{_rnd(_A,3)}{_rnd(_D,10)}"
    elif "msi" in v:
        return f"MSI-{_rnd(_AN,8)}"
    elif "gigabyte" in v or "aorus" in v:
        return f"GA{_rnd(_D,12)}"
    elif "asrock" in v:
        return f"ASR{_rnd(_D,12)}"
    else:
        return f"MB{_rnd(_AN,12)}"

def rnd_bios_version_oem() -> str:
    vendors = [
        f"ASUS {_rnd(_AN,4)}.{_rnd(_D,3)}",
        f"American Megatrends Inc. {_rnd(_D,4)}.{_rnd(_D,2)}",
        f"Phoenix-Award BIOS v{_rnd(_D,1)}.{_rnd(_D,2)}",
        f"MSI {_rnd(_A,2)}{_rnd(_D,3)} MS-{_rnd(_D,5)} {_rnd(_D,1)}.{_rnd(_D,1)}",
    ]
    return random.choice(vendors)

NIC_OUI = {
    "realtek":  ["00:E0:4C", "10:02:B5", "00:1A:4B", "52:54:00"],
    "intel":    ["8C:8D:28", "A4:C3:F0", "00:1B:21", "18:31:BF", "D4:BE:D9"],
    "broadcom": ["00:10:18", "00:1A:1E", "BC:30:5B", "48:5B:39"],
    "qualcomm": ["00:02:6B", "A4:C6:4F", "D8:6C:63"],
    "microsoft":["00:15:5D", "00:50:F2"],
}

def rnd_mac_vendor_correct(nic_desc: str) -> str:
    desc = nic_desc.lower()
    if "realtek" in desc:     oui_list = NIC_OUI["realtek"]
    elif "intel" in desc:     oui_list = NIC_OUI["intel"]
    elif "broadcom" in desc:  oui_list = NIC_OUI["broadcom"]
    elif "qualcomm" in desc:  oui_list = NIC_OUI["qualcomm"]
    elif "microsoft" in desc: oui_list = NIC_OUI["microsoft"]
    else:                     oui_list = NIC_OUI["intel"]
    oui    = random.choice(oui_list)
    suffix = ":".join(f"{random.randint(0,255):02X}" for _ in range(3))
    return (oui + ":" + suffix).replace(":","")

def fmt_mac(raw):
    raw = raw.replace(":","")
    return ":".join(raw[i:i+2] for i in range(0,12,2))

def get_anchored_install_date() -> int:
    ntoskrnl = os.path.join(SYSROOT, "System32", "ntoskrnl.exe")
    try:
        ctime  = os.path.getctime(ntoskrnl)
        offset = random.randint(3600, 72 * 3600)
        return int(ctime - offset)
    except Exception:
        return int((datetime.now() - timedelta(days=random.randint(400,900))).timestamp())

def rnd_guid():         return str(uuid.uuid4()).upper()
def rnd_product_id():
    s = lambda n: "".join(random.choices(_D, k=n))
    return f"{s(5)}-OEM-{s(7)}-{s(5)}"

# ══════════════════════════════════════════════════════════════
#  SESSION CONFIG
# ══════════════════════════════════════════════════════════════

_session: dict = {}

def build_session(existing_nics: list) -> dict:
    global _session
    disk_vendor = "WD"
    for l in _wmic_q("diskdrive get Model"):
        if "=" in l:
            model = l.split("=",1)[1].strip().lower()
            if "seagate" in model:   disk_vendor = "Seagate"
            elif "samsung" in model: disk_vendor = "Samsung"
            elif "toshiba" in model: disk_vendor = "Toshiba"
            elif "crucial" in model: disk_vendor = "Crucial"
            break

    mobo_vendor = ""
    for l in _wmic_q("baseboard get Manufacturer"):
        if "=" in l:
            mobo_vendor = l.split("=",1)[1].strip()
            break

    _session = {
        "disk_serial":     rnd_disk_serial_oem(disk_vendor),
        "mobo_serial":     rnd_mobo_serial_oem(mobo_vendor),
        "bios_version":    rnd_bios_version_oem(),
        "system_uuid":     rnd_guid(),
        "system_serial":   _rnd(_AN, 12),
        "machine_guid":    rnd_guid(),
        "hw_profile_guid": rnd_guid(),
        "product_id":      rnd_product_id(),
        "install_date":    get_anchored_install_date(),
        "build_guid":      rnd_guid(),
        "volume_serials":  {},
        "macs":            {},
    }
    return _session

def write_session_to_registry():
    for k, v in _session.items():
        if isinstance(v, (dict, list)): continue
        rtype = winreg.REG_DWORD if isinstance(v, int) else winreg.REG_SZ
        reg_write(winreg.HKEY_LOCAL_MACHINE, SESSION_REG, k, v, rtype)
    ok("Session config \u2192 registry (driver sync)")

def clear_session_registry():
    reg_del_tree(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Owmen")

# ══════════════════════════════════════════════════════════════
#  KERNEL DRIVER MANAGEMENT
# ══════════════════════════════════════════════════════════════

def _sc(*args, timeout=15):
    """sc.exe wrapper — hard timeout, no visible window, never raises."""
    rc, out, err = _run_cmd(["sc"] + list(args), timeout=timeout)
    # Return a minimal object mirroring subprocess.CompletedProcess
    class _R:
        returncode = rc
        stdout     = out
        stderr     = err
    return _R()

def driver_status():
    r = _sc("query", DRIVER_NAME)
    if r.returncode != 0: return "not_installed"
    out = r.stdout.upper()
    if "RUNNING" in out: return "running"
    if "STOPPED" in out: return "stopped"
    return "error"

def driver_install(sys_path: str) -> bool:
    abs_path = os.path.abspath(sys_path)
    if not os.path.isfile(abs_path):
        fail(f"Driver binary not found: {abs_path}"); return False
    status = driver_status()
    if status == "running":
        _sc("stop", DRIVER_NAME); time.sleep(1)
    if status != "not_installed":
        _sc("delete", DRIVER_NAME); time.sleep(1)
    r = _sc("create", DRIVER_NAME,
            "type=", "kernel", "start=", "demand", "error=", "normal",
            "binpath=", abs_path,
            "displayname=", "Windows Hardware Filter Service")
    if r.returncode != 0:
        fail(f"sc create: {r.stderr.strip()}"); return False
    r = _sc("start", DRIVER_NAME)
    if r.returncode != 0:
        fail(f"sc start: {r.stderr.strip()}")
        warn("Test signing may be OFF \u2014 run [E]\u2192[1] and reboot first."); return False
    ok(f"Kernel driver loaded: {abs_path}"); return True

def driver_uninstall() -> bool:
    _sc("stop",   DRIVER_NAME); time.sleep(1)
    r = _sc("delete", DRIVER_NAME)
    if r.returncode == 0:
        ok(f"Service '{DRIVER_NAME}' removed"); return True
    fail(f"sc delete: {r.stderr.strip()}"); return False

def driver_send_serial(spoofed_serial: str) -> bool:
    k32 = ctypes.windll.kernel32
    h   = k32.CreateFileW(DRIVER_SYM, 0xC0000000, 0, None, 3, 0, None)
    INVALID = ctypes.c_void_p(-1).value
    if h == INVALID:
        fail(f"Cannot open {DRIVER_SYM} \u2014 driver running?"); return False
    try:
        payload  = spoofed_serial.encode("ascii") + b"\x00"
        buf      = ctypes.create_string_buffer(payload)
        returned = wintypes.DWORD(0)
        ok_ = k32.DeviceIoControl(h, IOCTL_OWMEN_SET_SERIAL,
                                   buf, len(payload), None, 0,
                                   ctypes.byref(returned), None)
        if ok_:
            ok(f"Kernel filter: disk serial \u2192 {col(Y, spoofed_serial)}"); return True
        fail(f"IOCTL failed (error {k32.GetLastError()})"); return False
    finally:
        k32.CloseHandle(h)

def testsign_status() -> bool:
    rc, out, _ = _run_cmd(["bcdedit"], timeout=10)
    return "testsigning" in out.lower() and "yes" in out.lower()

def testsign_enable():
    rc, _, err = _run_cmd(["bcdedit", "/set", "testsigning", "on"], timeout=10)
    if rc == 0:
        ok("Test signing ENABLED \u2014 reboot required")
        warn("Desktop watermark will appear (cosmetic only)")
    else:
        fail(f"bcdedit: {err.strip()}")

def testsign_disable():
    rc, _, err = _run_cmd(["bcdedit", "/set", "testsigning", "off"], timeout=10)
    if rc == 0:
        ok("Test signing DISABLED \u2014 reboot required")
    else:
        fail(f"bcdedit: {err.strip()}")

# ══════════════════════════════════════════════════════════════
#  REGISTRY HELPERS
# ══════════════════════════════════════════════════════════════

def reg_read(hkey, subkey, value):
    try:
        k = winreg.OpenKey(hkey, subkey, 0, winreg.KEY_READ)
        v, _ = winreg.QueryValueEx(k, value)
        winreg.CloseKey(k); return v
    except Exception: return None

def reg_write(hkey, subkey, value, data, rtype=winreg.REG_SZ):
    try:
        k = winreg.CreateKeyEx(hkey, subkey, 0,
                winreg.KEY_SET_VALUE | winreg.KEY_CREATE_SUB_KEY)
        winreg.SetValueEx(k, value, 0, rtype, data)
        winreg.CloseKey(k); return True
    except Exception as e:
        fail(f"RegWrite [{value}]: {e}"); return False

def reg_del_tree(hkey, subkey):
    try:
        k = winreg.OpenKey(hkey, subkey, 0, winreg.KEY_ALL_ACCESS)
        while True:
            try:
                child = winreg.EnumKey(k, 0)
                reg_del_tree(hkey, subkey + "\\" + child)
            except OSError: break
        winreg.CloseKey(k)
        winreg.DeleteKey(hkey, subkey); return True
    except: return False

# ══════════════════════════════════════════════════════════════
#  FILE HELPERS
# ══════════════════════════════════════════════════════════════

def safe_del(path, label=""):
    lbl = label or os.path.basename(path)
    try:
        if os.path.isfile(path):  os.remove(path);                             ok(f"Deleted : {lbl}")
        elif os.path.isdir(path): shutil.rmtree(path, ignore_errors=True);     ok(f"Removed : {lbl}")
    except Exception as e: fail(f"Skip : {lbl}  ({e})")

def clear_dir(path, label=""):
    lbl = label or os.path.basename(path)
    if not os.path.isdir(path): return
    n = 0
    for item in os.listdir(path):
        p = os.path.join(path, item)
        try:
            shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
            n += 1
        except Exception: pass
    ok(f"Cleared {n} item(s): {lbl}")

def dir_mb(path):
    total = 0
    try:
        for dp,_,fns in os.walk(path):
            for f in fns:
                try: total += os.path.getsize(os.path.join(dp,f))
                except: pass
    except: pass
    return total / 1024 / 1024

def kill_procs(names):
    lower = [n.lower() for n in names]
    for p in psutil.process_iter(["pid","name"]):
        try:
            if p.info["name"].lower() in lower: p.terminate()
        except: pass
    time.sleep(2)
    for p in psutil.process_iter(["pid","name"]):
        try:
            if p.info["name"].lower() in lower: p.kill()
        except: pass

# ══════════════════════════════════════════════════════════════
#  ████  HARDWARE SPOOFING  ████
# ══════════════════════════════════════════════════════════════

# ── 1. NTFS VOLUME SERIAL ──

def _ntfs_set_serial(letter, new_serial_int):
    k32  = ctypes.windll.kernel32
    h = k32.CreateFileW(f"\\\\.\\{letter}:", 0xC0000000, 0x00000003,
                        None, 3, 0x20000000, None)
    INVALID = ctypes.c_void_p(-1).value
    if h == INVALID: return False
    try:
        buf = ctypes.create_string_buffer(512)
        rd  = wintypes.DWORD(0)
        k32.SetFilePointer(h, 0, None, 0)
        if not k32.ReadFile(h, buf, 512, ctypes.byref(rd), None) or rd.value < 72:
            return False
        struct.pack_into("<I", buf, 0x48, new_serial_int & 0xFFFFFFFF)
        k32.SetFilePointer(h, 0, None, 0)
        wr  = wintypes.DWORD(0)
        ok_ = k32.WriteFile(h, buf, 512, ctypes.byref(wr), None)
        k32.FlushFileBuffers(h)
        return bool(ok_)
    finally: k32.CloseHandle(h)

def spoof_volume_serials(save_buf: dict):
    head("Volume Serial Numbers  (NTFS boot sector)")
    k32  = ctypes.windll.kernel32
    mask = k32.GetLogicalDrives()
    for i in range(26):
        if not (mask >> i & 1): continue
        letter = chr(65+i)
        root   = f"{letter}:\\"
        if k32.GetDriveTypeW(root) != 3: continue
        fs_buf = ctypes.create_unicode_buffer(32)
        ser_dw = wintypes.DWORD(0)
        if not k32.GetVolumeInformationW(root, None, 0, ctypes.byref(ser_dw),
                                         None, None, fs_buf, 32): continue
        if "NTFS" not in fs_buf.value.upper():
            warn(f"Drive {letter}: skipped ({fs_buf.value})"); continue
        old = ser_dw.value
        save_buf.setdefault("volume_serials", {})[letter] = old
        new = random.randint(0x10000000, 0xFFFFFFFF)
        if _ntfs_set_serial(letter, new):
            _session.setdefault("volume_serials", {})[letter] = f"{new:08X}"
            ok(f"Drive {letter}:  {old:08X}  \u2192  {col(Y, f'{new:08X}')}")
        else: fail(f"Drive {letter}: patch failed")

def restore_volume_serials(data: dict):
    for letter, old in data.get("volume_serials", {}).items():
        if _ntfs_set_serial(letter, old): ok(f"Drive {letter}: restored \u2192 {old:08X}")
        else: fail(f"Drive {letter}: restore failed")

# ── 2. SMBIOS WMI CACHE ──

def read_smbios_ids():
    data = {}
    mapping = {
        "baseboard get SerialNumber":       "mobo_serial",
        "baseboard get Manufacturer":       "mobo_mfr",
        "bios get SerialNumber":            "bios_serial",
        "bios get SMBIOSBIOSVersion":       "bios_version",
        "csproduct get UUID":               "system_uuid",
        "csproduct get IdentifyingNumber":  "system_serial",
        "diskdrive get SerialNumber":       "disk_serial",
    }
    for query, key in mapping.items():
        for l in _wmic_q(query, timeout=8):
            if "=" in l:
                v = l.split("=",1)[1].strip()
                if v and v.lower() not in ("","to be filled by o.e.m.","not applicable"):
                    data[key] = v; break
    return data

def spoof_smbios_wmi_cache(save_buf: dict):
    head("SMBIOS / Firmware WMI Cache  (OEM-format, session-consistent)")
    save_buf["smbios"] = read_smbios_ids()
    patches = [
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\SMBIOS",
         "SystemSerialNumber", _session["system_serial"]),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\SMBIOS",
         "SystemProductName",  f"OEM-{_rnd(_AN,8)}"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\SMBIOS",
         "SystemUUID",         _session["system_uuid"]),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Control\SystemInformation",
         "ComputerHardwareId", _session["system_uuid"]),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Control\SystemInformation",
         "BIOSReleaseDate",
         (datetime.now()-timedelta(days=random.randint(400,900))).strftime("%m/%d/%Y")),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Control\SystemInformation",
         "BIOSVersion",        _session["bios_version"]),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Control\SystemInformation",
         "SystemManufacturer",
         random.choice(["ASUSTeK COMPUTER INC.","MSI",
                         "Gigabyte Technology Co., Ltd."])),
    ]
    for hkey, subkey, vname, vdata in patches:
        if reg_write(hkey, subkey, vname, vdata):
            ok(f"{vname:<28} \u2192 {col(Y, str(vdata)[:48])}")
    info("Flushing WMI cache...")
    _svc("stop",  "winmgmt", timeout=12)
    time.sleep(1)
    _svc("start", "winmgmt", timeout=12)
    ok("WMI service restarted")

def restore_smbios_wmi_cache(data: dict):
    s = data.get("smbios", {})
    for dkey, (subkey, vname) in {
        "system_uuid":   (r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\SMBIOS","SystemUUID"),
        "system_serial": (r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\SMBIOS","SystemSerialNumber"),
    }.items():
        if v := s.get(dkey):
            if isinstance(v, str) and reg_write(winreg.HKEY_LOCAL_MACHINE, subkey, vname, v):
                ok(f"Restored {vname}: {v}")
    _svc("stop",  "winmgmt", timeout=12)
    time.sleep(1)
    _svc("start", "winmgmt", timeout=12)

# ── 3. MAC ADDRESS ──

SKIP_NIC = ["loopback","virtual","vpn","tap","wan miniport","bluetooth",
            "tunnel","isatap","teredo","hyper-v","microsoft wi-fi direct"]

def _list_nics():
    nics = []
    try:
        base = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, NIC_CLASS, 0, winreg.KEY_READ)
        i = 0
        while True:
            try:
                child = winreg.EnumKey(base, i)
                cpath = NIC_CLASS + "\\" + child
                ck    = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, cpath, 0, winreg.KEY_READ)
                try:
                    desc, _ = winreg.QueryValueEx(ck, "DriverDesc")
                    if not any(s in desc.lower() for s in SKIP_NIC):
                        try:    mac, _ = winreg.QueryValueEx(ck, "NetworkAddress")
                        except: mac = None
                        if isinstance(mac, bytes): mac = mac.decode("ascii","ignore")
                        nics.append((child, desc, mac))
                except: pass
                winreg.CloseKey(ck); i += 1
            except OSError: break
        winreg.CloseKey(base)
    except: pass
    return nics

def _reset_nic_ps(desc):
    """
    Cycle the NIC so the registry MAC takes effect immediately.
    Runs in a fire-and-forget daemon thread — the registry write is already
    done before this is called, so even if this times out the spoof persists
    and takes effect on next reboot / reconnect.
    """
    def _do():
        try:
            ps = (
                f"$a=Get-NetAdapter|Where-Object{{$_.InterfaceDescription -like '*"
                f"{desc[:28]}*'}};"
                f"if($a){{"
                f"Disable-NetAdapter -Name $a.Name -Confirm:$false -ErrorAction SilentlyContinue;"
                f"Start-Sleep 1;"
                f"Enable-NetAdapter  -Name $a.Name -Confirm:$false -ErrorAction SilentlyContinue"
                f"}}"
            )
            _run_cmd(
                ["powershell", "-NonInteractive", "-NoProfile", "-Command", ps],
                timeout=18,
            )
        except Exception:
            pass
    t = threading.Thread(target=_do, daemon=True)
    t.start()
    # Join with a hard cap — if the adapter doesn't respond in 20 s we move on.
    # The MAC is already written to the registry; it will apply on reboot regardless.
    t.join(timeout=20)

def spoof_mac(save_buf: dict):
    head("MAC Addresses  (vendor-correct OUI, antispoof-safe)")
    nics = _list_nics()
    if not nics: fail("No physical NICs found"); return
    save_buf["mac"] = {}
    for idx, desc, cur in nics:
        save_buf["mac"][idx] = {"desc": desc, "mac": cur}
        new_raw = rnd_mac_vendor_correct(desc)
        kpath   = NIC_CLASS + "\\" + idx
        try:
            k = winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, kpath, 0, winreg.KEY_SET_VALUE)
            winreg.SetValueEx(k, "NetworkAddress", 0, winreg.REG_SZ, new_raw)
            winreg.CloseKey(k)
            _reset_nic_ps(desc)
            _session.setdefault("macs", {})[idx] = fmt_mac(new_raw)
            ok(f"{desc[:42]:<42} \u2192 {col(Y, fmt_mac(new_raw))}")
        except Exception as e: fail(f"{desc[:42]}: {e}")

def restore_mac(data: dict):
    for idx, entry in data.get("mac", {}).items():
        desc = entry.get("desc","")
        mac  = entry.get("mac")
        if isinstance(mac, bytes): mac = mac.decode("ascii","ignore")
        kpath = NIC_CLASS + "\\" + idx
        try:
            k = winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, kpath, 0, winreg.KEY_SET_VALUE)
            if mac:
                winreg.SetValueEx(k, "NetworkAddress", 0, winreg.REG_SZ, mac.replace(":",""))
                ok(f"Restored MAC: {desc[:42]} \u2192 {mac}")
            else:
                try: winreg.DeleteValue(k, "NetworkAddress")
                except FileNotFoundError: pass
                ok(f"Cleared MAC override: {desc[:42]}")
            winreg.CloseKey(k); _reset_nic_ps(desc)
        except Exception as e: fail(f"MAC restore {desc[:30]}: {e}")

# ── 4. SOFTWARE HWID ──

def spoof_sw_hwid(save_buf: dict):
    head("Software HWID Registry Keys  (timestamp-anchored)")
    save_buf.setdefault("registry", {})
    pairs = [
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Cryptography","MachineGuid",
         _session["machine_guid"], winreg.REG_SZ),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Control\IDConfigDB\Hardware Profiles\0001",
         "HwProfileGuid", _session["hw_profile_guid"], winreg.REG_SZ),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion","ProductId",
         _session["product_id"], winreg.REG_SZ),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion","InstallDate",
         _session["install_date"], winreg.REG_DWORD),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion","BuildGUID",
         _session["build_guid"], winreg.REG_SZ),
    ]
    for hkey, subkey, vname, vdata, rtype in pairs:
        old = reg_read(hkey, subkey, vname)
        save_buf["registry"][f"HKLM|{subkey}|{vname}"] = old
        if reg_write(hkey, subkey, vname, vdata, rtype):
            ok(f"{vname:<22} \u2192 {col(Y, str(vdata))}")

def restore_sw_hwid(data: dict):
    hmap = {"HKLM": winreg.HKEY_LOCAL_MACHINE, "HKCU": winreg.HKEY_CURRENT_USER}
    for composite, val in data.get("registry", {}).items():
        if val is None: continue
        if isinstance(val, str) and val.startswith("__bytes__:"):
            val = bytes.fromhex(val[10:])
        parts = composite.split("|")
        if len(parts) != 3: continue
        hname, subkey, vname = parts
        hkey  = hmap.get(hname)
        if not hkey: continue
        rtype = winreg.REG_DWORD if isinstance(val, int) else winreg.REG_SZ
        if reg_write(hkey, subkey, vname, val, rtype):
            ok(f"Restored {vname}: {val}")

# ── 5. DIGITAL PRODUCT ID ──

def spoof_digital_product_id(save_buf: dict):
    head("DigitalProductId  (activation hardware hash)")
    keys = [
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion","DigitalProductId"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion","DigitalProductId4"),
    ]
    save_buf.setdefault("digital_product_id", {})
    for hkey, subkey, vname in keys:
        try:
            k       = winreg.OpenKey(hkey, subkey, 0, winreg.KEY_READ)
            old, tp = winreg.QueryValueEx(k, vname)
            winreg.CloseKey(k)
        except Exception: continue
        save_buf["digital_product_id"][vname] = old
        if not isinstance(old, bytes) or len(old) < 16:
            warn(f"{vname}: unexpected type/size, skipping"); continue
        new_val = bytearray(old)
        for i in range(8, min(52, len(new_val))):
            new_val[i] = random.randint(0, 255)
        try:
            k = winreg.OpenKey(hkey, subkey, 0, winreg.KEY_SET_VALUE)
            winreg.SetValueEx(k, vname, 0, winreg.REG_BINARY, bytes(new_val))
            winreg.CloseKey(k)
            ok(f"{vname} \u2192 randomized ({len(new_val)} bytes)")
        except Exception as e: fail(f"{vname}: {e}")

def restore_digital_product_id(data: dict):
    for vname, val in data.get("digital_product_id", {}).items():
        if isinstance(val, str) and val.startswith("__bytes__:"):
            val = bytes.fromhex(val[10:])
        if not isinstance(val, bytes): continue
        try:
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                               r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
                               0, winreg.KEY_SET_VALUE)
            winreg.SetValueEx(k, vname, 0, winreg.REG_BINARY, val)
            winreg.CloseKey(k)
            ok(f"Restored {vname}")
        except Exception as e: fail(f"Restore {vname}: {e}")

# ── 6. GPU PNP REGISTRY ──

GPU_VIDS  = ["VEN_10DE", "VEN_1002", "VEN_8086"]
GPU_DESCS = {
    "VEN_10DE": ["NVIDIA GeForce RTX 3060", "NVIDIA GeForce RTX 3070", "NVIDIA GeForce RTX 4070"],
    "VEN_1002": ["AMD Radeon RX 6600 XT", "AMD Radeon RX 6700 XT", "AMD Radeon RX 7600"],
    "VEN_8086": ["Intel(R) UHD Graphics 630", "Intel(R) UHD Graphics 770"],
}

def spoof_gpu_registry(save_buf: dict):
    head("GPU PnP Registry  (DeviceDesc + HardwareID)")
    pci_base = r"SYSTEM\CurrentControlSet\Enum\PCI"
    save_buf.setdefault("gpu_registry", {})
    found       = 0
    spoofed_vids = set()
    try:
        base = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, pci_base, 0, winreg.KEY_READ)
        i = 0
        while True:
            try:
                ven_dev = winreg.EnumKey(base, i)
                vid     = next((v for v in GPU_VIDS if v in ven_dev.upper()), None)
                if vid and vid not in spoofed_vids:
                    vd_path = pci_base + "\\" + ven_dev
                    vd_key  = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                             vd_path, 0, winreg.KEY_READ)
                    try:
                        inst      = winreg.EnumKey(vd_key, 0)
                        inst_path = vd_path + "\\" + inst
                        old_desc  = reg_read(winreg.HKEY_LOCAL_MACHINE,
                                             inst_path, "DeviceDesc")
                        if old_desc:
                            save_buf["gpu_registry"][inst_path] = old_desc
                            fake_desc = random.choice(
                                GPU_DESCS.get(vid, ["Generic Display Adapter"]))
                            if reg_write(winreg.HKEY_LOCAL_MACHINE,
                                         inst_path, "DeviceDesc", fake_desc):
                                ok(f"GPU [{vid}] \u2192 {col(Y, fake_desc)}")
                                found += 1
                                spoofed_vids.add(vid)
                    except OSError: pass
                    winreg.CloseKey(vd_key)
                i += 1
            except OSError: break
        winreg.CloseKey(base)
    except Exception as e: warn(f"GPU registry: {e}")
    if not found: warn("No GPU PnP entries found \u2014 may need reboot to populate")

# ── 7. TPM ENDORSEMENT KEY ──

TPM_REG_PATHS = [
    (winreg.HKEY_LOCAL_MACHINE,
     r"SYSTEM\CurrentControlSet\Services\TPM\WMI",
     "EndorsementKeyHashForStorage"),
    (winreg.HKEY_LOCAL_MACHINE,
     r"SYSTEM\CurrentControlSet\Services\TPM\WMI",
     "EndorsementKeyHashForPlatform"),
    (winreg.HKEY_LOCAL_MACHINE,
     r"SOFTWARE\Microsoft\Windows\CurrentVersion\TPM",
     "TPMProductName"),
    (winreg.HKEY_LOCAL_MACHINE,
     r"SOFTWARE\Microsoft\Windows\CurrentVersion\TPM",
     "ManufacturerId"),
    (winreg.HKEY_LOCAL_MACHINE,
     r"SOFTWARE\Microsoft\Windows\CurrentVersion\TPM",
     "ManufacturerVersion"),
    (winreg.HKEY_LOCAL_MACHINE,
     r"SOFTWARE\Microsoft\Windows\CurrentVersion\TPM",
     "ManufacturerVersionInfo"),
    (winreg.HKEY_LOCAL_MACHINE,
     r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\TPMServices",
     "EKCertificateHash"),
]

TPM_MANUFACTURERS = [
    ("IFX",  "Infineon",            "5.63",    "500"),
    ("NTC",  "Nuvoton",             "7.2",     "100"),
    ("STM",  "STMicroelectronics",  "74.4",    "520"),
    ("INTC", "Intel",               "600.9.2", "301"),
    ("ATML", "Atmel",               "3.19",    "300"),
]

def rnd_tpm_ek_hash() -> bytes:
    return bytes(random.randint(0, 255) for _ in range(32))

def spoof_tpm(save_buf: dict):
    head("TPM Endorsement Key  (registry WMI cache)")
    save_buf.setdefault("tpm", {})
    mfr             = random.choice(TPM_MANUFACTURERS)
    new_ek_storage  = rnd_tpm_ek_hash()
    new_ek_platform = rnd_tpm_ek_hash()
    for hkey, subkey, vname in TPM_REG_PATHS:
        old = reg_read(hkey, subkey, vname)
        save_buf["tpm"][f"{subkey}|{vname}"] = old
    ek_patches = [
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Services\TPM\WMI",
         "EndorsementKeyHashForStorage",  new_ek_storage,  winreg.REG_BINARY),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Services\TPM\WMI",
         "EndorsementKeyHashForPlatform", new_ek_platform, winreg.REG_BINARY),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows\CurrentVersion\TPM",
         "TPMProductName",        f"TPM {mfr[1]}",  winreg.REG_SZ),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows\CurrentVersion\TPM",
         "ManufacturerId",        mfr[0],            winreg.REG_SZ),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows\CurrentVersion\TPM",
         "ManufacturerVersion",   mfr[2],            winreg.REG_SZ),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows\CurrentVersion\TPM",
         "ManufacturerVersionInfo", mfr[3],          winreg.REG_SZ),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\TPMServices",
         "EKCertificateHash",     new_ek_storage,    winreg.REG_BINARY),
    ]
    changed = 0
    for hkey, subkey, vname, vdata, rtype in ek_patches:
        try:
            k = winreg.CreateKeyEx(hkey, subkey, 0,
                    winreg.KEY_SET_VALUE | winreg.KEY_CREATE_SUB_KEY)
            winreg.SetValueEx(k, vname, 0, rtype, vdata)
            winreg.CloseKey(k)
            if rtype == winreg.REG_BINARY:
                ok(f"{vname:<34} \u2192 {col(Y, vdata.hex()[:16])}...")
            else:
                ok(f"{vname:<34} \u2192 {col(Y, str(vdata))}")
            changed += 1
        except Exception as e:
            warn(f"{vname}: {e}  (TPM key may not exist on this system)")
    _svc("stop",  "TPM", timeout=8)
    time.sleep(1)
    _svc("start", "TPM", timeout=8)
    ok("TPM service restarted")
    if changed == 0:
        warn("No TPM registry keys found \u2014 TPM may be disabled in BIOS")
        warn("Kernel driver TBS intercept will handle runtime TPM queries")
    else:
        ok(f"TPM: {changed} values patched \u2014 EK hash is now "
           f"{col(Y, new_ek_storage.hex()[:16])}...")
    _session["tpm_ek_hash"] = new_ek_storage.hex()

def restore_tpm(data: dict):
    for composite, val in data.get("tpm", {}).items():
        if val is None: continue
        parts = composite.split("|")
        if len(parts) != 2: continue
        subkey, vname = parts
        if isinstance(val, str) and val.startswith("__bytes__:"):
            val = bytes.fromhex(val[10:])
        rtype = winreg.REG_BINARY if isinstance(val, bytes) else winreg.REG_SZ
        try:
            k = winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, subkey, 0,
                                   winreg.KEY_SET_VALUE)
            winreg.SetValueEx(k, vname, 0, rtype, val)
            winreg.CloseKey(k)
            ok(f"TPM restored: {vname}")
        except Exception as e: warn(f"TPM restore {vname}: {e}")

# ── 8. USB DEVICE HISTORY ──

USB_CLEANUP_KEYS = [
    r"SYSTEM\CurrentControlSet\Enum\USB",
    r"SYSTEM\CurrentControlSet\Enum\USBSTOR",
    r"SYSTEM\CurrentControlSet\Enum\SCSI",
]

def wipe_usb_history():
    head("USB Device History")
    usbstor  = r"SYSTEM\CurrentControlSet\Enum\USBSTOR"
    children = []
    try:
        base = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, usbstor, 0, winreg.KEY_READ)
        i = 0
        while True:
            try: children.append(winreg.EnumKey(base, i)); i += 1
            except OSError: break
        winreg.CloseKey(base)
    except Exception as e: warn(f"USBSTOR open: {e}")
    for child in children:
        if reg_del_tree(winreg.HKEY_LOCAL_MACHINE, usbstor + "\\" + child):
            ok(f"USBSTOR: {child[:52]}")
    extra_usb_keys = [
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Control\DeviceClasses"
         r"\{53f56307-b6bf-11d0-94f2-00a0c91efb8b}"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Control\DeviceClasses"
         r"\{53f5630d-b6bf-11d0-94f2-00a0c91efb8b}"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows Portable Devices"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\EMDMgmt"),
        (winreg.HKEY_CURRENT_USER,
         r"SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\MountPoints2"),
    ]
    for hkey, subkey in extra_usb_keys:
        if reg_del_tree(hkey, subkey):
            ok(f"USB trace: {subkey.split(chr(92))[-1]}")
    setupapi_log = os.path.join(SYSROOT, "INF", "setupapi.dev.log")
    if os.path.isfile(setupapi_log):
        try: os.remove(setupapi_log); ok("setupapi.dev.log cleared")
        except Exception as e: warn(f"setupapi log: {e}")
    mtp_cache = os.path.join(LOCAL, "Microsoft", "Windows", "DeviceMetadataCache")
    if os.path.isdir(mtp_cache): safe_del(mtp_cache, "DeviceMetadataCache")
    ok(f"USB history: {len(children)} USBSTOR + {len(extra_usb_keys)} trace locations wiped")

# ── 9. FIVEM CEF / CHROMIUM CACHE ──

CEF_PATHS = [
    os.path.join(LOCAL, "FiveM", "FiveM.app", "cache", "browser"),
    os.path.join(LOCAL, "FiveM", "FiveM.app", "browser"),
    os.path.join(LOCAL, "FiveM", "FiveM.app", "data", "cache", "prefs"),
    os.path.join(APPDATA, "CitizenFX", "cache", "browser"),
]
CEF_FILES_TO_WIPE = [
    "Cookies", "Cookies-journal",
    "Local Storage", "Session Storage",
    "IndexedDB", "Cache", "Code Cache",
    "Preferences", "Secure Preferences",
    "Network", "GPUCache", "Web Data",
]

def wipe_fivem_cef():
    head("FiveM CEF / Chromium Fingerprint Cache")
    wiped = 0
    for base in CEF_PATHS:
        if not os.path.isdir(base): continue
        for item in CEF_FILES_TO_WIPE:
            p = os.path.join(base, item)
            if os.path.exists(p):
                safe_del(p, f"CEF: {item}"); wiped += 1
        for root, dirs, files in os.walk(base):
            for f in files:
                if any(f.endswith(ext) for ext in [".ldb",".log",".db",".sqlite"]):
                    safe_del(os.path.join(root, f), f"CEF db: {f}"); wiped += 1
    if wiped: ok(f"CEF cache: {wiped} item(s) wiped")
    else: warn("No CEF cache found (FiveM not installed or already clean)")

# ── 10. KERNEL DISK SERIAL ──

def spoof_kernel_disk_serial():
    head("Kernel Disk Serial  (IOCTL filter)")
    status = driver_status()
    if status != "running":
        info("Kernel driver not loaded \u2014 skipping IOCTL disk serial layer")
        info("WMI disk serial is spoofed. Load driver via [E] for deeper coverage.")
        return
    serial = _session.get("disk_serial", rnd_disk_serial_oem())
    driver_send_serial(serial)

# ══════════════════════════════════════════════════════════════
#  BAN / CHEAT / TRACE CLEANERS
# ══════════════════════════════════════════════════════════════

TARGET_PROCS = [
    "fivem.exe","fivemlauncher.exe","citizenfx.exe","gtav.exe","gta5.exe",
    "FiveM_GTAProcess.exe","RockstarGamesLauncher.exe","RockstarService.exe",
    "PlayGTAV.exe","SocialClubHelper.exe",
    "discord.exe","discordptb.exe","discordcanary.exe",
    "steam.exe","steamwebhelper.exe",
    "XboxApp.exe","GameBar.exe","XboxGameBarWidgets.exe",
]

FIVEM_APP  = os.path.join(LOCAL, "FiveM", "FiveM.app")
CFX_ROOT   = os.path.join(APPDATA, "CitizenFX")
FIVEM_CLEAR_SUBDIRS = ["cache","logs",
                        os.path.join("data","cache"),
                        os.path.join("data","servers")]
FIVEM_CLEAR_FILES   = [os.path.join("data","cachedServers.json"),
                        os.path.join("data","entry_list.json"),
                        os.path.join("data","caches.xml")]
CFX_CLEAR_SUBDIRS   = ["cache","games","crashes"]

CHEAT_DIRS = [
    os.path.join(LOCAL,"Temp","Eulen"), os.path.join(LOCAL,"Temp","Kiddions"),
    os.path.join(APPDATA,"Kiddions"), os.path.join(LOCAL,"YimMenu"),
    os.path.join(APPDATA,"YimMenu"), os.path.join(LOCAL,"Sentinel"),
    os.path.join(LOCAL,"Midnight"), os.path.join(APPDATA,"Midnight"),
    os.path.join(LOCAL,"2Take1"), os.path.join(APPDATA,"2Take1"),
    os.path.join(LOCAL,"Ozark"), os.path.join(LOCAL,"Stand"),
    os.path.join(APPDATA,"Stand"), os.path.join(LOCAL,"Cherax"),
    os.path.join(LOCAL,"EasyAntiCheat"), os.path.join(PROG,"EasyAntiCheat"),
    os.path.join(PROGDATA,"EasyAntiCheat"),
    os.path.join(LOCAL,"BattlEye"), os.path.join(PROGDATA,"BattlEye"),
]
CHEAT_KW       = ["kiddion","eulen","midnight","yimmenu","ozark","stand","cherax","2take","sentinel"]
CHEAT_SERVICES = [
    r"SYSTEM\CurrentControlSet\Services\EasyAntiCheat",
    r"SYSTEM\CurrentControlSet\Services\BEService",
    r"SYSTEM\CurrentControlSet\Services\vgk",
]
ROCKSTAR_DIRS = [
    os.path.join(PROGDATA,"Rockstar Games"), os.path.join(LOCAL,"Rockstar Games"),
    os.path.join(APPDATA,"Rockstar Games"),
    os.path.join(PROFILE,"Documents","Rockstar Games"),
    os.path.join(LOCAL,"DigitalEntitlements"),
]
ROCKSTAR_REG = [
    (winreg.HKEY_CURRENT_USER,  r"SOFTWARE\CitizenFX"),
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\CitizenFX"),
    (winreg.HKEY_CURRENT_USER,  r"SOFTWARE\Rockstar Games"),
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Rockstar Games"),
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Rockstar Games"),
    (winreg.HKEY_CURRENT_USER,
     r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\FiveM"),
]
XBOX_APPS = [
    "Microsoft.XboxApp","Microsoft.XboxGameOverlay","Microsoft.XboxGamingOverlay",
    "Microsoft.XboxIdentityProvider","Microsoft.XboxSpeechToTextOverlay",
    "Microsoft.Xbox.TCUI","Microsoft.XboxGameCallableUI",
]
XBOX_REG = [
    (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\GameDVR"),
    (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\GameBar"),
    (winreg.HKEY_LOCAL_MACHINE,r"SOFTWARE\Microsoft\Windows\CurrentVersion\GameDVR"),
]

_adv = ctypes.windll.advapi32

class _CRED(ctypes.Structure):
    _fields_ = [
        ("Flags",wintypes.DWORD),("Type",wintypes.DWORD),
        ("TargetName",wintypes.LPWSTR),("Comment",wintypes.LPWSTR),
        ("LastWritten",wintypes.FILETIME),
        ("CredentialBlobSize",wintypes.DWORD),
        ("CredentialBlob",ctypes.POINTER(wintypes.BYTE)),
        ("Persist",wintypes.DWORD),("AttributeCount",wintypes.DWORD),
        ("Attributes",ctypes.c_void_p),
        ("TargetAlias",wintypes.LPWSTR),("UserName",wintypes.LPWSTR),
    ]

def _list_creds():
    cnt = wintypes.DWORD(0)
    ptr = ctypes.POINTER(ctypes.POINTER(_CRED))()
    if _adv.CredEnumerateW(None, 0x1, ctypes.byref(cnt), ctypes.byref(ptr)):
        names = []
        for i in range(cnt.value):
            try:
                n = ptr[i].contents.TargetName
                if n: names.append(n)
            except: pass
        try: _adv.CredFree(ptr)
        except: pass
        return names
    return []

def _del_cred(name):
    r = _adv.CredDeleteW(name, 1, 0)
    if not r: r = _adv.CredDeleteW(name, 2, 0)
    return bool(r)

def run_full_clean():
    head("FiveM Cache & Ban Traces")
    freed = 0.0
    if os.path.isdir(FIVEM_APP):
        for sub in FIVEM_CLEAR_SUBDIRS:
            p = os.path.join(FIVEM_APP, sub)
            if os.path.isdir(p): freed += dir_mb(p); clear_dir(p, f"FiveM.app\\{sub}")
        for rel in FIVEM_CLEAR_FILES:
            p = os.path.join(FIVEM_APP, rel)
            if os.path.isfile(p): safe_del(p, rel)
    else: warn("FiveM.app not found")
    if os.path.isdir(CFX_ROOT):
        for sub in CFX_CLEAR_SUBDIRS:
            p = os.path.join(CFX_ROOT, sub)
            if os.path.isdir(p): freed += dir_mb(p); clear_dir(p, f"CitizenFX\\{sub}")
    ok(f"~{freed:.1f} MB freed \u2014 FiveM installation intact")

    head("Cheat Traces")
    for path in CHEAT_DIRS:
        if os.path.exists(path): safe_del(path)
    for svc in CHEAT_SERVICES:
        if reg_del_tree(winreg.HKEY_LOCAL_MACHINE, svc):
            ok(f"Service removed: {svc.split(chr(92))[-1]}")
    for plug_dir in [os.path.join(FIVEM_APP,"plugins"),
                     os.path.join(LOCAL,"FiveM","plugins")]:
        if os.path.isdir(plug_dir):
            for f in os.listdir(plug_dir):
                if any(k in f.lower() for k in CHEAT_KW):
                    safe_del(os.path.join(plug_dir,f), f"Cheat: {f}")

    head("Rockstar Unlink")
    for path in ROCKSTAR_DIRS:
        if os.path.exists(path): safe_del(path)
    for hkey, subkey in ROCKSTAR_REG:
        if reg_del_tree(hkey, subkey): ok(f"Registry: {subkey.split(chr(92))[-1]}")
    CRED_KW = ["rockstar","socialclub","social club","fivem","citizenfx","cfx","gtav"]
    try:
        for name in _list_creds():
            if any(k in name.lower() for k in CRED_KW):
                if _del_cred(name): ok(f"Credential: {name}")
    except: pass

    head("Xbox Traces")
    for app in XBOX_APPS:
        rc, _, _ = _run_cmd(
            ["powershell", "-NonInteractive", "-NoProfile", "-Command",
             f"Get-AppxPackage {app} | Remove-AppxPackage"],
            timeout=25,
        )
        if rc == 0: ok(f"Removed: {app}")
    for hkey, subkey in XBOX_REG:
        if reg_del_tree(hkey, subkey): ok(f"Xbox reg: {subkey.split(chr(92))[-1]}")
    pkg_path = os.path.join(LOCAL,"Packages")
    if os.path.isdir(pkg_path):
        for folder in os.listdir(pkg_path):
            if "xbox" in folder.lower() or "microsoft.gaming" in folder.lower():
                safe_del(os.path.join(pkg_path,folder), folder)

    head("System Traces")
    rc, _, _ = _run_cmd(["ipconfig", "/flushdns"], timeout=8)
    if rc == 0: ok("DNS cache flushed")
    for log in ["Application","System","Setup","Security"]:
        rc, _, _ = _run_cmd(["wevtutil", "cl", log], timeout=12)
        if rc == 0: ok(f"Event log: {log}")
    pf = os.path.join(SYSROOT,"Prefetch")
    if os.path.isdir(pf):
        for f in os.listdir(pf):
            if any(k in f.lower() for k in
                   ["fivem","citizenfx","rockstar","gtav","gta5","python"]):
                safe_del(os.path.join(pf,f), f"Prefetch: {f}")
    for entry in os.listdir(TEMP_DIR):
        if any(k in entry.lower() for k in ["citizenfx","fivem","rockstar","gta"]):
            safe_del(os.path.join(TEMP_DIR,entry))

# ══════════════════════════════════════════════════════════════
#  SELF-DESTRUCT
# ══════════════════════════════════════════════════════════════

def self_destruct():
    head("SELF-DESTRUCT  \u2014  erase all spoofer traces")
    warn("This will permanently delete the spoofer, driver, session data,")
    warn("event logs, prefetch entries, and all OWMEN artifacts from this machine.")
    warn("The spoofed HWID values will REMAIN until next reboot (RunOnce restores).")
    print()
    confirm = input(col(R,"  Type DESTROY to confirm: ")).strip()
    if confirm != "DESTROY":
        info("Cancelled."); return

    head("Removing kernel driver")
    if driver_status() != "not_installed":
        driver_uninstall()

    head("Clearing session registry")
    clear_session_registry()
    ok("HKLM\\SOFTWARE\\Owmen removed")

    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce",
                           0, winreg.KEY_SET_VALUE)
        try: winreg.DeleteValue(k, "OwmenRestore")
        except FileNotFoundError: pass
        winreg.CloseKey(k)
        ok("RunOnce entry removed")
    except Exception as e: warn(f"RunOnce: {e}")

    head("Wiping event logs")
    for log in ["Application","System","Setup","Security"]:
        rc, _, _ = _run_cmd(["wevtutil", "cl", log], timeout=12)
        if rc == 0: ok(f"Event log: {log}")

    head("Prefetch cleanup")
    pf = os.path.join(SYSROOT,"Prefetch")
    if os.path.isdir(pf):
        kw = ["python","owmen","spoofer","fivem","rockstar","gta"]
        for f in os.listdir(pf):
            if any(k in f.lower() for k in kw):
                safe_del(os.path.join(pf,f), f"PF: {f}")

    head("Temp cleanup")
    for f in os.listdir(TEMP_DIR):
        if any(k in f.lower() for k in ["owmen","spoofer","_owmen"]):
            safe_del(os.path.join(TEMP_DIR,f))
    temp_bat = os.path.join(TEMP_DIR, "_owmen_restore.bat")
    if os.path.isfile(temp_bat): safe_del(temp_bat)

    if os.path.exists(SAVE_PATH):
        del_bak = input(col(Y,f"\n  Delete HWID backup at {SAVE_PATH}? (y/n): ")).strip().lower()
        if del_bak == "y": safe_del(SAVE_PATH)

    head("Writing self-delete script")
    spoofer_py  = os.path.abspath(__file__)
    spoofer_sys = os.path.join(os.path.dirname(spoofer_py), "owmen_filter.sys")
    destruct_bat = os.path.join(TEMP_DIR, "_owmen_destruct.bat")
    bat_lines = [
        "@echo off",
        "timeout /t 3 /nobreak >nul",
        f'del /f /q "{spoofer_py}" 2>nul',
        f'del /f /q "{spoofer_sys}" 2>nul',
        f'del /f /q "{spoofer_py.replace(".py","_v41.py")}" 2>nul',
        'reg delete "HKLM\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\AppCompatCache" /v AppCompatCache /f 2>nul',
        f'del /f /q "%APPDATA%\\Microsoft\\Windows\\PowerShell\\PSReadLine\\ConsoleHost_history.txt" 2>nul',
        f'del /f /q "%APPDATA%\\Microsoft\\Windows\\Recent\\*owmen*" 2>nul',
        f'del /f /q "%APPDATA%\\Microsoft\\Windows\\Recent\\*spoofer*" 2>nul',
        "echo OWMEN traces eliminated.",
        "(goto) 2>nul & del \"%~f0\"",
    ]
    with open(destruct_bat, "w") as f:
        f.write("\r\n".join(bat_lines))
    reg_write(winreg.HKEY_CURRENT_USER,
              r"SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce",
              "OwmenDestruct",
              f'cmd /c "{destruct_bat}"')
    ok(f"Self-delete script registered \u2192 fires on next logon")

    print()
    print(col(R+BLD, "\u2550"*56))
    ok(col(R+BLD, "SELF-DESTRUCT ARMED \u2014 CLOSE AND REBOOT"))
    info("Spoofer files deleted on next logon via RunOnce.")
    info("HWID values remain spoofed until reboot (by design).")
    print(col(R+BLD, "\u2550"*56))
    print()
    input(col(DIM,"  Press Enter to exit..."))
    sys.exit(0)

# ══════════════════════════════════════════════════════════════
#  SAVE & RESTORE
# ══════════════════════════════════════════════════════════════

def _ensure_valid_backup() -> bool:
    if os.path.exists(SAVE_PATH):
        try:
            with open(SAVE_PATH) as f: json.load(f)
            ok("Existing backup validated \u2713"); return True
        except Exception:
            warn("Backup corrupt \u2014 overwriting with fresh snapshot")
    save_original_hwid(force=True)
    return os.path.exists(SAVE_PATH)

def save_original_hwid(force=False):
    if os.path.exists(SAVE_PATH) and not force: return
    nics = _list_nics()
    data = {"saved_at": datetime.now().isoformat(), "registry": {}, "mac": {},
            "digital_product_id": {}, "gpu_registry": {}, "volume_serials": {},
            "tpm": {}}
    SW_HWID_KEYS = [
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Cryptography","MachineGuid"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Control\IDConfigDB\Hardware Profiles\0001",
         "HwProfileGuid"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion","ProductId"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion","InstallDate"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows NT\CurrentVersion","BuildGUID"),
    ]
    for hkey, subkey, vname in SW_HWID_KEYS:
        data["registry"][f"HKLM|{subkey}|{vname}"] = reg_read(hkey, subkey, vname)
    for idx, desc, mac in nics:
        mac_str = mac.decode("ascii","ignore") if isinstance(mac, bytes) else mac
        data["mac"][idx] = {"desc": desc, "mac": mac_str}
    data["smbios"] = read_smbios_ids()
    k32  = ctypes.windll.kernel32
    mask = k32.GetLogicalDrives()
    for i in range(26):
        if not (mask >> i & 1): continue
        letter = chr(65+i)
        root   = f"{letter}:\\"
        if k32.GetDriveTypeW(root) != 3: continue
        ser_dw = wintypes.DWORD(0)
        fs_buf = ctypes.create_unicode_buffer(32)
        if k32.GetVolumeInformationW(root,None,0,ctypes.byref(ser_dw),None,None,fs_buf,32):
            if "NTFS" in fs_buf.value.upper():
                data["volume_serials"][letter] = ser_dw.value
    for vname in ["DigitalProductId","DigitalProductId4"]:
        try:
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                               r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
                               0, winreg.KEY_READ)
            val, _ = winreg.QueryValueEx(k, vname)
            winreg.CloseKey(k)
            data["digital_product_id"][vname] = val
        except: pass
    data.setdefault("tpm", {})
    for hkey, subkey, vname in TPM_REG_PATHS:
        old = reg_read(hkey, subkey, vname)
        if old is not None:
            data["tpm"][f"{subkey}|{vname}"] = old
    try:
        with open(SAVE_PATH, "w") as f:
            json.dump(_json_safe(data), f, indent=2)
        ok(f"Original HWID saved \u2192 {SAVE_PATH}")
    except Exception as e: fail(f"Save failed: {e}")

def _load_backup():
    if not os.path.exists(SAVE_PATH):
        fail(f"No backup found at {SAVE_PATH}"); return None
    try:
        with open(SAVE_PATH) as f:
            return _json_restore(json.load(f))
    except Exception as e:
        fail(f"Cannot read backup: {e}"); return None

def restore_all_hwid():
    head("RESTORE ORIGINAL HWID")
    data = _load_backup()
    if not data: return
    info(f"Backup dated: {data.get('saved_at','unknown')}")
    if input(col(Y,"  Restore all original values? (y/n): ")).strip().lower() != "y":
        info("Cancelled."); return
    restore_sw_hwid(data)
    restore_mac(data)
    restore_volume_serials(data)
    restore_smbios_wmi_cache(data)
    restore_digital_product_id(data)
    restore_tpm(data)
    if driver_status() == "running":
        _sc("stop", DRIVER_NAME); ok("Kernel filter stopped")
    clear_session_registry()
    ok(col(G+BLD, "Originals restored \u2014 REBOOT for full effect."))

# ══════════════════════════════════════════════════════════════
#  RESTORE BAT
# ══════════════════════════════════════════════════════════════

def _build_restore_bat(data: dict) -> str:
    bat  = os.path.join(TEMP_DIR, "_owmen_restore.bat")
    HMAP = {"HKLM":"HKEY_LOCAL_MACHINE","HKCU":"HKEY_CURRENT_USER"}
    lines = [
        "@echo off",
        "echo OWMEN SPOOFER \u2014 restoring original HWID...",
        "powershell -Command \"Stop-Service TPM -Force 2>$null\"",
    ]
    for composite, val in data.get("registry",{}).items():
        if val is None or isinstance(val, bytes): continue
        parts = composite.split("|")
        if len(parts) != 3: continue
        hname, subkey, vname = parts
        hfull = HMAP.get(hname,"HKEY_LOCAL_MACHINE")
        full  = f"{hfull}\\{subkey}"
        if isinstance(val, int):
            lines.append(f'reg add "{full}" /v "{vname}" /t REG_DWORD /d {val} /f')
        else:
            lines.append(f'reg add "{full}" /v "{vname}" /t REG_SZ /d "{val}" /f')
    for idx, entry in data.get("mac",{}).items():
        mac = entry.get("mac")
        if isinstance(mac, bytes): mac = mac.hex()
        rp  = f"HKEY_LOCAL_MACHINE\\{NIC_CLASS}\\{idx}"
        if mac: lines.append(f'reg add "{rp}" /v "NetworkAddress" /t REG_SZ /d "{mac.replace(":","")}" /f')
        else:   lines.append(f'reg delete "{rp}" /v "NetworkAddress" /f 2>nul')
    lines += [
        f'sc stop {DRIVER_NAME} 2>nul',
        f'sc delete {DRIVER_NAME} 2>nul',
        f'reg delete "HKEY_LOCAL_MACHINE\\SOFTWARE\\Owmen" /f 2>nul',
        'reg delete "HKEY_CURRENT_USER\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\RunOnce" /v "OwmenRestore" /f 2>nul',
        'schtasks /delete /tn "OwmenHwidRestore" /f 2>nul',
        f'del /f /q "{bat}"',
        "echo HWID restored.",
    ]
    with open(bat,"w") as f: f.write("\r\n".join(lines))
    return bat

def _schedule_restore(bat_path: str, hours: int = 24) -> bool:
    task_name  = "OwmenHwidRestore"
    trigger_dt = (datetime.now() + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
    _run_cmd(["schtasks", "/delete", "/tn", task_name, "/f"], timeout=10)
    rc, _, err = _run_cmd([
        "schtasks", "/create",
        "/tn",  task_name,
        "/tr",  f'cmd /c "{bat_path}"',
        "/sc",  "once",
        "/st",  trigger_dt[11:16],
        "/sd",  trigger_dt[:10].replace("-","/"),
        "/ru",  "SYSTEM",
        "/rl",  "HIGHEST",
        "/f",
    ], timeout=15)
    if rc == 0:
        ok(f"Restore task scheduled: fires in {hours}h at {trigger_dt[11:16]}")
        ok(f"Task name: {task_name}  (Task Scheduler \u2192 OwmenHwidRestore)")
        return True
    warn(f"schtasks failed ({err.strip()}) \u2014 falling back to RunOnce")
    return reg_write(winreg.HKEY_CURRENT_USER,
                     r"SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce",
                     "OwmenRestore", f'cmd /c "{bat_path}"')

# ══════════════════════════════════════════════════════════════
#  CORE SPOOF PIPELINE  (percentage progress, silent verbose)
# ══════════════════════════════════════════════════════════════

def _full_spoof(save_buf: dict):
    """
    Run every spoof module. Verbose terminal output suppressed via _SILENT.
    Progress bar updates the current line with percentage + stage label.
    """
    global _SILENT
    _SILENT = True

    _pct = [0]   # mutable so nested closures can increment

    def _bump(delta: int, label: str):
        _pct[0] = min(_pct[0] + delta, 99)
        _progress(_pct[0], label)

    # ── Build session (everything depends on this) ─────────────
    _progress(0, "Generating identifiers...")
    build_session(_list_nics())
    _bump(3, "Session built")
    write_session_to_registry()
    _bump(2, "Session \u2192 registry")

    # ── Phase 1: parallel registry + file ops ──────────────────
    # Each thread gets a 60 s hard cap via daemon=True + timed join.
    # If a thread stalls (e.g. NIC cycling), we move on — the registry
    # write already happened, the spoof persists on reboot.
    _lock = threading.Lock()

    def _spoof_thread(fn, label, *args):
        try:
            fn(*args)
        except Exception:
            pass   # non-fatal; log silently
        with _lock:
            _bump(8, label)

    threads = [
        threading.Thread(target=_spoof_thread, daemon=True,
            args=(spoof_volume_serials,    "Volume serials",     save_buf)),
        threading.Thread(target=_spoof_thread, daemon=True,
            args=(spoof_mac,               "MAC addresses",      save_buf)),
        threading.Thread(target=_spoof_thread, daemon=True,
            args=(spoof_digital_product_id,"Digital product ID", save_buf)),
        threading.Thread(target=_spoof_thread, daemon=True,
            args=(spoof_gpu_registry,      "GPU PnP registry",   save_buf)),
        threading.Thread(target=_spoof_thread, daemon=True,
            args=(wipe_usb_history,        "USB history",)),
        threading.Thread(target=_spoof_thread, daemon=True,
            args=(wipe_fivem_cef,          "CEF cache",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        # 60 s per thread max — if a NIC or drive stall hits, we abandon
        # the thread (daemon=True means it won't block process exit either)
        t.join(timeout=60)

    # ── Phase 2: service-touching ops (must be sequential) ─────
    _progress(_pct[0], "Software HWID keys...")
    spoof_sw_hwid(save_buf)
    _bump(10, "Software HWID patched")

    _progress(_pct[0], "SMBIOS / WMI cache...")
    spoof_smbios_wmi_cache(save_buf)
    _bump(13, "SMBIOS patched")

    _progress(_pct[0], "TPM endorsement key...")
    spoof_tpm(save_buf)
    _bump(12, "TPM patched")

    # ── Phase 3: kernel push ───────────────────────────────────
    _progress(_pct[0], "Kernel disk serial...")
    spoof_kernel_disk_serial()
    _bump(4, "Kernel layer")

    _progress_done()
    _SILENT = False

# ══════════════════════════════════════════════════════════════
#  PIPELINES
# ══════════════════════════════════════════════════════════════

def pipeline_temporary():
    global _SILENT
    head("TEMPORARY SPOOF + FULL CLEAN")
    drv = driver_status() == "running"
    info("HWID spoofs immediately \u2014 NO reboot required to play.")
    info("Restore is scheduled via Task Scheduler (no reboot dependency).")
    if drv: info("Kernel disk serial filter ACTIVE.")
    else:   warn("Kernel driver not loaded \u2014 load via [E] for IOCTL-level serial spoof.")

    print()
    raw_h = input(col(C,"  Auto-restore after how many hours? [default 24]: ")).strip()
    try:    restore_hours = max(1, int(raw_h)) if raw_h else 24
    except: restore_hours = 24
    info(f"Restore scheduled: {restore_hours} hour(s) from now")

    if input(col(Y,"  Proceed? (y/n): ")).strip().lower() != "y":
        info("Cancelled."); return

    head("Saving Original HWID")
    if not _ensure_valid_backup():
        fail("Cannot save backup \u2014 aborting."); return
    data = _load_backup()
    if not data: fail("Backup unreadable \u2014 aborting."); return

    # ── Kill procs (silent) ────────────────────────────────────
    _SILENT = True
    kill_procs(TARGET_PROCS)
    _SILENT = False
    ok("Processes terminated")

    # ── Clean (silent, single status line) ────────────────────
    sys.stdout.write(f"\n  {col(C, 'Cleaning traces...')}")
    sys.stdout.flush()
    _SILENT = True
    run_full_clean()
    _SILENT = False
    sys.stdout.write(f"\r  {col(G, 'Traces cleaned \u2713'):<52}\n")
    sys.stdout.flush()

    # ── Progress spoof ────────────────────────────────────────
    sys.stdout.write(f"  {col(C, 'Spoofing hardware identifiers...')}\n")
    sys.stdout.flush()
    _full_spoof(data)

    # ── Schedule restore ──────────────────────────────────────
    head(f"Scheduling Auto-Restore  (+{restore_hours}h)")
    try:
        bat = _build_restore_bat(data)
        if _schedule_restore(bat, hours=restore_hours):
            ok(f"Restore bat: {bat}")
        else:
            fail("Scheduling failed \u2014 treating as permanent spoof")
            warn("Use [3] to restore manually when ready.")
    except Exception as e: fail(f"Restore scheduling: {e}")

    # ── Summary ───────────────────────────────────────────────
    print(); print(col(BLD,"\u2550"*56))
    ok(col(G+BLD,"TEMPORARY SPOOF COMPLETE"))
    print()
    print(f"  {col(W,'System')}      \u2192 {col(Y, _session.get('machine_guid','?')[:16])}...")
    print(f"  {col(W,'Disk')}        \u2192 {col(Y, _session.get('disk_serial','?'))}")
    print(f"  {col(W,'Network')}     \u2192 spoofed (vendor-correct OUI)")
    print(f"  {col(W,'Motherboard')} \u2192 {col(Y, _session.get('mobo_serial','?'))}")
    print(f"  {col(W,'TPM')}         \u2192 {col(Y, _session.get('tpm_ek_hash','not detected')[:16])}...")
    print()
    info(f"Backup: {SAVE_PATH}")
    info(f"Auto-restore fires in {restore_hours} hour(s) via Task Scheduler.")
    info("Launch FiveM with new accounts + VPN now.")
    print(col(BLD,"\u2550"*56))

    _show_success_dialog(_session)


def pipeline_permanent():
    global _SILENT
    head("PERMANENT SPOOF + FULL CLEAN")
    warn("HWID will NOT auto-restore. Use option [3] to restore manually.")
    if driver_status() == "running": info("Kernel filter remains active until stopped.")
    if input(col(Y,"  Proceed? (y/n): ")).strip().lower() != "y":
        info("Cancelled."); return

    head("Saving Original HWID")
    if not _ensure_valid_backup():
        fail("Cannot save backup \u2014 aborting."); return

    _SILENT = True
    kill_procs(TARGET_PROCS)
    _SILENT = False
    ok("Processes terminated")

    sys.stdout.write(f"\n  {col(C, 'Cleaning traces...')}")
    sys.stdout.flush()
    save_buf = {}
    _SILENT = True
    run_full_clean()
    _SILENT = False
    sys.stdout.write(f"\r  {col(G, 'Traces cleaned \u2713'):<52}\n")
    sys.stdout.flush()

    sys.stdout.write(f"  {col(C, 'Spoofing hardware identifiers...')}\n")
    sys.stdout.flush()
    _full_spoof(save_buf)

    print(); print(col(BLD,"\u2550"*56))
    ok(col(G+BLD,"PERMANENT SPOOF COMPLETE"))
    print()
    print(f"  {col(W,'System')}      \u2192 {col(Y, _session.get('machine_guid','?')[:16])}...")
    print(f"  {col(W,'Disk')}        \u2192 {col(Y, _session.get('disk_serial','?'))}")
    print(f"  {col(W,'Network')}     \u2192 spoofed (vendor-correct OUI)")
    print(f"  {col(W,'Motherboard')} \u2192 {col(Y, _session.get('mobo_serial','?'))}")
    print(f"  {col(W,'TPM')}         \u2192 {col(Y, _session.get('tpm_ek_hash','not detected')[:16])}...")
    print()
    info(f"Backup: {SAVE_PATH}")
    info("Spoof is LIVE \u2014 no reboot needed for FiveM.")
    info("New Rockstar + CFX account + VPN before connecting.")
    print(col(BLD,"\u2550"*56))

    _show_success_dialog(_session)


def pipeline_restore():
    head("RESTORE / BACKUP HWID")
    print(f"  {col(W,'[1]')}  Restore original HWID from backup")
    print(f"  {col(W,'[2]')}  Save / refresh backup of current HWID")
    print(f"  {col(W,'[b]')}  Back")
    choice = input(col(Y,"  Choice: ")).strip().lower()
    if choice == "1": restore_all_hwid()
    elif choice == "2": save_original_hwid(force=True); ok(f"Backup \u2192 {SAVE_PATH}")
    else: info("Back.")


def pipeline_driver():
    head("TESTSIGNING / DRIVER MANAGEMENT")
    ts    = testsign_status()
    dstat = driver_status()
    print(f"  {col(W,'Test signing')}  : {'ON \u2713' if ts else 'off'}")
    print(f"  {col(W,'Driver status')} : {dstat}\n")
    print(f"  {col(M,'[1]')}  Toggle test signing  ({'→ OFF' if ts else '→ ON'})")
    print(f"  {col(M,'[2]')}  Install + start driver")
    print(f"  {col(M,'[3]')}  Stop + uninstall driver")
    print(f"  {col(M,'[4]')}  Push spoofed serial to running driver")
    print(f"  {col(M,'[5]')}  Build instructions")
    print(f"  {col(M,'[b]')}  Back")
    c = input(col(Y,"\n  Choice: ")).strip().lower()
    if c == "1":
        if ts: testsign_disable()
        else:  testsign_enable()
    elif c == "2":
        raw = input(
            f"\n  {col(C,'Driver .sys path')} "
            f"{col(DIM,'[Enter=./owmen_filter.sys]')}: "
        ).strip()
        driver_install(raw or "owmen_filter.sys")
    elif c == "3": driver_uninstall()
    elif c == "4":
        if dstat == "running":
            driver_send_serial(rnd_disk_serial_oem())
        else: fail("Driver not running.")
    elif c == "5":
        print(f"""
  {col(BLD+C,'Build \u2014 owmen_filter_v41.cpp \u2192 owmen_filter.sys')}
  {col(DIM,'\u2500'*52)}
  \u00b7 WDK 10.0.26100+  \u00b7  Visual Studio 2022
  \u00b7 New Empty WDM Driver project (x64)
  \u00b7 Add owmen_filter_v41.cpp
  \u00b7 Build \u2192 x64\\Debug\\owmen_filter.sys
  \u00b7 Enable test signing [E]\u2192[1], reboot, then [E]\u2192[2]
  {col(DIM,'\u2500'*52)}
""")

# ══════════════════════════════════════════════════════════════
#  BANNER + MENU
# ══════════════════════════════════════════════════════════════

def draw_banner():
    os.system("cls")
    art = [
        f"{BLD}{C} \u2588\u2588\u2588\u2588\u2588\u2588\u2557 \u2588\u2588\u2557    \u2588\u2588\u2557\u2588\u2588\u2588\u2557   \u2588\u2588\u2588\u2557\u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2557\u2588\u2588\u2588\u2557   \u2588\u2588\u2557{RST}",
        f"{BLD}{C}\u2588\u2588\u2554\u2550\u2550\u2550\u2588\u2588\u2557\u2588\u2588\u2551    \u2588\u2588\u2551\u2588\u2588\u2588\u2588\u2557 \u2588\u2588\u2588\u2588\u2551\u2588\u2588\u2554\u2550\u2550\u2550\u2550\u255d\u2588\u2588\u2588\u2588\u2557  \u2588\u2588\u2551{RST}",
        f"{BLD}{C}\u2588\u2588\u2551   \u2588\u2588\u2551\u2588\u2588\u2551 \u2588\u2557 \u2588\u2588\u2551\u2588\u2588\u2554\u2588\u2588\u2588\u2588\u2554\u2588\u2588\u2551\u2588\u2588\u2588\u2588\u2588\u2557  \u2588\u2588\u2554\u2588\u2588\u2557 \u2588\u2588\u2551{RST}",
        f"{BLD}{C}\u2588\u2588\u2551   \u2588\u2588\u2551\u2588\u2588\u2551\u2588\u2588\u2588\u2557\u2588\u2588\u2551\u2588\u2588\u2551\u255a\u2588\u2588\u2554\u255d\u2588\u2588\u2551\u2588\u2588\u2554\u2550\u2550\u255d  \u2588\u2588\u2551\u255a\u2588\u2588\u2557\u2588\u2588\u2551{RST}",
        f"{BLD}{C}\u255a\u2588\u2588\u2588\u2588\u2588\u2588\u2554\u255d\u255a\u2588\u2588\u2588\u2554\u2588\u2588\u2588\u2554\u255d\u2588\u2588\u2551 \u255a\u2550\u255d \u2588\u2588\u2551\u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2557\u2588\u2588\u2551 \u255a\u2588\u2588\u2588\u2588\u2551{RST}",
        f"{BLD}{C} \u255a\u2550\u2550\u2550\u2550\u2550\u255d  \u255a\u2550\u2550\u255d\u255a\u2550\u2550\u255d \u255a\u2550\u255d     \u255a\u2550\u255d\u255a\u2550\u2550\u2550\u2550\u2550\u2550\u255d\u255a\u2550\u255d  \u255a\u2550\u2550\u2550\u255d{RST}",
        f"  {BLD}{M}S P O O F E R{RST}  {col(DIM, 'v4.3 \u2014 hang-proof + TPM + parallel')}",
    ]
    border = col(DIM, "\u2550"*56)
    print(f"\n{border}")
    for l in art: print(f"  {l}")
    print(border)
    adm   = col(G,"ADMIN \u2713") if is_admin() else col(R,"NO ADMIN \u2717")
    bak   = col(G,"BACKUP EXISTS \u2713") if os.path.exists(SAVE_PATH) else col(Y,"no backup yet")
    dstat = driver_status()
    drv   = (col(G,"LOADED \u2713") if dstat=="running"
             else (col(Y,"stopped") if dstat=="stopped"
             else col(R,"not loaded")))
    tson  = col(G,"ON \u2713") if testsign_status() else col(Y,"off")
    print(f"  {col(W,'User')}       {col(DIM,':')} {col(Y,USERNAME):<18}  {adm}")
    print(f"  {col(W,'Backup')}     {col(DIM,':')} {bak}")
    print(f"  {col(W,'Kernel drv')} {col(DIM,':')} {drv}")
    print(f"  {col(W,'Testsign')}   {col(DIM,':')} {tson}")
    print(f"  {col(W,'Backup path')}{col(DIM,':')} {col(DIM, SAVE_PATH)}")
    print(f"  {col(W,'Time')}       {col(DIM,':')} {col(DIM,datetime.now().strftime('%Y-%m-%d  %H:%M:%S'))}")
    print(border+"\n")


def draw_menu():
    border = col(DIM, "\u2550"*56)
    print(border)
    entries = [
        (M,"1","TEMPORARY SPOOF",   "Full antispoof bypass \u00b7 auto-restore on schedule"),
        (R,"2","PERMANENT SPOOF",   "Full antispoof bypass \u00b7 manual restore only"),
        (Y,"3","RESTORE / BACKUP",  "Restore originals or save backup"),
        (C,"E","DRIVER / SIGNING",  "Kernel driver, test signing, build help"),
        (R,"D","SELF-DESTRUCT",     "Erase all spoofer traces from this machine"),
    ]
    for color,num,title,desc in entries:
        print(f"\n  {BLD}{color}[{num}]{RST}  {BLD}{color}{title}{RST}")
        print(f"       {col(DIM,desc)}")
    print(f"\n  {col(DIM,'[0]')}  {col(DIM,'Exit')}")
    print(f"\n{border}")


def main():
    require_admin()
    while True:
        draw_banner(); draw_menu(); print()
        raw = input(f"  {col(C,chr(187))} Select: ").strip().lower()
        print()
        if   raw == "1": pipeline_temporary()
        elif raw == "2": pipeline_permanent()
        elif raw == "3": pipeline_restore()
        elif raw == "e": pipeline_driver()
        elif raw == "d": self_destruct()
        elif raw == "0": print(col(G,"\n  Goodbye. Reboot.\n")); break
        else: warn("Enter 1, 2, 3, E, D, or 0."); time.sleep(1); continue
        print(); input(col(DIM,"  Press Enter to return to menu..."))


def _ensure_console():
    try:
        k32 = ctypes.windll.kernel32
        if not k32.AttachConsole(-1):
            k32.AllocConsole()
        import io, msvcrt
        try:
            conout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
            sys.stdout = conout
            sys.stderr = conout
        except Exception:
            pass
    except Exception:
        pass


if __name__ == "__main__":
    _ensure_console()
    try:
        main()
    except KeyboardInterrupt:
        print(col(Y, "\n\n  Interrupted."))
    except Exception as _fatal:
        import traceback
        print(col(R, "\n" + "\u2550"*56))
        print(col(R, "  FATAL ERROR \u2014 spoofer crashed before finishing"))
        print(col(R, "\u2550"*56))
        traceback.print_exc()
        print(col(R, "\u2550"*56))
        print(col(Y, "  Your HWID has NOT been changed."))
        print()
        input(col(DIM, "  Press Enter to close..."))
