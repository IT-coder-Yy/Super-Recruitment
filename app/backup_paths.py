"""上传、清除和备份恢复共用的本地文件路径。"""
import os
from pathlib import Path


def storage_path(path: Path) -> Path:
    return extended_path(path.resolve())


def extended_path(path: Path) -> Path:
    value = str(path)
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return path
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def usable_path(path: Path) -> Path:
    """短路径保留普通写法，避免 Windows 长路径前缀中的问号被当成 URL 参数。"""
    return extended_path(path) if os.name == "nt" and len(str(path).encode("utf-16-le")) >= 2 * 260 else path


def path_key(path: Path) -> str:
    return os.path.normcase(str(storage_path(path)))


def file_identity(path: Path, *, allow_unreadable=False) -> str:
    """硬链接使用同一标识。登记引用时，暂时不可读的文件仍按规范路径保护。"""
    try:
        info = path.stat()
    except OSError as exc:
        if not allow_unreadable and not isinstance(exc, FileNotFoundError):
            raise
    else:
        if info.st_ino:
            return f"{info.st_dev}:{info.st_ino}"
    return path_key(path)
