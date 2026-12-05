// Обработчик звука для голосового ввода: работает в отдельном потоке звука и
// отдаёт окну сырые отсчёты микрофона. Сырые — потому что MediaRecorder пишет
// сжатый webm/opus, а его расшифровка потребовала бы ffmpeg (см. voice.ts).
// Обычный .js: AudioWorklet загружает файл как есть, Vite его не собирает.

class Recorder extends AudioWorkletProcessor {
  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (channel) this.port.postMessage(channel.slice(0)); // копия: буфер переиспользуется
    return true;
  }
}

registerProcessor("recorder", Recorder);
