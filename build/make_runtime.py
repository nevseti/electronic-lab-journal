"""Собирает build/runtime/ — всё, что едет внутри exe кроме самого Electron.

    python build/make_runtime.py            # всё по порядку
    python build/make_runtime.py python     # только встроенный Python
    python build/make_runtime.py utf8       # его кодовая страница — UTF-8 (пути с кириллицей)
    python build/make_runtime.py deps       # зависимости бэкенда в него
    python build/make_runtime.py git        # MinGit
    python build/make_runtime.py models     # модели docling и распознавания речи (GigaAM)
    python build/make_runtime.py java       # встроенная среда Java 21 для сводки
    python build/make_runtime.py report     # JAR сводки
    python build/make_runtime.py pack       # build/pack/runtime.7z для exe
    python build/make_runtime.py size       # сколько что занимает

build/runtime/python — переносимый CPython из python-build-standalone.
Разработка и тесты используют то же окружение, что и готовая сборка.

Версии и контрольные суммы закреплены: сборка должна быть повторяемой, а
скачанное — тем, что мы проверили.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
DOWNLOADS = BUILD / "downloads"
RUNTIME = BUILD / "runtime"
PYTHON_DIR = RUNTIME / "python"
PYTHON_EXE = PYTHON_DIR / "python.exe"
GIT_DIR = RUNTIME / "git"
MODELS_DIR = RUNTIME / "models"

PYTHON_URL = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/20260924/"
    "cpython-3.12.14%2B20260924-x86_64-pc-windows-msvc-install_only_stripped.tar.gz"
)
PYTHON_SHA256 = "c5bf8edfe858c1df9891be498b5bbc8761d383df5b9790658b088fea4870433a"  # = SHA256SUMS релиза
MINGIT_URL = (
    "https://github.com/git-for-windows/git/releases/download/v2.55.0.windows.5/"
    "MinGit-2.55.0.5-64-bit.zip"
)
MINGIT_SHA256 = "56d7b226b7693196cfc71fef26568f536c4a021ab6c37ff2db4287bed908e96e"  # = страница релиза
# Консольный 7-Zip: упаковать runtime при сборке и распаковать у пользователя
# (едет в exe рядом с архивом). 7zr понимает только формат .7z — нам хватает.
SEVENZIP_URL = "https://github.com/ip7z/7zip/releases/download/26.03/7zr.exe"
SEVENZIP_SHA256 = "ad4c82fadcbdf93c03b4fc440f300509c7d60c5c2f4d183e35d9d70d6957037d"  # = дайджест ассета релиза

PACK_DIR = BUILD / "pack"  # что кладётся в exe: runtime.7z, runtime.stamp, 7zr.exe

REQUIREMENTS = ROOT / "backend" / "requirements.txt"
REQUIREMENTS_NODEPS = ROOT / "backend" / "requirements-gigaam.txt"

# Модель локального распознавания речи.
# Сервер Сбера, с которого их качает сам gigaam; суммы — от файлов, проверенных замером 06.10.
GIGAAM_URL = "https://cdn.chatwm.opensmodel.sberdevices.ru/GigaAM"
GIGAAM_FILES = {
    "v3_e2e_rnnt.ckpt": "f60c62fe45902d967000770a12f260de7c5ac4d4b8e5e852f1df8c548e3958b5",
    "v3_e2e_rnnt_tokenizer.model": "828c12c991019eef952a960661f25a92d6ad279591e2ea466b4aeddf1d20a18a",
}


def log(msg: str) -> None:
    print(f"[runtime] {msg}", flush=True)


def download(url: str, sha256: str | None) -> Path:
    DOWNLOADS.mkdir(parents=True, exist_ok=True)
    target = DOWNLOADS / url.rsplit("/", 1)[1].replace("%2B", "+")
    for attempt in range(1, 4):
        if target.exists():
            break
        log(f"скачиваю {target.name} (попытка {attempt})")
        tmp = target.with_suffix(target.suffix + ".part")
        with urllib.request.urlopen(url, timeout=120) as resp, tmp.open("wb") as out:
            expected = int(resp.headers.get("Content-Length") or 0)
            shutil.copyfileobj(resp, out, length=1 << 20)
        # Обрыв соединения urllib не считает ошибкой: файл просто короче.
        # Так 26.09 MinGit скачался наполовину и не распаковался.
        got = tmp.stat().st_size
        if expected and got != expected:
            log(f"оборвалось: {got} из {expected} байт")
            tmp.unlink()
            continue
        tmp.replace(target)
        break
    else:
        sys.exit(f"{target.name}: не скачался за 3 попытки")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    if sha256 is None:
        log(f"{target.name}: sha256 {digest} (не закреплён — впиши в make_runtime.py)")
    elif digest != sha256:
        target.unlink()
        sys.exit(f"{target.name}: sha256 {digest}, ожидался {sha256} — файл удалён")
    return target


def step_python() -> None:
    if PYTHON_EXE.exists():
        log(f"Python уже есть: {PYTHON_EXE}")
        return
    archive = download(PYTHON_URL, PYTHON_SHA256)
    RUNTIME.mkdir(parents=True, exist_ok=True)
    log("распаковываю Python")
    with tarfile.open(archive) as tar:
        tar.extractall(RUNTIME, filter="data")  # в архиве корень — python/
    subprocess.run([str(PYTHON_EXE), "--version"], check=True)


UTF8_SETTING = '<activeCodePage xmlns="http://schemas.microsoft.com/SMI/2019/WindowsSettings">UTF-8</activeCodePage>'


def step_utf8(exe: Path = PYTHON_EXE) -> None:
    """Кодовая страница процесса Python — UTF-8 (манифест python.exe, Windows 10 1903+).

    C++-часть docling (docling_parse, собрана MinGW) открывает свои файлы
    «ANSI»-функциями Windows: путь с кириллицей («Документы», имя пользователя,
    папка на флешке) она не находит, и разбор PDF падает (замер 29.09). С
    activeCodePage=UTF-8 такие функции понимают любые символы — это чинит сразу
    все библиотеки среды, а не одну. Правим ресурс манифеста функциями Windows
    (UpdateResource), без сторонних утилит.
    """
    import ctypes
    from ctypes import wintypes as w

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.LoadLibraryExW.restype = w.HMODULE
    k32.FindResourceW.argtypes = [w.HMODULE, w.LPVOID, w.LPVOID]
    k32.FindResourceW.restype = w.HANDLE
    k32.LoadResource.argtypes = [w.HMODULE, w.HANDLE]
    k32.LoadResource.restype = w.HANDLE
    k32.SizeofResource.argtypes = [w.HMODULE, w.HANDLE]
    k32.LockResource.argtypes = [w.HANDLE]
    k32.LockResource.restype = ctypes.c_void_p
    k32.FreeLibrary.argtypes = [w.HMODULE]
    k32.BeginUpdateResourceW.restype = w.HANDLE
    k32.UpdateResourceW.argtypes = [w.HANDLE, w.LPVOID, w.LPVOID, w.WORD, ctypes.c_void_p, w.DWORD]
    k32.EndUpdateResourceW.argtypes = [w.HANDLE, w.BOOL]
    rt_manifest, manifest_id, lang = 24, 1, 1033

    module = k32.LoadLibraryExW(str(exe), None, 0x2)  # LOAD_LIBRARY_AS_DATAFILE
    res = k32.FindResourceW(module, manifest_id, rt_manifest)
    if not res:
        sys.exit(f"{exe}: нет манифеста")
    size = k32.SizeofResource(module, res)
    manifest = ctypes.string_at(k32.LockResource(k32.LoadResource(module, res)), size).decode("utf-8")
    k32.FreeLibrary(module)
    if "activeCodePage" in manifest:
        log(f"{exe.name}: кодовая страница UTF-8 уже задана")
        return
    anchor = "</windowsSettings>"
    if anchor not in manifest:
        sys.exit(f"{exe}: в манифесте нет windowsSettings — вставлять некуда")
    data = manifest.replace(anchor, f"  {UTF8_SETTING}\n    {anchor}").encode("utf-8")

    update = k32.BeginUpdateResourceW(str(exe), False)
    if not update or not k32.UpdateResourceW(update, rt_manifest, manifest_id, lang, data, len(data)) \
            or not k32.EndUpdateResourceW(update, False):
        sys.exit(f"{exe}: не удалось записать манифест (ошибка {ctypes.get_last_error()})")
    log(f"{exe.name}: кодовая страница процесса — UTF-8")


def step_deps() -> None:
    if not PYTHON_EXE.exists():
        sys.exit("сначала: python build/make_runtime.py python")
    # --no-cache-dir: кеш pip на C: занял бы ещё столько же, сколько сами пакеты
    pip = [str(PYTHON_EXE), "-m", "pip", "--disable-pip-version-check"]
    subprocess.run([*pip, "install", "--no-cache-dir", "--upgrade", "pip"], check=True)
    subprocess.run(
        [*pip, "install", "--no-cache-dir", "-r", str(REQUIREMENTS)],
        check=True,
    )
    # gigaam — без своих зависимостей: иначе pip понизил бы onnxruntime docling'а до 1.23
    subprocess.run(
        [*pip, "install", "--no-cache-dir", "--no-deps", "-r", str(REQUIREMENTS_NODEPS)],
        check=True,
    )


def step_git() -> None:
    if (GIT_DIR / "cmd" / "git.exe").exists():
        log(f"MinGit уже есть: {GIT_DIR}")
        return
    archive = download(MINGIT_URL, MINGIT_SHA256)
    log("распаковываю MinGit")
    with zipfile.ZipFile(archive) as z:
        z.extractall(GIT_DIR)
    subprocess.run([str(GIT_DIR / "cmd" / "git.exe"), "--version"], check=True)


DOCLING_MODELS = ["layout", "tableformer"]  # разметка страницы PDF и таблицы


def step_models() -> None:
    # Модели лежат обычной папкой, а бэкенд передаёт её docling как
    # artifacts_path. Кеш HuggingFace (HF_HOME) не годится: на Windows он
    # делает символьные ссылки и без прав администратора падает (WinError 1314),
    # а в portable-exe нужна папка, которую можно просто скопировать.
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    code = "from docling.cli.tools import app; app()"
    subprocess.run(
        [
            str(PYTHON_EXE), "-c", code, "models", "download",
            "--output-dir", str(MODELS_DIR), *DOCLING_MODELS,
        ],
        check=True,
    )
    # docling скачивает больше, чем мы используем: ONNX-копию модели разметки
    # (у нас разметка на torch) и «быструю» модель таблиц (у нас — точная,
    # режим по умолчанию). Вместе ~300 МБ лишнего в exe.
    for extra in [
        MODELS_DIR / "docling-project--docling-layout-heron-onnx",
        MODELS_DIR / "docling-project--docling-models" / "model_artifacts" / "tableformer" / "fast",
    ]:
        if extra.exists():
            shutil.rmtree(extra)
            log(f"удалено лишнее: {extra.relative_to(MODELS_DIR)}")
    step_gigaam()


def step_gigaam() -> None:
    """Модель речи — обычной папкой runtime/models/gigaam: бэкенд передаёт её gigaam
    как download_root. Без файлов gigaam сам полез бы в интернет — у нас он их уже находит."""
    target = MODELS_DIR / "gigaam"
    target.mkdir(parents=True, exist_ok=True)
    for name, sha256 in GIGAAM_FILES.items():
        dest = target / name
        if dest.exists() and dest.stat().st_size > 0:
            continue
        shutil.copy2(download(f"{GIGAAM_URL}/{name}", sha256), dest)
        log(f"модель речи: {name}, {dest.stat().st_size / 2**20:,.0f} МБ")


def step_7zip() -> Path:
    target = PACK_DIR / "7zr.exe"
    if not target.exists():
        PACK_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(download(SEVENZIP_URL, SEVENZIP_SHA256), target)
    return target


# Что из build/runtime НЕ едет к пользователю: в работе не используется, а
# распаковывать и хранить пришлось бы (замер — Dev/MEASUREMENTS.md).
SITE = "python/Lib/site-packages/"
EXCLUDE_PREFIXES = (
    "python/include/",  # заголовки C — только для сборки расширений
    "python/libs/",  # .lib для компоновки
    SITE + "torch/include/",  # ~9,5 тыс. заголовков C++
    "python/Scripts/",  # обёртки консольных команд с зашитым путём сборки
    "python/Lib/ensurepip/",
    SITE + "pip/",
    "python/tcl/",  # GUI Python и IDLE
    "python/Lib/tkinter/",
    "python/Lib/idlelib/",
    # Зависимость ChromaDB только для её распределённого режима: встроенная
    # база и docling её не импортируют (проверено `python -X importtime`).
    SITE + "kubernetes/",
)


def excluded(rel: str) -> bool:
    parts = rel.split("/")
    if "__pycache__" in parts:  # байткод Python создаст сам, у пользователя
        return True
    if rel.startswith(EXCLUDE_PREFIXES):
        return True
    if rel.startswith(SITE):
        if "tests" in parts[3:]:  # тесты самих библиотек, ~6 тыс. файлов
            return True
        if rel.endswith(".lib"):
            return True
        if parts[3].startswith("pip-") and parts[3].endswith(".dist-info"):
            return True
    return False


def jdk_bin() -> Path:
    home = os.environ.get("JAVA_HOME")
    javac = str(Path(home) / "bin" / "javac.exe") if home else shutil.which("javac.exe")
    if not javac or not Path(javac).is_file():
        sys.exit("Нужен JDK 21. Укажите JAVA_HOME или добавьте javac в PATH.")
    javac = Path(javac).resolve()
    version = subprocess.check_output([str(javac), "-version"], text=True).strip()
    if not version.startswith(("javac 21.", "javac 21 ")):
        sys.exit(f"Нужен JDK 21, найден {version}.")
    return javac.parent


def step_java() -> None:
    jdk = jdk_bin()
    RUNTIME.mkdir(parents=True, exist_ok=True)
    target = RUNTIME / "java"
    if (target / "bin" / "java.exe").is_file():
        modules = subprocess.check_output([str(target / "bin" / "java.exe"), "--list-modules"], text=True)
        if any(line.startswith("java.xml@21.") for line in modules.splitlines()):
            log("встроенная Java 21 уже на месте")
            return
        sys.exit(f"В {target} находится другая среда Java. Переместите её, чтобы собрать среду Java 21.")
    with TemporaryDirectory(dir=RUNTIME) as working:
        image = Path(working) / "image"
        subprocess.run([str(jdk / "jlink.exe"), "--add-modules", "java.base,java.xml",
                        "--strip-debug", "--no-header-files", "--no-man-pages",
                        "--output", str(image)], check=True)
        image.replace(target)


def step_report() -> None:
    jdk = jdk_bin()
    PACK_DIR.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=PACK_DIR) as working:
        stage = Path(working)
        source = ROOT / "journal-report" / "src" / "JournalReport.java"
        subprocess.run([str(jdk / "javac.exe"), "--release", "21", "-encoding", "UTF-8",
                        "-d", str(stage / "classes"), str(source)], check=True)
        jar = stage / "journal-report.jar"
        subprocess.run([str(jdk / "jar.exe"), "--create", "--file", str(jar), "--main-class", "JournalReport",
                        "-C", str(stage / "classes"), "."], check=True)
        jar.replace(PACK_DIR / jar.name)


def step_pack() -> None:
    """build/pack/runtime.7z — вся встроенная среда одним файлом.

    Portable-exe распаковывает себя во временную папку при КАЖДОМ запуске;
    18 тыс. файлов runtime — это 2+ минуты на каждый запуск (замер 26.09).
    Архив дописывается в хвост exe (app/scripts/append-runtime.mjs): распаковщик
    exe его не трогает, а в AgentRAG-data/runtime его разворачивает main один
    раз — при первом запуске или новой версии.
    """
    sevenzip = step_7zip()
    files = sorted(
        p.relative_to(RUNTIME).as_posix()
        for p in RUNTIME.rglob("*")
        if p.is_file() and not excluded(p.relative_to(RUNTIME).as_posix())
    )
    listfile = PACK_DIR / "runtime.files.txt"
    archive = PACK_DIR / "runtime.7z"
    log(f"упаковываю {len(files)} файлов в {archive.name}")
    # -mx5 — обычное сжатие LZMA2, -mmt — все ядра; -scsUTF-8 — список в UTF-8
    with TemporaryDirectory(dir=PACK_DIR) as working:
        stage = Path(working)
        inventory = stage / listfile.name
        inventory.write_text("\n".join(files) + "\n", encoding="utf-8")
        pending = stage / archive.name
        subprocess.run(
            [str(sevenzip), "a", "-t7z", "-mx5", "-mmt=on", "-bso0", "-bsp0",
             "-scsUTF-8", str(pending), f"@{inventory}"],
            cwd=RUNTIME,
            check=True,
        )
        with pending.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        pending.replace(archive)
        inventory.replace(listfile)
    # Метка версии: main сравнивает её с меткой развёрнутого runtime и
    # разворачивает архив заново, только если они различаются.
    (PACK_DIR / "runtime.stamp").write_text(digest[:16], encoding="utf-8")
    log(f"{archive.name}: {archive.stat().st_size / 2**20:,.0f} МБ, метка {digest[:16]}")


def dir_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def step_size() -> None:
    parts = [PYTHON_DIR, GIT_DIR, MODELS_DIR]
    for part in parts:
        if part.exists():
            log(f"{part.relative_to(ROOT)}: {dir_size(part) / 2**20:,.0f} МБ")
    site = PYTHON_DIR / "Lib" / "site-packages"
    if site.exists():
        biggest = sorted(
            ((dir_size(p), p.name) for p in site.iterdir() if p.is_dir()), reverse=True
        )[:15]
        log("самые большие пакеты:")
        for size, name in biggest:
            log(f"  {size / 2**20:8,.0f} МБ  {name}")


STEPS = {
    "python": step_python,
    "utf8": step_utf8,
    "deps": step_deps,
    "git": step_git,
    "models": step_models,
    "gigaam": step_gigaam,  # только модель речи (входит в models)
    "java": step_java,
    "report": step_report,
    "pack": step_pack,
    "size": step_size,
}


def main(argv: list[str]) -> None:
    names = argv or ["python", "utf8", "deps", "git", "models", "java", "report", "pack", "size"]
    for name in names:
        if name not in STEPS:
            sys.exit(f"неизвестный шаг {name!r}; есть: {', '.join(STEPS)}")
        STEPS[name]()


if __name__ == "__main__":
    main(sys.argv[1:])
