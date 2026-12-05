import java.io.BufferedOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.time.LocalDate;
import java.time.OffsetDateTime;
import java.time.ZoneId;
import java.util.ArrayList;
import java.util.Base64;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.function.Function;
import javax.xml.XMLConstants;
import javax.xml.parsers.DocumentBuilderFactory;
import javax.xml.stream.XMLOutputFactory;
import javax.xml.stream.XMLStreamException;
import org.w3c.dom.Element;

public final class JournalReport {
    record Task(String id, OffsetDateTime created, String reference, String title) {}
    record JournalEntry(String id, String taskId, LocalDate date, String result, String source) {}
    record ReportPeriod(LocalDate from, LocalDate to, ZoneId zone) {
        ReportPeriod {
            if (from != null && to != null && from.isAfter(to)) {
                throw new IllegalArgumentException("Reversed period");
            }
        }

        boolean includes(LocalDate day) {
            return (from == null || !day.isBefore(from)) && (to == null || !day.isAfter(to));
        }
    }

    abstract static sealed class Row permits CompletedRow, PendingRow {
        private final Task task;
        private final LocalDate issued;

        Row(Task task, LocalDate issued) {
            this.task = task;
            this.issued = issued;
        }

        final Task task() { return task; }
        final LocalDate issued() { return issued; }
        abstract JournalEntry entry();
        final boolean completed() { return entry() != null; }
        boolean withoutResult() { return false; }
    }

    static final class CompletedRow extends Row {
        private final JournalEntry entry;

        CompletedRow(Task task, LocalDate issued, JournalEntry entry) {
            super(task, issued);
            this.entry = entry;
        }

        @Override JournalEntry entry() { return entry; }
        @Override boolean withoutResult() { return entry.result().isBlank(); }
    }

    static final class PendingRow extends Row {
        PendingRow(Task task, LocalDate issued) {
            super(task, issued);
        }

        @Override JournalEntry entry() { return null; }
    }

    record Summary(List<Row> rows, long completed, long withoutResult) {}

    static final class JournalReportService {
        Summary build(List<Task> tasks, List<JournalEntry> entries, ReportPeriod period) {
            Map<String, JournalEntry> byTask = new HashMap<>();
            // Снимок упорядочен так же, как в GET /journal. Последняя связь
            // совпадает с карточкой на вкладке «Задания» и при дубликате из облака.
            for (JournalEntry entry : entries) {
                byTask.put(entry.taskId(), entry);
            }
            List<Row> rows = new ArrayList<>();
            for (Task task : tasks) {
                LocalDate issued = task.created().atZoneSameInstant(period.zone()).toLocalDate();
                if (period.includes(issued)) {
                    JournalEntry entry = byTask.get(task.id());
                    rows.add(entry == null ? new PendingRow(task, issued) : new CompletedRow(task, issued, entry));
                }
            }
            rows.sort(Comparator.comparing((Row row) -> row.task().created().toInstant())
                .reversed().thenComparing(row -> row.task().id()));
            return new Summary(List.copyOf(rows), rows.stream().filter(Row::completed).count(),
                rows.stream().filter(Row::withoutResult).count());
        }
    }

    interface ReportWriter {
        String write(Summary summary);
    }

    static final class CsvReportWriter implements ReportWriter {
        @Override
        public String write(Summary summary) {
            StringBuilder csv = new StringBuilder("\uFEFFДата выдачи;Код;Название;Статус;Дата записи;Итог;Исходный файл\r\n");
            for (Row row : summary.rows()) {
                JournalEntry entry = row.entry();
                List<String> fields = List.of(row.issued().toString(), row.task().reference(), row.task().title(),
                    entry == null ? "Ожидает результата" : "Выполнено",
                    entry == null ? "" : entry.date().toString(), entry == null ? "" : entry.result(),
                    entry == null ? "" : entry.source());
                for (int i = 0; i < fields.size(); i++) {
                    if (i > 0) csv.append(';');
                    csv.append(quote(fields.get(i)));
                }
                csv.append("\r\n");
            }
            return csv.toString();
        }

        private String quote(String text) {
            String stripped = text.stripLeading();
            if (text.startsWith("\t") || text.startsWith("\r") || text.startsWith("\n")
                || (!stripped.isEmpty() && "=+-@＝＋－＠".indexOf(stripped.charAt(0)) >= 0)) {
                text = "'" + text;
            }
            return "\"" + text.replace("\"", "\"\"") + "\"";
        }
    }

    public static void main(String[] args) throws Exception {
        var parser = DocumentBuilderFactory.newDefaultInstance();
        parser.setFeature("http://apache.org/xml/features/disallow-doctype-decl", true);
        parser.setAttribute(XMLConstants.ACCESS_EXTERNAL_DTD, "");
        parser.setAttribute(XMLConstants.ACCESS_EXTERNAL_SCHEMA, "");
        Element root = parser.newDocumentBuilder().parse(System.in).getDocumentElement();
        if (!root.getTagName().equals("snapshot") || !root.getAttribute("version").equals("1")) {
            throw new IllegalArgumentException("Unsupported snapshot");
        }
        var period = new ReportPeriod(optionalDate(root.getAttribute("from")), optionalDate(root.getAttribute("to")),
            ZoneId.of(root.getAttribute("zone")));
        var tasks = read(root, "task", row -> new Task(row.getAttribute("id"),
            OffsetDateTime.parse(row.getAttribute("created")), row.getAttribute("reference"), row.getAttribute("title")));
        var entries = read(root, "entry", row -> new JournalEntry(row.getAttribute("id"), row.getAttribute("task"),
            LocalDate.parse(row.getAttribute("date")), row.getAttribute("result"), row.getAttribute("source")));
        Summary summary = new JournalReportService().build(tasks, entries, period);
        writeReport(summary, new CsvReportWriter());
    }

    private static void writeReport(Summary summary, ReportWriter writer) throws IOException, XMLStreamException {
        var out = new BufferedOutputStream(System.out);
        var xml = XMLOutputFactory.newDefaultFactory().createXMLStreamWriter(out, "UTF-8");
        xml.writeStartDocument("UTF-8", "1.0");
        xml.writeStartElement("report");
        xml.writeAttribute("version", "1");
        xml.writeAttribute("completed", Long.toString(summary.completed()));
        xml.writeAttribute("without_result", Long.toString(summary.withoutResult()));
        for (Row row : summary.rows()) {
            xml.writeEmptyElement("row");
            xml.writeAttribute("task", row.task().id());
            xml.writeAttribute("issued", row.issued().toString());
            if (row.completed()) xml.writeAttribute("entry", row.entry().id());
        }
        xml.writeStartElement("csv");
        xml.writeCharacters(Base64.getEncoder().encodeToString(
            writer.write(summary).getBytes(StandardCharsets.UTF_8)));
        xml.writeEndElement();
        xml.writeEndElement();
        xml.writeEndDocument();
        xml.flush();
        out.flush();
    }

    private static LocalDate optionalDate(String date) {
        return date.isEmpty() ? null : LocalDate.parse(date);
    }

    private static <T> List<T> read(Element root, String tag, Function<Element, T> mapper) {
        var children = root.getElementsByTagName(tag);
        List<T> items = new ArrayList<>();
        for (int i = 0; i < children.getLength(); i++) {
            items.add(mapper.apply((Element) children.item(i)));
        }
        return items;
    }
}
