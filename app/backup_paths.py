"""备份与恢复共用的本地文件路径。"""
import os
from pathlib import Path


def storage_path(path: Path) -> Path:
    path = path.resolve()
    value = str(path)
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return path
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)
