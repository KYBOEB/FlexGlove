"""Офлайн-комплект Windows/Python 3.12 из коммита, без пользовательского дерева.

Пакеты: dist/recording-viewer/pinned-wheels. Сборка не меняет прежние архивы.
"""
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "dist/recording-viewer"


def main():
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    source = subprocess.check_output(["git", "archive", "--format=zip", commit], cwd=ROOT)
    wheels = sorted((OUT / "pinned-wheels").glob("*.whl"))
    if not any(w.name.startswith("openpyxl-") for w in wheels) or not any(w.name.startswith("pygame_ce-") for w in wheels):
        raise RuntimeError("Нужен полный набор Windows/Python 3.12 wheels, включая openpyxl и pygame-ce")
    with zipfile.ZipFile(io.BytesIO(source)) as archive:
        version = re.search(r'__version__ = "([^"]+)"', archive.read("host/flexglove/__init__.py").decode()).group(1)
        files = {i.filename:archive.read(i) for i in archive.infolist() if not i.is_dir()}
    assert all(not p.startswith(("data/", "audio/")) or p in ("data/.gitkeep", "audio/README.md") for p in files)
    files.update({"wheels/" + w.name:w.read_bytes() for w in wheels})
    files["START-RECORDING.txt"] = ("FlexGlove " + version + "\nWindows x64, установленный Python 3.12.\n"
        "Откройте FlexGlove.pyw. Инструкция: docs/recording-viewer.md.\n"
        "Сигналы → Открыть XLSX / CSV → выберите столбцы, единицы и сустав.\n"
        "Личные БД, записи, MP3 и незакоммиченные материалы в архив не включены.\n").encode("utf-8-sig")
    info = {"version":version,"source_commit":commit,"target":"Windows x64 / installed Python 3.12",
        "files":[{"path":name,"bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()} for name,data in sorted(files.items())]}
    out = OUT / f"FlexGlove-{version}-Windows-Python312.zip"
    OUT.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out,"w",zipfile.ZIP_DEFLATED) as z:
        for name,data in sorted(files.items()): z.writestr("FlexGlove/"+name,data)
        z.writestr("FlexGlove/BUNDLE-MANIFEST.json",json.dumps(info,ensure_ascii=False,indent=2))
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    out.with_suffix(out.suffix+".sha256").write_text(f"{digest}  {out.name}\n",encoding="ascii")
    (OUT/"manifest.json").write_text(json.dumps(info,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps({"path":str(out),"sha256":digest,"files":len(files),"source_commit":commit}))


if __name__ == "__main__": main()
