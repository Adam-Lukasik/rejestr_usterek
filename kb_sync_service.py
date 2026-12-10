"""kb_sync_service.py — trzystronna synchronizacja plikow Bazy wiedzy przez API serwera."""
import hashlib
import json
import os
import re
import shutil
import tempfile
from datetime import datetime as _dt

import requests

CHUNK = 1 << 20
STATE_FILENAME = ".kb_server_sync_state.json"
IGNORED_NAMES = {"thumbs.db", "desktop.ini", ".ds_store"}
PS_RE = re.compile(r"PS\d{4,}", re.I)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _skip_file(name):
    low = (name or "").lower()
    return (not low or low in IGNORED_NAMES or low.startswith("~$")
            or ".ruupload-" in low)


def scan_kb(kb_dir, cache=None):
    """Manifest plikow: rel -> {size,mtime,sha256}; cache przyspiesza niezmienione pliki."""
    out = {}
    cache = cache or {}
    if not os.path.isdir(kb_dir):
        return out
    for root, _dirs, files in os.walk(kb_dir):
        for name in files:
            if _skip_file(name):
                continue
            full = os.path.join(root, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = os.path.relpath(full, kb_dir).replace(os.sep, "/")
            old = cache.get(rel) or {}
            if old.get("size") == st.st_size and abs((old.get("mtime") or 0) - st.st_mtime) < 0.000001 and old.get("sha256"):
                digest = old["sha256"]
            else:
                try:
                    digest = sha256_file(full)
                except OSError:
                    continue
            out[rel] = {"size": st.st_size, "mtime": st.st_mtime, "sha256": digest}
    return out


def safe_rel_path(raw):
    rel = str(raw or "").replace("\\", "/").strip().lstrip("/")
    parts = [p for p in rel.split("/") if p]
    if not parts or len(parts) != len(rel.split("/")):
        return None
    if any(p in (".", "..") or "\x00" in p for p in parts):
        return None
    if ":" in rel or _skip_file(parts[-1]):
        return None
    return "/".join(parts)


def kb_join(kb_dir, rel):
    root = os.path.realpath(kb_dir)
    full = os.path.realpath(os.path.join(root, *rel.split("/")))
    if full != root and not full.startswith(root + os.sep):
        return None
    return full


def plan_sync(base, local, remote):
    """Plan trojstronny. Zmiana jednej strony propaguje; zmiana obu = konflikt."""
    actions, conflicts, unchanged = [], {}, 0
    for rel in sorted(set(base) | set(local) | set(remote)):
        b, l, r = base.get(rel), local.get(rel), remote.get(rel)
        bs = b.get("sha256") if b else None
        ls = l.get("sha256") if l else None
        rs = r.get("sha256") if r else None
        if ls == rs:
            unchanged += 1
            continue
        if ls == bs:
            actions.append({"action": "remove_local" if rs is None else "download", "path": rel})
        elif rs == bs:
            actions.append({"action": "delete_remote" if ls is None else "upload", "path": rel})
        else:
            if ls is None:
                kind = "local_delete_remote_edit"
            elif rs is None:
                kind = "remote_delete_local_edit"
            else:
                kind = "edit_edit"
            conflicts[rel] = {"type": kind,
                              "local": l or {}, "remote": r or {}, "base": b or {}}
    order = {"upload": 0, "download": 1, "delete_remote": 2, "remove_local": 3}
    actions.sort(key=lambda a: (order.get(a["action"], 9), a["path"]))
    return actions, conflicts, unchanged


def affected_scope(paths):
    ps, components = set(), False
    for rel in paths:
        first = rel.split("/", 1)[0]
        if first.lower() == "komponenty":
            components = True
        m = PS_RE.search(first)
        if m:
            ps.add(m.group(0).upper())
    return sorted(ps), components


class HubClient:
    def __init__(self, base, token):
        self.base = base.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Authorization": "Bearer " + token})

    def req(self, method, path, timeout=(10, 120), **kw):
        r = self.session.request(method, self.base + path, timeout=timeout, **kw)
        if r.status_code >= 400:
            msg = r.text[:300]
            raise RuntimeError("HTTP %s %s: %s" % (r.status_code, path, msg))
        return r

    def manifest(self):
        return self.req("GET", "/api/kb/hub/manifest").json()

    def upload(self, rel, full, meta):
        headers = {
            "Content-Type": "application/octet-stream",
            "X-KB-SHA256": meta.get("sha256") or "",
            "X-KB-Size": str(meta.get("size") or 0),
            "X-KB-MTIME": str(meta.get("mtime") or 0),
        }
        with open(full, "rb") as f:
            r = self.req("PUT", "/api/kb/hub/file", params={"path": rel}, data=f,
                         headers=headers, timeout=(10, 1800))
        return r.json()

    def download(self, rel, dest, expected=None):
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".ruupload-", dir=os.path.dirname(dest))
        size = 0
        h = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as out:
                with self.req("GET", "/api/kb/hub/file", params={"path": rel},
                              stream=True, timeout=(10, 1800)) as r:
                    for chunk in r.iter_content(CHUNK):
                        if not chunk:
                            continue
                        out.write(chunk)
                        h.update(chunk)
                        size += len(chunk)
            if expected:
                if expected.get("sha256") and h.hexdigest() != expected["sha256"]:
                    raise IOError("niezgodna suma kontrolna po pobraniu")
                if expected.get("size") is not None and size != int(expected.get("size")):
                    raise IOError("niezgodny rozmiar po pobraniu")
            os.replace(tmp, dest)
            if expected and expected.get("mtime"):
                os.utime(dest, (float(expected["mtime"]), float(expected["mtime"])))
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        return {"size": size, "sha256": h.hexdigest()}

    def delete(self, rel):
        return self.req("DELETE", "/api/kb/hub/file", params={"path": rel}).json()

    def process(self, ps_list, components=False):
        return self.req("POST", "/api/kb/hub/process",
                        json={"ps": list(ps_list), "components": bool(components)}).json()


def login(base, username, password):
    r = requests.post(base.rstrip("/") + "/api/auth/login",
                      json={"username": username, "password": password}, timeout=20)
    if r.status_code >= 400:
        raise RuntimeError("Logowanie do serwera synchronizacji nie powiodło się: HTTP %s" % r.status_code)
    data = r.json()
    if not data.get("token"):
        raise RuntimeError("Logowanie do serwera synchronizacji nie powiodło się")
    return data["token"]


def trash_path(data_dir, rel, batch):
    root = os.path.join(data_dir, ".kb_removed", batch)
    full = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    return full

def sync_with_server(base_url, username, password, kb_dir, data_dir, process=True, progress=None, token=None):
    """Synchronizuje drzewo plikow z hubem. Zwraca liczniki, konflikty i bledy."""
    base_url = base_url.rstrip("/")
    if not os.path.isdir(kb_dir):
        raise RuntimeError("Brak katalogu Bazy wiedzy: " + kb_dir)
    os.makedirs(data_dir, exist_ok=True)
    state_path = os.path.join(data_dir, STATE_FILENAME)
    state = load_json(state_path, {})
    baseline = dict((state.get("files") or {}))

    local = scan_kb(kb_dir, cache=baseline)
    hub = HubClient(base_url, token or login(base_url, username, password))
    remote_manifest = hub.manifest()
    remote = dict(remote_manifest.get("files") or {})
    actions, conflicts, unchanged = plan_sync(baseline, local, remote)

    new_base = {}
    for rel in sorted(set(baseline) | set(local) | set(remote)):
        l, r = local.get(rel), remote.get(rel)
        if l and r and l.get("sha256") == r.get("sha256"):
            new_base[rel] = dict(l)
        elif not l and not r:
            pass
        elif baseline.get(rel):
            new_base[rel] = dict(baseline[rel])

    rep = {"status": "ok", "uploaded": 0, "downloaded": 0, "deleted_remote": 0,
           "removed_local": 0, "unchanged": unchanged, "bytes_up": 0, "bytes_down": 0,
           "conflicts": conflicts, "errors": [], "files_local": len(local), "files_remote": len(remote)}
    batch = _dt.now().strftime("%Y%m%d_%H%M%S")
    changed_paths = []
    pulled_paths = []

    for item in actions:
        rel = item["path"]
        action = item["action"]
        l, r = local.get(rel), remote.get(rel)
        full = kb_join(kb_dir, rel)
        try:
            if action == "upload":
                if not l or not full or not os.path.isfile(full):
                    raise IOError("plik lokalny zniknął")
                hub.upload(rel, full, l)
                rep["uploaded"] += 1
                rep["bytes_up"] += int(l.get("size") or 0)
                new_base[rel] = dict(l)
                changed_paths.append(rel)
            elif action == "download":
                if not r or not full:
                    raise IOError("brak pliku zdalnego")
                got = hub.download(rel, full, expected=r)
                rep["downloaded"] += 1
                rep["bytes_down"] += int(got.get("size") or 0)
                new_base[rel] = dict(r)
                changed_paths.append(rel)
                pulled_paths.append(rel)
            elif action == "delete_remote":
                hub.delete(rel)
                rep["deleted_remote"] += 1
                new_base.pop(rel, None)
                changed_paths.append(rel)
            elif action == "remove_local":
                if full and os.path.exists(full):
                    shutil.move(full, trash_path(data_dir, rel, batch))
                rep["removed_local"] += 1
                new_base.pop(rel, None)
                changed_paths.append(rel)
                pulled_paths.append(rel)
        except Exception as e:
            rep["errors"].append({"path": rel, "action": action, "error": str(e)[:500]})
        if progress:
            progress(action, rel, rep)

    ps, components = affected_scope(changed_paths)
    pulled_ps, pulled_components = affected_scope(pulled_paths)
    rep["affected_ps"] = ps
    rep["components"] = components
    rep["pulled_ps"] = pulled_ps
    rep["pulled_components"] = pulled_components

    state = {"version": 1, "updated": _dt.now().isoformat(timespec="seconds"), "files": new_base}
    save_json(state_path, state)

    if process and changed_paths and not rep["errors"]:
        try:
            rep["server_processing"] = hub.process(ps, components)
        except Exception as e:
            rep["errors"].append({"path": "", "action": "process_remote", "error": str(e)[:500]})
    if rep["errors"]:
        rep["status"] = "partial"
    return rep
