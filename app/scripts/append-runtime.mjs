// Шаг сборки после electron-builder: встроенная среда (build/pack/runtime.7z)
// дописывается в хвост release/AgentRAG.exe, а не лежит внутри приложения.
//
// Почему: portable-exe при КАЖДОМ запуске копирует приложение в %TEMP% трижды
// (архив, его распаковка, рабочая копия — шаблон portable.nsi electron-builder).
// Со средой внутри это ~2,8 ГБ записи и места в %TEMP% на каждый запуск (замер
// 29.09). Хвост exe распаковщик не трогает: его читает main, и только при первом
// запуске (app/src/main/runtime.ts). Файл по-прежнему один.
//
// Формат хвоста: [runtime.7z][смещение u64 LE][длина u64 LE][AGENTRAG-RUNTIME].

import fs from "node:fs";
import path from "node:path";
import { pipeline } from "node:stream/promises";
import { fileURLToPath } from "node:url";

const MAGIC = Buffer.from("AGENTRAG-RUNTIME", "ascii"); // 16 байт
const repo = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const exe = process.argv[2] ? path.resolve(process.argv[2]) : path.join(repo, "release", "AgentRAG.exe");
const archive = path.join(repo, "build", "pack", "runtime.7z");

const fd = fs.openSync(exe, "r");
const tail = Buffer.alloc(MAGIC.length);
fs.readSync(fd, tail, 0, MAGIC.length, fs.fstatSync(fd).size - MAGIC.length);
fs.closeSync(fd);
if (tail.equals(MAGIC)) throw new Error(`${exe}: среда уже дописана — пересоберите exe (npm run dist)`);

const offset = fs.statSync(exe).size;
const length = fs.statSync(archive).size;
await pipeline(fs.createReadStream(archive), fs.createWriteStream(exe, { flags: "a" }));
const trailer = Buffer.alloc(32);
trailer.writeBigUInt64LE(BigInt(offset), 0);
trailer.writeBigUInt64LE(BigInt(length), 8);
MAGIC.copy(trailer, 16);
fs.appendFileSync(exe, trailer);
const mb = (n) => (n / 1024 / 1024).toFixed(0);
console.log(`среда дописана в ${path.basename(exe)}: приложение ${mb(offset)} МБ + среда ${mb(length)} МБ = ${mb(fs.statSync(exe).size)} МБ`);
