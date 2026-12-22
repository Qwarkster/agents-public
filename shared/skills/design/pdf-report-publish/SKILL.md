---
name: pdf-report-publish
description: Produce a report PDF from a markdown spec through creators/recipes/report_pdf, then publish it with agentsctl artifact add and deliver it. Load for a report, summary, briefing or analysis request.
when-to-load: A human asks for a report, briefing, summary or analysis, or a markdown deliverable must ship as PDF.
inputs: The report markdown and its spec JSON, the requester id, the out directory.
outputs: <name>.md, <name>.pdf, recipe-report.json (tool versions and gaps), and a published artifact URL.
triggers:
  keywords: ["report pdf", "pdf report", "pdf-report", "briefing", "publish a report"]
---

# Report PDF and publish

1. Write the markdown first; it stays the editable source. Structure it with the
   `doc-page-structure` skill: summary, sections, evidence, limits.
2. Build a spec JSON (title, sections, tables) and generate from the creators
   checkout, not from a vendored copy:

   ```bash
   python3 recipes/report_pdf/generate.py --spec <spec>.json --out <dir>
   ```

3. Read `recipe-report.json`: it names both tool versions (WordCraft, PDFCraft)
   and any gap. A gap is reported in the body, not hidden.
4. Check the PDF: page count, repeated table headers, contents page numbers,
   bookmarks, footer numbering starting at 2.
5. Publish with provenance:

   ```bash
   ./agentsctl artifact add --tool "WordCraft/PDFCraft" --requester <id> --retention save
   ./agentsctl artifact deliver --id <artifact>
   ```

6. The `result.json` summary still stands alone; it must not require the PDF. A
   non-PDF deliverable states why in one line.
7. Never add reportlab or another renderer, and never commit a generated PDF over
   its markdown source.

Example: `quarterly-review.json` -> 4 pages, 28x5 table with repeated header,
contents with page numbers; published and delivered to the requester.
