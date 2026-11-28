import atexit
import datetime
import hashlib
import json
import os
import re
import shutil
import socket
import sys
import threading
import time
import uuid
import webbrowser
import subprocess
from pathlib import Path
from tkinter import Tk, Toplevel, Button, Entry, Label, messagebox
from tkinter.ttk import Combobox

from flask import Flask, jsonify, request, send_file

try:
    import msvcrt
except ImportError:
    msvcrt = None

try:
    import fcntl
except ImportError:
    fcntl = None


FLASK_HOST = "127.0.0.1"
APP_VERSION = "2026.10.01-datajson-10"
SCHEMA_VERSION = 6
BACKUP_MAX_COUNT = 30
BACKUP_INTERVAL_SECONDS = 10 * 60
LOCK_ACQUIRE_RETRY_SECONDS = 8
LOCK_RETRY_INTERVAL_SECONDS = 0.25
FIRST_CONNECT_TIMEOUT_SECONDS = 30
HEARTBEAT_TIMEOUT_SECONDS = 20

if getattr(sys, "frozen", False):
    EXE_DIR = Path(sys.executable).resolve().parent
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", EXE_DIR))
else:
    EXE_DIR = Path(__file__).resolve().parent
    BUNDLE_DIR = EXE_DIR

LOCK_FILE = EXE_DIR / "lockfile.lock"
LOCK_HOLDER_INFO_FILE = EXE_DIR / "holder_info.lock"
DATA_FILE = EXE_DIR / "data.json"
TEMPLATE_HTML_FILE = BUNDLE_DIR / "index.html"
BACKUP_DIR = EXE_DIR / "backup"

app = Flask(__name__, static_folder=None)
EXIT_FLAG = threading.Event()
last_heartbeat_time = time.time()
WAIT_FIRST_CONNECT = True
lock_file_handle = None
windows_mutex_handle = None
MUTEX_NAME = "Local\\ProgrammeVersionTracker_" + hashlib.sha256(
    os.path.normcase(str(EXE_DIR)).encode("utf-8")
).hexdigest()
file_save_lock = threading.RLock()
backup_slot_lock = threading.Lock()
next_backup_slot = None
next_backup_at = None
workspace_ready = False

current_user = ""
current_status = "Audio Sync"
lock_holder_info = {"user": "", "status": "", "pid": None}

def now_ms():
    return int(time.time() * 1000)


def iso_timestamp(value_ms=None):
    value_ms = now_ms() if value_ms is None else value_ms
    return datetime.datetime.fromtimestamp(value_ms / 1000, datetime.timezone.utc).astimezone().isoformat(timespec="seconds")


def get_template_path():
    return TEMPLATE_HTML_FILE


def get_random_port():
    """強制向系統要求一個當下絕對可用的隨機 Port，避免 8080 衝突"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((FLASK_HOST, 0))
        return sock.getsockname()[1]


def launch_modern_browser(url):
    """
    強制尋找並使用現代瀏覽器 (Edge 或 Chrome) 開啟 URL，避免舊版 Windows 預設使用 IE。
    如果都找不到，才退回系統預設的 webbrowser。
    """
    if os.name == "nt":
        prog_files = os.environ.get("PROGRAMFILES", "C:\\Program Files")
        prog_files_x86 = os.environ.get("PROGRAMFILES(X86)", "C:\\Program Files (x86)")
        local_app_data = os.environ.get("LOCALAPPDATA", "C:\\Users\\Default\\AppData\\Local")

        # 優先順序：Edge -> Chrome (64bit) -> Chrome (32bit) -> Chrome (User Data)
        browser_paths = [
            os.path.join(prog_files_x86, r"Microsoft\Edge\Application\msedge.exe"),
            os.path.join(prog_files, r"Google\Chrome\Application\chrome.exe"),
            os.path.join(prog_files_x86, r"Google\Chrome\Application\chrome.exe"),
            os.path.join(local_app_data, r"Google\Chrome\Application\chrome.exe")
        ]

        for path in browser_paths:
            if os.path.exists(path):
                try:
                    subprocess.Popen([path, url])
                    return
                except Exception as e:
                    print(f"[Browser Launch Error] {e}")
                    continue
                    
    # 如果不是 Windows 系統，或者真的找不到 Edge/Chrome，則使用系統預設
    webbrowser.open(url)


# ===================== Lock lifecycle =====================
def remove_lockfile_if_possible():
    try:
        LOCK_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def write_lock_holder_info(user, status):
    try:
        with open(LOCK_HOLDER_INFO_FILE, "w", encoding="utf-8") as holder_file:
            holder_file.write(f"{os.getpid()}|{user}|{status}")
    except OSError as exc:
        print(f"[Lock holder info write failed] {exc}")


def acquire_windows_mutex():
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.restype = ctypes.c_bool
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return None
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return None
        return handle
    except Exception as exc:
        print(f"[Mutex initialization failed] {exc}")
        return None


def close_windows_mutex(handle):
    if not handle:
        return
    try:
        import ctypes
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(handle)
    except Exception:
        pass

def acquire_network_file_lock():
    deadline = time.monotonic() + LOCK_ACQUIRE_RETRY_SECONDS
    while True:
        handle = None
        try:
            if not LOCK_FILE.exists():
                with open(LOCK_FILE, "w", encoding="utf-8") as lock_file:
                    lock_file.write("0")
            # 用 r+ 開啟（非 a+），才能靠 seek+write 覆寫而非 append
            handle = open(LOCK_FILE, "r+", encoding="utf-8")
            if os.name == "nt":
                if not msvcrt:
                    raise OSError("Windows file locking module is unavailable")
                if LOCK_FILE.stat().st_size == 0:
                    handle.write("0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                if not fcntl:
                    raise OSError("File locking is unavailable")
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.seek(0)
            handle.write(f"{os.getpid()}|{current_user}|{current_status}")
            handle.flush()
            os.fsync(handle.fileno())
            lock_holder_info["user"] = current_user
            lock_holder_info["status"] = current_status
            lock_holder_info["pid"] = os.getpid()
            return handle
        except (IOError, OSError):
            if handle:
                try:
                    handle.close()
                except OSError:
                    pass
            if time.monotonic() >= deadline:
                return None
            time.sleep(LOCK_RETRY_INTERVAL_SECONDS)


def release_network_file_lock(handle):
    if handle is None:
        return
    try:
        handle.seek(0)
        if os.name == "nt" and msvcrt:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        elif fcntl:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except (IOError, OSError):
        pass
    finally:
        try:
            handle.close()
        except OSError:
            pass

def acquire_system_lock():
    global lock_file_handle, windows_mutex_handle
    if lock_file_handle is not None:
        return True
    local_mutex = acquire_windows_mutex() if os.name == "nt" else None
    if os.name == "nt" and local_mutex is None:
        return False
    network_lock = acquire_network_file_lock()
    if network_lock is None:
        close_windows_mutex(local_mutex)
        return False
    windows_mutex_handle = local_mutex
    lock_file_handle = network_lock
    return True


def release_system_lock():
    global lock_file_handle, windows_mutex_handle
    network_lock, local_mutex = lock_file_handle, windows_mutex_handle
    lock_file_handle, windows_mutex_handle = None, None
    release_network_file_lock(network_lock)
    close_windows_mutex(local_mutex)
    remove_lockfile_if_possible()
    try:
        LOCK_HOLDER_INFO_FILE.unlink(missing_ok=True)
    except OSError:
        pass


atexit.register(release_system_lock)


# ===================== Data validation =====================
def get_revision(data):
    try:
        return max(0, int(data.get("revision", 0)))
    except (AttributeError, TypeError, ValueError):
        return 0


def has_meaningful_user_data(data):
    if not isinstance(data, dict):
        return False
    if str(data.get("programNo", "")).strip() or str(data.get("programName", "")).strip():
        return True
    for records in (data.get("episodes") or {}).values():
        if not isinstance(records, list):
            continue
        for record in records:
            if isinstance(record, dict) and any(str(record.get(field, "")).strip() for field in ("version", "fileNum", "staff", "date", "status", "condition")):
                return True
    return False


def validate_program_data(data):
    if not isinstance(data, dict):
        return False, "Data must be a JSON object."
    for field in ("id", "programNo", "programName"):
        if not isinstance(data.get(field), str):
            return False, f"Missing or invalid field: {field}."
    headers = data.get("headers")
    if not isinstance(headers, dict) or any(not isinstance(headers.get(key), str) for key in ("b", "c", "d", "e")):
        return False, "Column header data is incomplete."
    tracks = data.get("versionTracks")
    if not isinstance(tracks, list) or not tracks:
        return False, "Version track data is incomplete."
    for track in tracks:
        if not isinstance(track, dict) or not isinstance(track.get("id"), str) or not track["id"]:
            return False, "Invalid version track ID."
        try:
            start, end = int(track.get("startEpisode")), int(track.get("endEpisode"))
        except (TypeError, ValueError):
            return False, "Invalid episode range."
        if start < 1 or end < start:
            return False, "Invalid episode range."
    
    episodes = data.get("episodes")
    if not isinstance(episodes, dict):
        return False, "Episode data is invalid."
    seen_file_numbers = {}
    for episode, records in episodes.items():
        episode_label = str(episode).strip()
        if not episode_label or not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
            return False, "Episode record data is invalid."
        for record in records:
            file_number = str(record.get("fileNum", "")).strip()
            if not file_number:
                continue
            previous_episode = seen_file_numbers.get(file_number)
            if previous_episode is not None and previous_episode != episode_label:
                return False, (
                    f"Digital File Number {file_number} already belongs to Episode {previous_episode}; "
                    "the same number may only be used within one Episode."
                )
            seen_file_numbers[file_number] = episode_label
    revision = data.get("revision", 0)
    if not isinstance(revision, int) or revision < 0:
        return False, "Revision must be a non-negative integer."
    return True, ""

def default_program_data():
    return {
        "id": f"prog_{uuid.uuid4()}",
        "programNo": "",
        "programName": "",
        "versionTracks": [{"id": "track_std", "name": "", "startEpisode": 1, "endEpisode": 25}],
        "schemaVersion": SCHEMA_VERSION,
        "revision": 0,
        "lastModified": 0,
        "headers": {"b": "Digital File Number", "c": "Staff no", "d": "Update", "e": "Status"},
        "episodes": {},
    }


def read_data_file():
    try:
        with DATA_FILE.open("r", encoding="utf-8") as file_handle:
            data = json.load(file_handle)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"[data.json read failed] {exc}")
        return None


def write_json_atomic(path, data):
    temporary_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary_path.open("w", encoding="utf-8", newline="\n") as file_handle:
            json.dump(data, file_handle, ensure_ascii=False, indent=2)
            file_handle.write("\n")
            file_handle.flush()
            os.fsync(file_handle.fileno())
        os.replace(temporary_path, path)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise

def initialize_workspace():
    global workspace_ready
    if workspace_ready:
        return
    with file_save_lock:
        if workspace_ready:
            return
        if not DATA_FILE.exists():
            write_json_atomic(DATA_FILE, default_program_data())
        else:
            data = read_data_file()
            if data is None:
                raise ValueError("data.json cannot be read; restore a backup before continuing.")
            valid, message = validate_program_data(data)
            if not valid:
                raise ValueError(f"data.json is invalid: {message}")
        workspace_ready = True


# ===================== Backups and restore =====================
def get_next_backup_slot():
    global next_backup_slot
    if next_backup_slot is not None:
        return next_backup_slot
    BACKUP_DIR.mkdir(exist_ok=True)
    latest_slot, latest_mtime = None, -1.0
    for backup_path in BACKUP_DIR.glob("backup_*.json"):
        match = re.fullmatch(r"backup_(\d{2})\.json", backup_path.name)
        if not match:
            continue
        slot = int(match.group(1))
        if not 1 <= slot <= BACKUP_MAX_COUNT:
            continue
        try:
            modified = backup_path.stat().st_mtime
        except OSError:
            continue
        if modified > latest_mtime:
            latest_slot, latest_mtime = slot, modified
    next_backup_slot = 1 if latest_slot is None else (latest_slot % BACKUP_MAX_COUNT) + 1
    return next_backup_slot


def create_cyclic_backup(reason="scheduled"):
    global next_backup_slot, next_backup_at
    with file_save_lock, backup_slot_lock:
        if not DATA_FILE.exists() or DATA_FILE.stat().st_size == 0:
            return None
        slot = get_next_backup_slot()
        BACKUP_DIR.mkdir(exist_ok=True)
        backup_path = BACKUP_DIR / f"backup_{slot:02d}.json"
        temp_path = backup_path.with_name(f"{backup_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            shutil.copy2(DATA_FILE, temp_path)
            os.replace(temp_path, backup_path)
        except Exception as exc:
            temp_path.unlink(missing_ok=True)
            print(f"[{reason} backup failed] {exc}")
            return None
        next_backup_slot = (slot % BACKUP_MAX_COUNT) + 1
        next_backup_at = now_ms() + BACKUP_INTERVAL_SECONDS * 1000
        return {"slot": slot, "file": backup_path.name, "createdAt": now_ms(), "reason": reason}

def list_backups():
    result = []
    if not BACKUP_DIR.is_dir():
        return result
    for backup_path in BACKUP_DIR.glob("backup_*.json"):
        match = re.fullmatch(r"backup_(\d{2})\.json", backup_path.name)
        if not match:
            continue
        try:
            stat = backup_path.stat()
            result.append({"slot": int(match.group(1)), "file": backup_path.name, "modifiedAt": int(stat.st_mtime * 1000), "size": stat.st_size})
        except OSError:
            pass
    return sorted(result, key=lambda item: item["slot"])


def restore_backup(slot):
    try:
        slot = int(slot)
    except (TypeError, ValueError):
        raise ValueError("Invalid backup slot.")
    if not 1 <= slot <= BACKUP_MAX_COUNT:
        raise ValueError("Backup slot is out of range.")
    source = BACKUP_DIR / f"backup_{slot:02d}.json"
    if not source.exists():
        raise FileNotFoundError("Selected backup does not exist.")
    with file_save_lock:
        with source.open("r", encoding="utf-8") as file_handle:
            restored = json.load(file_handle)
        valid, message = validate_program_data(restored)
        if not valid:
            raise ValueError(f"Selected backup is invalid: {message}")
        # Preserve a recovery point before replacing current data.
        pre_restore = create_cyclic_backup(reason="pre_restore")
        old_data = read_data_file() or {}
        restored["revision"] = get_revision(old_data) + 1
        restored["schemaVersion"] = SCHEMA_VERSION
        restored["lastModified"] = now_ms()
        write_json_atomic(DATA_FILE, restored)
        return restored


def backup_scheduler():
    while not EXIT_FLAG.wait(BACKUP_INTERVAL_SECONDS):
        create_cyclic_backup(reason="scheduled")


# ===================== Server lifecycle =====================
def heartbeat_monitor():
    global WAIT_FIRST_CONNECT
    start_up_time = time.time()
    while not EXIT_FLAG.is_set():
        time.sleep(1)
        now = time.time()
        if WAIT_FIRST_CONNECT:
            if now - last_heartbeat_time < 8:
                WAIT_FIRST_CONNECT = False
            elif now - start_up_time >= FIRST_CONNECT_TIMEOUT_SECONDS:
                clean_and_exit()
        elif now - last_heartbeat_time > HEARTBEAT_TIMEOUT_SECONDS:
            clean_and_exit()


def clean_and_exit():
    if EXIT_FLAG.is_set():
        return
    EXIT_FLAG.set()
    release_system_lock()

    def force_quit():
        time.sleep(0.5)
        os._exit(0)

    threading.Thread(target=force_quit, daemon=True).start()


def popup_msg(title, message, err=False):
    root = Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    if err:
        messagebox.showerror(title, message)
    else:
        messagebox.showinfo(title, message)
    root.destroy()

def prompt_for_lock_holder():
    """Simple login dialog: free-input user/machine no + status."""
    holder = {"user": "", "status": "Audio Sync"}
    root = Tk()
    root.withdraw()
    window = Toplevel(root)
    window.title("Lock Holder Info")
    window.geometry("360x150")
    window.resizable(False, False)

    user_label = Label(window, text="User / Machine No:")
    user_label.pack(padx=10, pady=6)
    user_entry = Entry(window, width=32)
    user_entry.pack()

    status_label = Label(window, text="Status:")
    status_label.pack(padx=10, pady=4)
    status_combo = Combobox(window, values=["Audio Sync", "DI-CG", "Editing", "Dubbing"], state="readonly")
    status_combo.current(0)
    status_combo.pack(pady=4)

    result_holder = {}

    def on_ok():
        result_holder["user"] = user_entry.get().strip()
        result_holder["status"] = status_combo.get()
        window.destroy()

    def on_cancel():
        window.destroy()

    Button(window, text="OK", command=on_ok).pack(pady=8)
    Button(window, text="Cancel", command=on_cancel).pack(pady=6)
    root.wait_window(window)
    return result_holder


def read_lock_holder_info_with_retry():
    deadline = time.monotonic() + 5
    while True:
        holder_info = read_lock_holder_info()
        if holder_info.get("user") or holder_info.get("pid"):
            return holder_info
        if time.monotonic() >= deadline:
            return holder_info
        time.sleep(0.25)


def read_lock_holder_info():
    try:
        content = LOCK_HOLDER_INFO_FILE.read_text(encoding="utf-8").strip()
        parts = content.split("|")
        return {
            "user": parts[1] if len(parts) > 1 else "",
            "status": parts[2] if len(parts) > 2 else "Audio Sync",
            "pid": int(parts[0]) if parts[0].isdigit() else None,
        }
    except Exception:
        return {"user": "", "status": "Audio Sync", "pid": None}


def show_lock_conflict_dialog(holder_info):
    actions = []

    root = Tk()
    root.withdraw()
    window = Toplevel(root)
    window.title("System in use")
    window.geometry("420x180")
    window.resizable(False, False)

    display_user = holder_info.get("user") or ""
    display_status = holder_info.get("status") or "Audio Sync"
    if not display_user and holder_info.get("pid"):
        display_user = f"PID {holder_info.get('pid')}"
    display_user = display_user or "Unknown user"
    holder_pid = holder_info.get("pid")
    message_label = Label(window, text=f"{display_user or holder_pid}正在登入")
    message_label.pack(padx=12, pady=8)
    status_label = Label(window, text=f"Status: {display_status}")
    status_label.pack(padx=12, pady=4)
    notice_label = Label(window, text="請聯絡有關同事跟進")
    notice_label.pack(padx=12, pady=8)

    def on_exit():
        actions.append("exit")
        window.destroy()

    exit_button = Button(window, text="Exit", command=on_exit)
    exit_button.pack(padx=60, pady=16)
    exit_button.config(font=("Segoe UI", 11, "bold"))

    window.deiconify()
    root.update_idletasks()
    root.update()
    root.wait_window(window)
    return actions[0] if actions else "exit"


# ===================== API routes =====================
@app.route("/")
def index():
    initialize_workspace()
    if not TEMPLATE_HTML_FILE.exists():
        return "Bundled index.html template is missing.", 500
    return send_file(TEMPLATE_HTML_FILE)


@app.route("/api/load", methods=["GET"])
def load_data():
    try:
        initialize_workspace()
        data = read_data_file()
        if data is None:
            return jsonify({"status": "error", "message": "data.json cannot be read. Restore a backup before continuing."}), 500
        return jsonify({"status": "success", "data": data, "revision": get_revision(data)})
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/save", methods=["POST"])
def save_data():
    try:
        initialize_workspace()
        incoming = request.get_json(silent=True)
        valid, message = validate_program_data(incoming)
        if not valid:
            return jsonify({"status": "error", "message": message}), 400
        force_overwrite = request.args.get("force") == "1"
        with file_save_lock:
            current = read_data_file()
            if current is None:
                return jsonify({"status": "error", "message": "Current data.json cannot be read; restore a backup first."}), 500
            current_revision = get_revision(current)
            
            if has_meaningful_user_data(current) and not has_meaningful_user_data(incoming):
                return jsonify({"status": "error", "message": "Blank data cannot overwrite an existing programme."}), 422
            if not force_overwrite and get_revision(incoming) != current_revision:
                return jsonify({"status": "conflict", "message": "Data has a newer version. Reload before saving again.", "serverRevision": current_revision}), 409
            if force_overwrite:
                incoming["id"] = current.get("id", incoming["id"])
            incoming["schemaVersion"] = SCHEMA_VERSION
            incoming["revision"] = current_revision + 1
            incoming["lastModified"] = now_ms()
            write_json_atomic(DATA_FILE, incoming)
        return jsonify({"status": "success", "revision": incoming["revision"], "lastModified": incoming["lastModified"]})
    except Exception as exc:
        print(f"[Save failed] {exc}")
        return jsonify({"status": "error", "message": "Unable to write data.json."}), 500

@app.route("/api/status", methods=["GET"])
def status():
    initialize_workspace()
    data = read_data_file() or {}
    return jsonify({
        "status": "success",
        "appVersion": APP_VERSION,
        "schemaVersion": SCHEMA_VERSION,
        "workingFile": str(DATA_FILE),
        "workingFileName": DATA_FILE.name,
        "dataRevision": get_revision(data),
        "lastModified": data.get("lastModified", 0),
        "lastBackupAt": max((item["modifiedAt"] for item in list_backups()), default=0),
        "nextBackupAt": next_backup_at or (now_ms() + BACKUP_INTERVAL_SECONDS * 1000),
        "nextBackupSlot": get_next_backup_slot(),
        "backupCount": len(list_backups()),
    })


@app.route("/api/backups", methods=["GET"])
def backups():
    initialize_workspace()
    return jsonify({"status": "success", "backups": list_backups()})


@app.route("/api/backups/<int:slot>/restore", methods=["POST"])
def restore(slot):
    try:
        initialize_workspace()
        restored = restore_backup(slot)
        return jsonify({"status": "success", "data": restored, "revision": restored["revision"], "message": f"Restored backup_{slot:02d}.json"})
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception as exc:
        print(f"[Restore failed] {exc}")
        return jsonify({"status": "error", "message": "Unable to restore selected backup."}), 500


@app.route("/ping", methods=["GET", "POST"])
def ping():
    global last_heartbeat_time, WAIT_FIRST_CONNECT
    last_heartbeat_time = time.time()
    WAIT_FIRST_CONNECT = False
    return "ok"


@app.route("/closeall", methods=["GET", "POST"])
def close_all():
    clean_and_exit()
    return "exit"

if __name__ == "__main__":
    try:
        if not acquire_system_lock():
            holder_info = read_lock_holder_info_with_retry()
            action = show_lock_conflict_dialog(holder_info)
            if action == "remote_save_and_exit":
                release_system_lock()
                threading.Thread(target=lambda: os._exit(0), daemon=True).start()
                sys.exit(0)
            os._exit(0)
        else:
            lock_holder = prompt_for_lock_holder()
            current_user = lock_holder.get("user") or ""
            current_status = lock_holder.get("status") or "Audio Sync"
            if not current_user:
                # 未強制輸入即自動離開,不進入主程式
                release_system_lock()
                threading.Thread(target=lambda: os._exit(0), daemon=True).start()
                sys.exit(0)
            lock_file_handle.seek(0)
            lock_file_handle.write(f"{os.getpid()}|{current_user}|{current_status}")
            lock_file_handle.flush()
            os.fsync(lock_file_handle.fileno())
            write_lock_holder_info(current_user, current_status)
            lock_holder_info["user"] = current_user
            lock_holder_info["status"] = current_status
            lock_holder_info["pid"] = os.getpid()
        initialize_workspace()
        create_cyclic_backup(reason="startup")
        
        # 使用隨機 Port
        CURRENT_PORT = get_random_port()
        
        threading.Thread(target=heartbeat_monitor, daemon=True).start()
        threading.Thread(target=backup_scheduler, daemon=True).start()
        
        url = f"http://{FLASK_HOST}:{CURRENT_PORT}"
        # 強制使用現代瀏覽器開啟
        launch_modern_browser(url)
        
        app.run(host=FLASK_HOST, port=CURRENT_PORT, debug=False, use_reloader=False)
    finally:
        release_system_lock()