# --------------------------------------------------------------------------
# Seedbox connection (read-only: list folders and download files)
# Supports "ftps" (FTP over explicit TLS, the most common seedbox option)
# and "sftp".
# --------------------------------------------------------------------------


class _ReusingFTP_TLS(ftplib.FTP_TLS):
    """Many seedbox FTP servers require the data connection to reuse the
    control connection's TLS session. Python's ftplib doesn't do that by default."""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


class FTPSRemote:
    def __init__(self):
        s = CFG["seedbox"]
        ctx = ssl.create_default_context()
        if s.get("allow_untrusted_certificate"):
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        plain = (s.get("protocol") or "").lower() == "ftp"
        self.ftp = ftplib.FTP(timeout=60) if plain else _ReusingFTP_TLS(context=ctx, timeout=60)
        self.ftp.connect(s["host"], int(s.get("port") or 21))
        self.ftp.login(s["username"], PASSWORD)
        if not plain:
            self.ftp.prot_p()
        self._mlsd = True

    def list(self, path):
        out = []
        if self._mlsd:
            try:
                for name, facts in self.ftp.mlsd(path, facts=["type", "size", "modify"]):
                    t = facts.get("type", "")
                    if t in ("cdir", "pdir") or name in (".", ".."):
                        continue
                    mtime = None
                    if facts.get("modify"):
                        try:
                            mtime = calendar.timegm(time.strptime(facts["modify"][:14], "%Y%m%d%H%M%S"))
                        except ValueError:
                            pass
                    out.append(dict(name=name, path=posixpath.join(path, name), dir=(t == "dir"),
                                    size=int(facts.get("size") or 0), mtime=mtime))
                return out
            except ftplib.error_perm as ex:
                if not str(ex).startswith("500"):
                    raise
                self._mlsd = False
        # Fallback: parse a Unix-style LIST
        lines = []
        self.ftp.retrlines("LIST -a " + path, lines.append)
        for line in lines:
            parts = line.split(None, 8)
            if len(parts) < 9 or parts[8] in (".", ".."):
                continue
            out.append(dict(name=parts[8], path=posixpath.join(path, parts[8]), dir=line.startswith("d"),
                            size=int(parts[4]) if parts[4].isdigit() else 0, mtime=None))
        return out

    def download(self, remote, local, callback):
        done = [0]
        with open(local, "wb") as f:
            def write(chunk):
                f.write(chunk)
                done[0] += len(chunk)
                callback(done[0])
            self.ftp.retrbinary("RETR " + remote, write, blocksize=1024 * 1024)

    def upload(self, data, remote):
        self.ftp.storbinary("STOR " + remote, io.BytesIO(data))

    def close(self):
        try:
            self.ftp.quit()
        except Exception:
            try:
                self.ftp.close()
            except Exception:
                pass


class SFTPRemote:
    def __init__(self):
        import paramiko
        s = CFG["seedbox"]
        sock = socket.create_connection((s["host"], int(s.get("port") or 22)), timeout=30)
        sock.settimeout(120)  # a dead connection must fail, not hang forever
        self.t = paramiko.Transport(sock)
        self.t.set_keepalive(30)
        self.t.connect(username=s["username"], password=PASSWORD)
        self.sftp = paramiko.SFTPClient.from_transport(self.t)
        self.sftp.get_channel().settimeout(120)

    def list(self, path):
        return [dict(name=e.filename, path=posixpath.join(path, e.filename), dir=stat.S_ISDIR(e.st_mode),
                     size=e.st_size or 0, mtime=e.st_mtime)
                for e in self.sftp.listdir_attr(path) if e.filename not in (".", "..")]

    def download(self, remote, local, callback):
        self.sftp.get(remote, local, callback=lambda d, _t: callback(d))

    def upload(self, data, remote):
        self.sftp.putfo(io.BytesIO(data), remote)

    def close(self):
        self.t.close()


def connect():
    proto = CFG["seedbox"].get("protocol", "ftps").lower()
    return SFTPRemote() if proto == "sftp" else FTPSRemote()


def safe_remote(path):
    """Resolve a remote path and make sure it stays inside remote_root."""
    root = CFG["seedbox"]["remote_root"]
    path = path or root
    if not path.startswith("/"):
        path = posixpath.join(root, path)
    p = posixpath.normpath(path)
    if p != root and not p.startswith(root.rstrip("/") + "/"):
        abort(400, "Path is outside the seedbox folder set in config.json")
    return p


def safe_local_name(name):
    bad = '<>:"/\\|?*'
    cleaned = "".join("_" if c in bad or ord(c) < 32 else c for c in name).strip().rstrip(".")
    if cleaned in ("", ".", ".."):
        abort(400, f"Unsafe name: {name!r}")
    return cleaned


def info(remote, path):
    """Look up one item by listing its parent folder."""
    parent, name = posixpath.split(path)
    for e in remote.list(parent):
        if e["name"] == name:
            return e
    raise FileNotFoundError(f"Not found on seedbox: {path}")


def walk_size(remote, entry):
    if not entry["dir"]:
        return entry["size"]
    return sum(walk_size(remote, e) for e in remote.list(entry["path"]))


