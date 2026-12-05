"""Хватит ли встроенной среде того, что есть на чистой Windows (этап 6).

    backend/.venv/Scripts/python build/check_dlls.py [build/runtime]

Для каждого .exe/.dll/.pyd встроенной среды — список DLL, которые он
импортирует, и откуда каждая возьмётся:
- лежит в самой среде — хорошо;
- часть Windows (System32, кроме библиотек Visual C++) — есть везде;
- **библиотека Visual C++** (msvcp140, vcruntime140, vcomp140, …) из System32 —
  на машине разработчика она есть, потому что стоит «Распространяемый пакет
  Visual C++», а на чистой Windows её может не быть: это и ищем;
- нигде нет — модуль, скорее всего, грузится только по требованию (CUDA и т. п.).

Нужен pefile (backend/requirements-dev.txt; в exe не едет).
"""

import collections
import os
import re
import sys
from pathlib import Path

import pefile

VC_REDIST = re.compile(r"^(msvcp\d+.*|vcruntime\d+.*|vcomp\d+.*|concrt\d+.*|vccorlib\d+.*|mfc\d+.*|libomp\d+.*|msvcr\d+.*)\.dll$")
SYSTEM32 = Path(os.environ["SystemRoot"]) / "System32"


def imports(path: Path) -> list[str]:
    try:
        pe = pefile.PE(str(path), fast_load=True)
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"],
                                               pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT"]])
    except pefile.PEFormatError:
        return []
    names = [e.dll.decode(errors="replace").lower() for e in getattr(pe, "DIRECTORY_ENTRY_IMPORT", [])]
    names += [e.dll.decode(errors="replace").lower() + " (отложенно)" for e in getattr(pe, "DIRECTORY_ENTRY_DELAY_IMPORT", [])]
    pe.close()
    return names


def main() -> None:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "build/runtime")
    binaries = [p for p in root.rglob("*") if p.suffix.lower() in {".dll", ".pyd", ".exe"} and p.is_file()]
    provided = {p.name.lower() for p in binaries}
    redist: dict[str, list[str]] = collections.defaultdict(list)
    absent: dict[str, list[str]] = collections.defaultdict(list)
    for binary in binaries:
        for name in imports(binary):
            dll = name.removesuffix(" (отложенно)")
            if dll in provided or dll.startswith(("api-ms-win-", "ext-ms-")):
                continue
            who = f"{binary.relative_to(root)}{' (отложенно)' if name != dll else ''}"
            if VC_REDIST.match(dll):
                redist[dll].append(who)
            elif not (SYSTEM32 / dll).exists():
                absent[dll].append(who)
    print(f"файлов проверено: {len(binaries)}")
    print("\nбиблиотеки Visual C++, которых нет в среде (на чистой Windows может не быть):")
    for dll, users in sorted(redist.items()):
        print(f"  {dll}: {len(users)} — {', '.join(users[:4])}{' …' if len(users) > 4 else ''}")
    print("\nнет ни в среде, ни в Windows:")
    for dll, users in sorted(absent.items()):
        print(f"  {dll}: {len(users)} — {', '.join(users[:3])}{' …' if len(users) > 3 else ''}")


if __name__ == "__main__":
    main()
