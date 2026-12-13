# --------------------------------------------------------------------------
# Running in the background (Windows): hidden, starts with Windows, restarts itself
# --------------------------------------------------------------------------

LOG_PATH = os.path.join(APP_DIR, "app.log")
IS_WINDOWS = os.name == "nt"


def is_hidden():
    return "--background" in sys.argv


def pythonw_path():
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def startup_vbs_path():
    return os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup",
                        "Seedbox Picker.vbs")


def install_autostart():
    """Start hidden with Windows (a small script in your Startup folder)."""
    vbs = ('Set sh = CreateObject("WScript.Shell")\r\n'
           f'sh.CurrentDirectory = "{APP_DIR}"\r\n'
           f'sh.Run """{pythonw_path()}"" ""{os.path.join(APP_DIR, "seedbox_picker.py")}"" --background", 0, False\r\n')
    path = startup_vbs_path()
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
    if old != vbs:
        with open(path, "w", encoding="utf-8") as f:
            f.write(vbs)
    return path


def launch_background():
    import subprocess
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([pythonw_path(), os.path.join(APP_DIR, "seedbox_picker.py"), "--background"],
                     cwd=APP_DIR, creationflags=flags, close_fds=True)


def port_in_use(port):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def install_requirements():
    import subprocess
    try:
        subprocess.run([sys.executable if not sys.executable.lower().endswith("pythonw.exe")
                        else os.path.join(os.path.dirname(sys.executable), "python.exe"),
                        "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r",
                        os.path.join(APP_DIR, "requirements.txt")],
                       cwd=APP_DIR, timeout=600, creationflags=0x08000000 if IS_WINDOWS else 0)
    except Exception as ex:
        print(f"pip install failed: {ex}")


def restart_self():
    """After an update: install any new requirements, then start the new version."""
    if is_hidden():
        install_requirements()
        launch_background()
        os._exit(0)
    os._exit(RESTART_CODE)  # start.bat's loop restarts the console version


def startup_update():
    info_ = check_update()
    if info_.get("available"):
        print(f"Update found ({info_['current']} -> {info_['latest']}). Installing...")
        try:
            _, fetch = update_latest()
            apply_update(fetch())
            print("Updated. Restarting...")
            restart_self()
        except SystemExit:
            raise
        except Exception as ex:
            print(f"Update failed, carrying on with the current version: {ex}")
    elif info_.get("error"):
        print(f"Couldn't check for updates ({info_['error']}). Carrying on.")


