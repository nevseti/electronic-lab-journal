import { useState, type FormEvent } from "react";

import type { Api, JournalReport } from "./api";

const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
const dateFormat = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeZone: "UTC" });
const columns = ["Дата выдачи", "Код", "Название", "Статус", "Дата записи", "Итог", "Исходный файл"];

export function JournalReportView({ api, onBack }: { api: Api; onBack: () => void }) {
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [report, setReport] = useState<JournalReport>();
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);

  function changeDate(setter: (value: string) => void, value: string) {
    setter(value);
    setReport(undefined);
    setProblem("");
  }

  async function generate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setReport(undefined);
    setProblem("");
    try {
      setReport(await api.journalReport({ from_date: from || null, to_date: to || null, time_zone: timeZone }));
    } catch (error) {
      setProblem((error as Error).message);
    } finally {
      setBusy(false);
    }
  }

  function download(csv: string) {
    const url = URL.createObjectURL(new Blob([csv], { type: "text/csv;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `Сводка по заданиям${from ? ` от ${from}` : ""}${to ? ` до ${to}` : ""}.csv`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  return <section className="journal-card journal-report" aria-labelledby="report-title">
    <div className="journal-card-title">
      <h2 id="report-title">Сводка по заданиям</h2>
      <button className="link-button" type="button" onClick={onBack}>← К заданиям</button>
    </div>
    <form className="journal-report-filters" onSubmit={(event) => void generate(event)}>
      <label>Дата выдачи с
        <input type="date" value={from} max={to || undefined} disabled={busy}
          onChange={(event) => changeDate(setFrom, event.target.value)} />
      </label>
      <label>Дата выдачи по
        <input type="date" value={to} min={from || undefined} disabled={busy}
          onChange={(event) => changeDate(setTo, event.target.value)} />
      </label>
      <button className="journal-primary" type="submit" disabled={busy}>{busy ? "Формирую…" : "Сформировать"}</button>
    </form>
    <p className="journal-meta">Оставьте обе даты пустыми для сводки за всё время. Указанные границы входят в период.</p>
    {problem && <p className="journal-error" role="alert">{problem}</p>}
    {report && <>
      <dl className="journal-report-counts" aria-label="Итоги по заданиям">
        <div><dt>Всего заданий</dt><dd>{report.total}</dd></div>
        <div><dt>Выполнено</dt><dd>{report.completed}</dd></div>
        <div><dt>Ожидают результата</dt><dd>{report.waiting}</dd></div>
        <div><dt>Выполнено без итога</dt><dd>{report.without_result}</dd></div>
      </dl>
      {(report.unreadable.entries > 0 || report.unreadable.tasks > 0) && (
        <p className="journal-error" role="status">
          Сводка построена по доступным данным. Пропущено записей — {report.unreadable.entries}, заданий — {report.unreadable.tasks}.
        </p>
      )}
      {report.rows.length ? <div className="journal-report-table" role="region" aria-label="Таблица заданий" tabIndex={0}>
        <table>
          <thead><tr>{columns.map((column) => <th key={column} scope="col">{column}</th>)}</tr></thead>
          <tbody>{report.rows.map((row, i) => <tr key={i}>
            <td>{dateFormat.format(new Date(row.issued))}</td>
            <td>{row.reference}</td>
            <td>{row.title}</td>
            <td>{row.completed ? "Выполнено" : "Ожидает результата"}</td>
            <td>{row.entry_date ? dateFormat.format(new Date(row.entry_date)) : "—"}</td>
            <td>{row.result || (row.completed ? "Итог не заполнен" : "—")}</td>
            <td>{row.source || "—"}</td>
          </tr>)}</tbody>
        </table>
      </div> : <p className="muted">За указанный период заданий нет.</p>}
      <button className="journal-secondary" type="button" onClick={() => download(report.csv)}>Скачать CSV</button>
    </>}
  </section>;
}
