import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";

const pack = (name) => fileURLToPath(new URL(`../../build/pack/${name}`, import.meta.url));
if (!["runtime.7z", "runtime.stamp", "7zr.exe", "journal-report.jar"].every((name) => existsSync(pack(name)))) {
  throw new Error("Не хватает файлов сборки. Выполните build/make_runtime.py java report pack.");
}
const listing = execFileSync(pack("7zr.exe"), ["l", "-slt", pack("runtime.7z"), "java/bin/java.exe"], { encoding: "utf-8" });
if (!/^Path = java[\\/]bin[\\/]java\.exe\s*$/m.test(listing)) {
  throw new Error("В архиве runtime.7z нет Java. Выполните build/make_runtime.py java pack.");
}
