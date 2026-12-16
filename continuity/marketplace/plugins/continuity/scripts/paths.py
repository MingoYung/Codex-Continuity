"""Normalize real Windows drive and UNC paths from both Python and Codex's Rust core."""
import ntpath
import os
from pathlib import Path


def path_key(value):
    resolved = os.path.realpath(os.fspath(value))
    if os.name == "nt":
        prefix = "\\\\?\\"
        if resolved[:8].casefold() == (prefix + "UNC\\").casefold():
            resolved = "\\\\" + resolved[8:]
        elif resolved.startswith(prefix) and ntpath.splitdrive(resolved[4:])[0].endswith(":"):
            resolved = resolved[4:]
    return os.path.normcase(resolved)


def _absolute(value, base):
    if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\0"):
        raise ValueError("执行路径需要为单行有效路径")
    path = Path(value)
    if path.anchor and not path.is_absolute():
        raise ValueError("请使用完整绝对路径或相对路径")
    return os.path.normpath(os.path.join(base, value))


def execution_paths(cwd, note, previous):
    """Keep the thread root distinct from the directory used to run a program."""
    supplied = note.get("workdir")
    here = os.getcwd()
    if supplied is not None:
        workdir = _absolute(supplied, cwd)
    elif path_key(here) != path_key(cwd) and Path(path_key(here)).is_relative_to(path_key(cwd)):
        workdir = here
    else:
        workdir = previous.get("workdir", cwd)
    result = {"workdir": workdir}
    for key in ("entry_files", "output_dirs"):
        values = note.get(key, previous.get(key, []))
        if not isinstance(values, list):
            raise ValueError(f"{key} 需要路径列表")
        result[key] = list(dict.fromkeys(_absolute(value, workdir) for value in values))
    return result


def location_signature(cwd, locations):
    """A recreated directory at the same path is not the original workspace."""
    roots = [cwd, locations["workdir"], *locations["output_dirs"]]
    directories = {}
    for path in roots:
        if not Path(path).is_dir():
            raise ValueError(f"原目录不可用，请核对路径 {path}")
        stat = os.stat(path)
        directories[path_key(path)] = [stat.st_dev, stat.st_ino]
    files = []
    for path in locations["entry_files"]:
        if not Path(path).is_file():
            raise ValueError(f"原执行文件不可用，请核对路径 {path}")
        files.append(path_key(path))
    return {"directories": directories, "files": files}
