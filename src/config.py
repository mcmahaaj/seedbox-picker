
import socket
import json
import hmac
import hashlib
import ipaddress
import secrets
import os
import posixpath
import shutil
import stat
import sys
import threading
import time
import uuid
import getpass
import io
import zipfile
import subprocess
import tempfile
import base64
import urllib.parse
import urllib.request
import urllib.error

import calendar
import ftplib
import ssl

from flask import Flask, jsonify, request, Response, abort

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
DEFAULT_UPDATE_SOURCE = "github:mcmahaaj/seedbox-picker"
KEYRING_SERVICE = "seedbox-picker"

# --------------------------------------------------------------------------
# Config and password
# --------------------------------------------------------------------------


def load_config():
    if not os.path.exists(CONFIG_PATH):
        sys.exit(
            f"config.json not found next to this script ({CONFIG_PATH}).\n"
            "Copy config.example.json to config.json and fill it in."
        )
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    s = cfg["seedbox"]
    s["remote_root"] = posixpath.normpath(s.get("remote_root") or "/") or "/"
    cfg.setdefault("listen_host", "0.0.0.0")
    cfg.setdefault("listen_port", 8765)
    cfg.setdefault("access_pin", "")
    cfg.setdefault("plex", {})
    s.setdefault("downloads_dir", s["remote_root"])
    s.setdefault("watch_dir", "")
    cfg.setdefault("rutorrent", {})
    cfg.setdefault("prowlarr", {})
    cfg.setdefault("update_source", DEFAULT_UPDATE_SOURCE)
    s.setdefault("home", "/home/user")
    s.setdefault("seedbox_base", "")
    if not cfg.get("libraries"):
        sys.exit("config.json needs at least one entry under \"libraries\".")
    if not s["seedbox_base"]:  # the folder that holds the per-library download folders, if they're set
        dirs = [l.get("seedbox_dir") for l in cfg["libraries"].values() if l.get("seedbox_dir")]
        if dirs:
            s["seedbox_base"] = posixpath.dirname(dirs[0].rstrip("/")) or "/"
    for name, lib in cfg["libraries"].items():
        if "path" in lib and "paths" not in lib:
            lib["paths"] = [lib["path"]]
        if not lib.get("paths"):
            sys.exit(f"Library {name!r} in config.json has no folders listed under \"paths\".")
        for p in lib["paths"]:
            if not os.path.isdir(p):
                print(f"WARNING: {name} folder not found right now (drive missing?): {p}")
    return cfg


def get_password(cfg, reset=False, account=None, label="Seedbox"):
    """Password is kept in Windows Credential Manager (via keyring), never in config."""
    if account is None:
        account = f"{cfg['seedbox']['username']}@{cfg['seedbox']['host']}"
    try:
        import keyring
    except ImportError:
        keyring = None
    if keyring and not reset:
        pw = keyring.get_password(KEYRING_SERVICE, account)
        if pw:
            return pw
    if is_hidden():
        print(f"No saved {label} password; run start.bat once to enter it.")
        sys.exit(1)
    pw = getpass.getpass(f"{label} password for {account} (input hidden): ")
    if keyring:
        keyring.set_password(KEYRING_SERVICE, account, pw)
        print("Saved in Windows Credential Manager. Run with --reset-password to change it.")
    return pw


CFG = None
PASSWORD = None
RUTORRENT_PASSWORD = None

