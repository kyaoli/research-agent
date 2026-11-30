"""Print the uploadable Markdown observations for the journal-mode research demo."""

import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


def probe(directory: Path, mode: str) -> None:
    path = directory / f"{mode}.sqlite"
    with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as writer, closing(
        sqlite3.connect(path, timeout=0, isolation_level=None)
    ) as reader:
        selected = writer.execute(f"PRAGMA journal_mode={mode}").fetchone()[0]
        assert selected.upper() == mode
        writer.execute("CREATE TABLE observation (value INTEGER)")
        writer.execute("INSERT INTO observation VALUES (0)")
        if mode == "WAL":
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        reader.execute("BEGIN")
        read_value = "SELECT value FROM observation"
        before = reader.execute(read_value).fetchone()[0]
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE observation SET value=1")
        try:
            writer.execute("COMMIT")
            commit = "提交成功"
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            commit = error.sqlite_errorname
        during = reader.execute(read_value).fetchone()[0]
        sample = None
        if mode == "WAL":
            sample = writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        reader.execute("COMMIT")
        if writer.in_transaction:
            writer.execute("COMMIT")
        after = reader.execute(read_value).fetchone()[0]
        print(f"\n## {mode} 模式\n")
        print(f"读事务开始时值为 {before}。读事务持有期间，写连接把值改为 1，"
              f"首次提交结果为 {commit}；原读事务再次读到 {during}。"
              f"释放读事务后，完成尚待提交的写事务，新一次读取为 {after}。")
        if sample is not None:
            _, frames, copied = sample
            _, end_frames, end_copied = writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            print(f"\n读事务持有期间，被动检查点观察到日志有 {frames} 帧、已写回 {copied} 帧。"
                  f"读事务结束后再次运行，日志有 {end_frames} 帧、已写回 {end_copied} 帧。")


if __name__ == "__main__":
    print("# SQLite 双连接事务实验记录\n")
    print(f"SQLite {sqlite3.sqlite_version}。同一台主机的本地临时文件，每种模式各开两个连接，"
          "锁等待超时设为零。一个读事务在写连接提交时保持打开。"
          "本次只记录事务结果与检查点计数，未运行多机文件系统或吞吐、延迟测试。")
    with TemporaryDirectory() as temporary:
        for journal_mode in ("DELETE", "WAL"):
            probe(Path(temporary), journal_mode)
