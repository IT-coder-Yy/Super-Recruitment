"""将迁移备份恢复到全新目录，永不覆盖运行中的数据库。"""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.backup_paths import extended_path, file_identity, path_key, storage_path, usable_path


def restore(backup: Path, destination: Path) -> Path:
    destination = destination.resolve()
    output = storage_path(destination)
    if output.exists():
        raise FileExistsError(destination)
    # 在同一磁盘上完成校验和复制，成功后再整体改名，失败可直接重试。
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent, prefix=".restore-") as temp:
        restored = _restore_into(storage_path(backup), Path(temp), destination)
        Path(temp).rename(output)
    return usable_path(destination / restored.name)


def _restore_into(backup: Path, destination: Path, final_dir: Path) -> Path:
    manifest = json.loads(backup.with_suffix(".json").read_text(encoding="utf-8"))
    if hashlib.sha256(backup.read_bytes()).hexdigest() != manifest["sha256"]:
        raise ValueError("数据库备份哈希不匹配")
    assets = backup.with_suffix(".files")
    for relative, expected in manifest["assets"].items():
        path = (assets / relative).resolve()
        if not path.is_relative_to(assets.resolve()) or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("附件备份哈希不匹配或路径越界")
    # 先核对所有附件引用，避免失败时留下仍指向原目录的“恢复库”。
    original_uploads = Path(manifest.get("original_uploads", Path(manifest["original_database"]).parent / "uploads"))
    archived_paths = {Path(value).as_posix() for value in manifest["assets"]}
    relocations = []
    indexed = set()
    with closing(sqlite3.connect(backup)) as source:
        tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("import_files", "exam_resources"):
            if table not in tables:
                continue
            if any(row[1] == "file_identity" for row in source.execute(f'PRAGMA table_info("{table}")')):
                indexed.add(table)
            for record_id, value in source.execute(f'SELECT id, file_path FROM "{table}"').fetchall():
                if not value:
                    continue
                path = Path(value)
                prefix = Path("data") / "uploads"
                if path.is_absolute():
                    path, prefix = extended_path(path), extended_path(original_uploads)
                if not path.is_relative_to(prefix):
                    raise ValueError(f"附件路径无法映射到备份：{table}#{record_id}")
                relative = path.relative_to(prefix)
                if ".." in relative.parts or (Path("uploads") / relative).as_posix() not in archived_paths:
                    raise ValueError(f"附件未列入备份清单或路径越界：{table}#{record_id}")
                relocations.append((table, record_id, relative))
    restored = destination / Path(manifest["original_database"]).name
    with closing(sqlite3.connect(backup)) as source, closing(sqlite3.connect(restored)) as target:
        source.backup(target)
        if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("恢复后完整性检查失败")
        for name, count in manifest["counts"].items():
            if not name.replace("_", "").isalnum() or target.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] != count:
                raise ValueError("恢复后行数不一致")
    for item in assets.iterdir():
        if item.is_dir():
            shutil.copytree(item, destination / item.name)
        else:
            shutil.copy2(item, destination / item.name)
    # 恢复历史库后重新登录，避免恢复已经撤销的会话。
    with closing(sqlite3.connect(restored)) as target, target:
        if "login_sessions" in tables:
            target.execute("DELETE FROM login_sessions")
        for table, record_id, relative in relocations:
            replacement = usable_path(final_dir / "uploads" / relative)
            if table in indexed:
                identity = file_identity(destination / "uploads" / relative)
                target.execute(f'UPDATE "{table}" SET file_path=?, file_identity=?, file_key=? WHERE id=?',
                               (str(replacement), identity, path_key(replacement), record_id))
            else:
                target.execute(f'UPDATE "{table}" SET file_path=? WHERE id=?', (str(replacement), record_id))
    return restored


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("destination", type=Path, help="不存在的新目录")
    args = parser.parse_args()
    print(restore(args.backup.resolve(), args.destination.resolve()))
