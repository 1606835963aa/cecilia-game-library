"""用更新助手校验绿色版，在临时目录启动打包入口，解开一份已知内容的测试包。"""
import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app_version import VERSION
from update_helper import NAME, PACKAGE, stage_package


def main():
    archive = ROOT / "dist" / PACKAGE
    checksum = archive.with_suffix(".zip.sha256").read_text("ascii").split()[0]
    base = ROOT / "tmp"
    created = not base.exists()
    base.mkdir(exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(dir=base) as folder:
            app = Path(folder) / "portable"
            stage_package(archive, app, VERSION, checksum)
            subprocess.run([app / f"{NAME}.exe", "--help"], cwd=app, check=True, timeout=60)
            (app / "config.json").write_text(json.dumps({"delete_archive": False}), "utf8")
            sample = app / "downloads" / "Summer.zip"
            sample.parent.mkdir()
            with zipfile.ZipFile(sample, "w") as zf:
                zf.writestr("Summer/example.txt", b"Summer")
            subprocess.run([app / "自动解压.exe", "--file", sample], cwd=app, check=True, timeout=60)
            restored, = (app / "games").glob("Game_*/example.txt")
            if restored.read_bytes() != b"Summer" or not sample.is_file():
                raise ValueError("绿色版解压结果或来源文件不正确")
    finally:
        if created:
            base.rmdir()


if __name__ == "__main__":
    main()
