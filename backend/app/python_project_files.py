"""Bounded UTF-8 project file API; all paths are relative to one project."""
from contextlib import contextmanager
import ctypes
import errno
import hashlib
import os
from pathlib import PurePosixPath
import re
import stat
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

MAX_BYTES = 256 * 1024
MAX_ENTRIES = 1500
MAX_DEPTH = 12
TEXT_SUFFIXES = {".py", ".pyi", ".toml", ".md", ".txt", ".json", ".yaml", ".yml", ".ini", ".cfg", ".csv", ".rst", ".sql", ".ipynb"}
SPECIAL = {".gitignore", ".python-version", "uv.lock"}
PROTECTED = {"pyproject.toml", "uv.lock", ".python-version"}
READ_ONLY = {"uv.lock", ".python-version"}
IGNORED = {"__pycache__", "node_modules", "dist", "build", ".venv", ".git", ".manager"}
PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,119}")


class FileWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(max_length=512)
    content: str = Field(max_length=MAX_BYTES)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class FileAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["create", "mkdir", "rename", "delete"]
    path: str = Field(max_length=512)
    target: str | None = Field(default=None, max_length=512)
    revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def allowed_part(name):
    return name not in IGNORED and (name in SPECIAL or name == ".vscode" or bool(PART.fullmatch(name)))


def parts(path):
    if not path or len(path) > 512 or "\\" in path:
        raise HTTPException(422, "Invalid project path")
    result = path.split("/")
    if len(result) > MAX_DEPTH or any(not allowed_part(p) for p in result):
        raise HTTPException(422, "Invalid or hidden project path")
    return result


def text_file(name):
    return name in SPECIAL or PurePosixPath(name).suffix.lower() in TEXT_SUFFIXES


def check_text(name):
    if not text_file(name):
        raise HTTPException(422, "Only supported UTF-8 text files can be edited")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def directory(root, components=()):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in components:
            nxt = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        yield fd
    finally:
        os.close(fd)


def info(fd, name):
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def read_raw(fd, name, *, limit=MAX_BYTES):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
            raise HTTPException(422, "Not a regular text file or file exceeds size limit")
        raw = stream.read(limit + 1)
    if len(raw) > limit or b"\x00" in raw:
        raise HTTPException(422, "Binary or oversized file")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(422, "File is not UTF-8") from exc
    return raw


def result(path, raw):
    return {"path": path, "content": raw.decode("utf-8"), "revision": digest(raw),
            "read_only": path in READ_ONLY}


def read_file(root, path):
    components = parts(path)
    check_text(components[-1])
    with directory(root, components[:-1]) as fd:
        return result(path, read_raw(fd, components[-1]))


def verify(fd, name, revision):
    if revision is None or digest(read_raw(fd, name)) != revision:
        raise HTTPException(409, "File changed on disk; reload before saving or modifying")


def save_file(root, body):
    components = parts(body.path)
    name = components[-1]
    check_text(name)
    if body.path in READ_ONLY:
        raise HTTPException(422, "Managed file is read-only")
    raw = body.content.encode("utf-8")
    if len(raw) > MAX_BYTES or b"\x00" in raw:
        raise HTTPException(422, "File exceeds 256 KiB or contains binary data")
    with directory(root, components[:-1]) as fd:
        verify(fd, name, body.revision)
        temp = ".zergs-save-" + uuid4().hex
        try:
            mode = stat.S_IMODE(info(fd, name).st_mode) & 0o777
            with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                  0o600, dir_fd=fd), "wb") as stream:
                os.fchmod(stream.fileno(), mode)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            # Recheck just before atomic replacement; VS Code does not share our API lock.
            verify(fd, name, body.revision)
            os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            try:
                os.unlink(temp, dir_fd=fd)
            except FileNotFoundError:
                pass
    return result(body.path, raw)


def tree(root):
    entries = []
    truncated = False

    def scan(fd, prefix, depth):
        nonlocal truncated
        if depth > MAX_DEPTH:
            truncated = True
            return
        with os.scandir(fd) as children:
            candidates = sorted((entry.name for entry in children if allowed_part(entry.name)))
        for name in candidates:
            if len(entries) >= MAX_ENTRIES:
                truncated = True
                return
            path = prefix + name
            if len(path) > 512:
                truncated = True
                continue
            try:
                st = info(fd, name)
                if stat.S_ISDIR(st.st_mode):
                    entries.append({"path": path, "kind": "directory", "read_only": False})
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        scan(child, path + "/", depth + 1)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and text_file(name):
                    entries.append({"path": path, "kind": "file", "read_only": path in READ_ONLY or st.st_size > MAX_BYTES,
                                    "size": st.st_size})
            except OSError:
                continue
    with directory(root) as fd:
        scan(fd, "", 1)
    return {"entries": entries, "truncated": truncated}


def rename_no_replace(source_fd, source, dest_fd, dest):
    # This service runs on Linux (also Docker Desktop/WSL2). RENAME_NOREPLACE
    # closes the check/rename race without silently overwriting a destination.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOSYS, "Atomic no-replace rename unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(source_fd, os.fsencode(source), dest_fd, os.fsencode(dest), 1) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def modify(root, body):
    components = parts(body.path)
    name = components[-1]
    if body.path in PROTECTED:
        raise HTTPException(422, "Managed file cannot be created, moved or removed here")
    if (body.action == "rename") != (body.target is not None):
        raise HTTPException(422, "Rename requires a destination")
    with directory(root, components[:-1]) as fd:
        if body.action == "mkdir":
            os.mkdir(name, dir_fd=fd)
        elif body.action == "create":
            check_text(name)
            os.close(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=fd))
        else:
            st = info(fd, name)
            is_dir = stat.S_ISDIR(st.st_mode)
            if not is_dir:
                check_text(name)
                verify(fd, name, body.revision)
            if body.action == "delete":
                if is_dir:
                    os.rmdir(name, dir_fd=fd)  # intentionally non-recursive
                else:
                    os.unlink(name, dir_fd=fd)
            else:
                target = parts(body.target)
                if body.target in PROTECTED:
                    raise HTTPException(422, "Managed file cannot be replaced")
                if not is_dir:
                    check_text(target[-1])
                with directory(root, target[:-1]) as dest:
                    try:
                        info(dest, target[-1])
                    except FileNotFoundError:
                        pass
                    else:
                        raise HTTPException(409, "Destination already exists")
                    rename_no_replace(fd, name, dest, target[-1])
    return {"ok": True}
