# Generic MaaFramework task executor via MaaFW Python API.
import ctypes, json, re, sys, time
from pathlib import Path

def find_game_window(class_regex, window_regex):
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(class_regex, None)
    if hwnd:
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 511)
        if buf.value and re.search(window_regex, buf.value):
            return int(hwnd)
    results = []
    def enum_proc(hwnd, lparam):
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 511)
        cls = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls, 127)
        if buf.value and re.search(class_regex, cls.value) and re.search(window_regex, buf.value):
            results.append(int(hwnd))
        return 1
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_int)
    user32.EnumWindows(WNDENUMPROC(enum_proc), 0)
    return results[0] if results else None

def scan_daily_entries(game_dir, interface):
    entries = []
    for f in (game_dir / "tasks").glob("*.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except:
            continue
        for t in data.get("task", []):
            entry = t.get("entry", t.get("name", ""))
            if "daily" in t.get("group", []):
                entries.append(entry)
    for p in interface.get("preset", []):
        name = p.get("name", "")
        if "daily" in name.lower() or "full" in name.lower():
            for t in p.get("task", []):
                entries.append(t.get("name", ""))
    seen = set()
    return [e for e in entries if not (e in seen or seen.add(e))]

def main():
    if len(sys.argv) < 3:
        print("Usage: maa_runner.py <game_dir> <entry|daily>")
        print("  daily  - run all tasks in the daily group")
        return
    base = Path(__file__).resolve().parent
    game_dir = None
    for a in sys.argv[1:3]:
        for p in [Path(a), base / a]:
            if p.exists() and (p / "interface.json").exists():
                game_dir = p.resolve()
                break
        if game_dir:
            break
    if not game_dir:
        print("ERROR: game dir not found")
        return
    interface = json.loads((game_dir / "interface.json").read_text(encoding="utf-8"))
    task = sys.argv[2]
    if task.lower() == "daily":
        entries = scan_daily_entries(game_dir, interface)
        if not entries:
            print("ERROR: no daily tasks found")
            return
        print("daily entries:", entries)
    else:
        entries = [task]
    from maa.resource import Resource
    from maa.toolkit import Toolkit
    res = Resource()
    print("loading resource:", game_dir)
    j = res.post_bundle(str(game_dir))
    j.wait()
    if not j.status.succeeded:
        print("ERROR: resource load failed")
        return
    ctrl_type = None
    win32_cfg = None
    for c in interface.get("controller", []):
        typ = c.get("type", "")
        if typ == "Win32" and "win32" in c:
            ctrl_type = "win32"
            win32_cfg = c["win32"]
            break
        elif typ == "Adb":
            ctrl_type = "adb"
            break
    if ctrl_type == "win32":
        hwnd = find_game_window(win32_cfg.get("class_regex","."), win32_cfg.get("window_regex","."))
        if not hwnd:
            print("ERROR: game window not found")
            print("  class:", win32_cfg.get("class_regex"))
            print("  title:", win32_cfg.get("window_regex"))
            return
        print("window:", hwnd)
        from maa.controller import Win32Controller
        from maa.define import MaaWin32ScreencapMethodEnum as SC, MaaWin32InputMethodEnum as IM
        smap = {
            "PrintWindow": SC.PrintWindow, "GDI": SC.GDI, "FramePool": SC.FramePool,
            "DXGI_DesktopDup": SC.DXGI_DesktopDup, "DXGI_DesktopDup_Window": SC.DXGI_DesktopDup_Window,
            "ScreenDC": SC.ScreenDC,
        }
        imap = {
            "Seize": IM.Seize, "SendMessage": IM.SendMessage, "PostMessage": IM.PostMessage,
            "LegacyEvent": IM.LegacyEvent, "PostThreadMessage": IM.PostThreadMessage,
            "SendMessageWithCursorPos": IM.SendMessageWithCursorPos,
            "PostMessageWithCursorPos": IM.PostMessageWithCursorPos,
            "SendMessageWithWindowPos": IM.SendMessageWithWindowPos,
            "PostMessageWithWindowPos": IM.PostMessageWithWindowPos,
        }
        sc_str = win32_cfg.get("screencap", "PrintWindow")
        if sc_str == "Background":
            sc_val = SC.FramePool | SC.PrintWindow
        else:
            sc_val = smap.get(sc_str, SC.PrintWindow)
        ctrl = Win32Controller(hwnd, sc_val,
            imap.get(win32_cfg.get("mouse","Seize"), IM.Seize),
            imap.get(win32_cfg.get("keyboard","PostMessage"), IM.PostMessage))
    elif ctrl_type == "adb":
        from maa.controller import AdbController
        devs = Toolkit.find_adb_devices()
        if not devs:
            print("ERROR: no ADB device")
            return
        print("adb:", devs[0].address)
        ctrl = AdbController(devs[0].adb_path, devs[0].address)
    else:
        print("ERROR: no controller")
        return
    Toolkit.bind(ctrl, res)
    ok = True
    for entry in entries:
        print("run:", entry)
        j = res.post_task(entry)
        j.wait()
        if j.status.succeeded:
            print("OK:", entry)
        else:
            print("FAIL:", entry)
            ok = False
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
