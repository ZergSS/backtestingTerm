"""Portable, bounded ZIPs: managed UTF-8 files only, no executable install hooks."""
from io import BytesIO
from pathlib import PurePosixPath
import stat
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED, ZIP_STORED, BadZipFile
from fastapi import HTTPException

try:
    from . import python_project_files as files
except ImportError:
    import python_project_files as files

MAX_ARCHIVE = 8 * 1024 * 1024
MAX_ENTRIES = 500
WINDOWS_DEVICES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                   *(f"lpt{i}" for i in range(1, 10))}


def portable(path):
    parts = files.parts(path)
    for part in parts:
        if (part.startswith(".") and part not in {".python-version", ".gitignore"}
                or part.endswith((".", " ")) or part.split(".")[0].lower() in WINDOWS_DEVICES
                or part.lower() in {"credentials.json", "secrets.json", "secrets.toml"}):
            raise ValueError("Unsupported archive path: " + path)
    if not files.text_file(parts[-1]) or any(p in files.SPECIAL for p in parts[:-1]):
        raise ValueError("Unsupported archive file: " + path)
    return parts


def size_limit(path):
    return 1024 * 1024 if path == "uv.lock" else files.MAX_BYTES


def check_content(path, raw):
    if len(raw) > size_limit(path) or b"\x00" in raw:
        raise ValueError("Binary or oversized archive file: " + path)
    raw.decode("utf-8")


def unpack(raw):
    if not raw or len(raw) > MAX_ARCHIVE:
        raise ValueError("ZIP must be at most 8 MiB")
    try:
        with ZipFile(BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES:
                raise ValueError("Too many archive entries")
            result, seen, total = {}, {}, 0
            for entry in entries:
                path = entry.filename
                if (entry.orig_filename != path or entry.flag_bits & 1
                        or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)):
                    raise ValueError("Invalid or encrypted archive entry")
                kind = stat.S_IFMT(entry.external_attr >> 16)
                if kind not in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG):
                    raise ValueError("Archive links and special files are forbidden")
                if entry.is_dir():
                    # Directory records are unnecessary; still validate path and size.
                    parts = files.parts(path.rstrip("/"))
                    if any(p.startswith(".") or p.endswith((".", " ")) or
                           p.split(".")[0].lower() in WINDOWS_DEVICES for p in parts) or entry.file_size:
                        raise ValueError("Invalid archive directory")
                    continue
                parts = portable(path)
                for i in range(1, len(parts)+1):
                    prefix = "/".join(parts[:i])
                    key = prefix.casefold()
                    if key in seen and seen[key] != (prefix, i == len(parts)):
                        raise ValueError("Conflicting archive paths")
                    seen[key] = (prefix, i == len(parts))
                if path in result:
                    raise ValueError("Duplicate archive file")
                total += entry.file_size
                if total > MAX_ARCHIVE or entry.file_size > size_limit(path):
                    raise ValueError("Expanded archive exceeds size limit")
                with archive.open(entry) as stream:
                    content = stream.read(size_limit(path)+1)
                check_content(path, content)
                result[path] = content
            if not {"pyproject.toml", "uv.lock"} <= result.keys():
                raise ValueError("ZIP must contain pyproject.toml and uv.lock at its root")
            return result
    except (BadZipFile, RuntimeError, NotImplementedError, UnicodeError, OSError) as exc:
        raise ValueError("Invalid or unsupported ZIP") from exc


def pack(root):
    listing = files.tree(root)
    if listing["truncated"]:
        raise ValueError("Project file tree exceeds archive limits")
    result = {}
    total = 0
    for entry in listing["entries"]:
        path = entry["path"]
        if entry["kind"] != "file" or path.startswith(".vscode/"):
            continue
        # Reject nonportable managed names rather than silently dropping code.
        parts = portable(path)
        with files.directory(root, parts[:-1]) as fd:
            raw = files.read_raw(fd, parts[-1], limit=size_limit(path))
        check_content(path, raw)
        total += len(raw)
        if total > MAX_ARCHIVE or len(result) >= MAX_ENTRIES:
            raise ValueError("Project exceeds archive limits")
        result[path] = raw
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for path, raw in sorted(result.items()):
            info = ZipInfo(path)
            info.compress_type = ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, raw)
    raw = output.getvalue()
    unpack(raw)
    return raw


async def read_body(request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/zip":
        raise HTTPException(415, "Expected application/zip")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_ARCHIVE:
            raise HTTPException(413, "ZIP must be at most 8 MiB")
        data.extend(chunk)
    return bytes(data)
