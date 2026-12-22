#!/usr/bin/env python3
"""Rendered geometry check for the History panel's review and done blocks.

Review (user_review) rows are painted in #history-review above the completed
rows in #history-list. Inside a docked box the History panel is short, and the
row stack used to be a shrinkable flex item: it collapsed to zero height so
the review list painted over the done list. This boots the real page with a
stub API and asserts, at 1440x900 and 1280x720, that the two blocks occupy
their own vertical space with no overlapping rows and no duplicate ids.

Chromium comes from $PANEL_CHROMIUM or the Playwright cache; without a browser
the check skips (exit 0). PANEL_INDEX points at another build for a red test.
"""
import html
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import panel_chrome

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
INDEX = os.environ.get("PANEL_INDEX") or os.path.join(
    ROOT, "system", "agentsctl", "static", "index.html")
SIZES = ("1440,900", "1280,720")

DONE = [
    {"id": f"msg_d{i}", "state": "done", "subject": f"done row {i}",
     "recipient": "ops", "project": "agents",
     "completed_at": f"2026-12-15T0{i}:00:00Z"}
    for i in range(1, 9)
]
REVIEWS = [
    {"id": f"msg_r{i}", "state": "user_review", "subject": f"review row {i}",
     "created_at": f"2026-12-15T0{i}:30:00Z"}
    for i in range(1, 7)
]
QUEUE = {"agents": [{"name": "ops", "items": REVIEWS}]}
SEED = """try { localStorage.setItem("agents.dock.v1", JSON.stringify({
  rev: 6, workspace: "w1",
  order: ["history", "queue", "compose"],
  placement: { history: "w1", queue: "w1", compose: "w1" },
  boxes: ["box1"], boxPlacement: { box1: "w1" },
  boxParent: { history: "box1", queue: "box1" },
  boxWidth: { box1: "flex" },
  hiddenWs: { w1: {}, w2: {}, w3: {}, w4: {} }
})); } catch (e) {}"""

STUB = """
<script>
(function () {
  var Q = %s, DONE = %s;
  window.fetch = function (url) {
    var u = String(url), body = {};
    if (u.indexOf("/api/queue") === 0) body = Q;
    else if (u.indexOf("/api/messages") === 0) {
      body = { messages: DONE, total: DONE.length, limit: 50, offset: 0,
               agents: ["ops"],
               projects: [{ project: "agents", count: DONE.length }] };
    } else if (u.indexOf("/api/overview") === 0) {
      body = { agents: [], counts: { queue: 0 } };
    } else if (u.indexOf("/api/artifacts") === 0) {
      body = { items: [], next: null, total: 0 };
    }
    return Promise.resolve({ ok: true, status: 200,
      json: function () { return Promise.resolve(body); },
      text: function () { return Promise.resolve(JSON.stringify(body)); } });
  };
})();
</script>
""" % (json.dumps(QUEUE), json.dumps(DONE))

PROBE = r"""
<script>
setTimeout(function () {
  try { if (typeof showPanel === "function") showPanel("history"); } catch (e) {}
}, 400);
setTimeout(function () {
  var out = { errors: [] };
  try {
    function rect(el) {
      if (!el) return null;
      var r = el.getBoundingClientRect();
      return { top: r.top, bottom: r.bottom, left: r.left, right: r.right,
               width: r.width, height: r.height };
    }
    var review = document.querySelector("#history-review");
    var reviewList = document.querySelector("#review-list");
    var doneList = document.querySelector("#history-list");
    var reviewItems = Array.prototype.slice.call(
      document.querySelectorAll("#history-review li.q-item"));
    var doneItems = Array.prototype.slice.call(
      document.querySelectorAll("#history-list li.q-item"));
    out.review = rect(review);
    out.reviewList = rect(reviewList);
    out.doneList = rect(doneList);
    out.reviewIds = reviewItems.map(function (el) {
      return String(el.textContent || "").replace(/\s+/g, " ").trim();
    });
    out.doneIds = doneItems.map(function (el) {
      return String(el.title || el.textContent || "").replace(/\s+/g, " ").trim();
    });
    out.reviewBeforeDone = !!(review && doneList &&
      (review.compareDocumentPosition(doneList) & Node.DOCUMENT_POSITION_FOLLOWING));
    var bad = 0;
    var items = reviewItems.concat(doneItems);
    for (var i = 1; i < items.length; i++) {
      var prev = items[i - 1].getBoundingClientRect();
      var cur = items[i].getBoundingClientRect();
      if (cur.top < prev.bottom - 0.5) bad++;
    }
    out.adjacentOverlaps = bad;
    var listOverlap = 0;
    if (reviewList && doneList) {
      var rl = reviewList.getBoundingClientRect();
      var dl = doneList.getBoundingClientRect();
      listOverlap = Math.max(0, rl.bottom - dl.top);
      // Also test every review item against every done item.
      reviewItems.forEach(function (a) {
        doneItems.forEach(function (b) {
          var ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
          if (ra.bottom > rb.top + 0.5 && rb.bottom > ra.top + 0.5) bad++;
        });
      });
    }
    out.listOverlapPx = listOverlap;
    out.adjacentOverlaps = bad;
    out.scroll = document.querySelector("#history") ? {
      height: document.querySelector("#history").clientHeight,
      scrollHeight: document.querySelector("#history").scrollHeight
    } : null;
  } catch (e) { out.errors.push(String(e && e.stack || e)); }
  var pre = document.createElement("pre");
  pre.id = "overlapcheck";
  pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
}, 1800);
</script>
"""


def run(browser, size):
    source = open(INDEX, encoding="utf-8").read()
    source = source.replace("</head>", "<script>" + SEED + "</script>\n"
                            + STUB + "\n</head>")
    source = source.replace("</body>", PROBE + "\n</body>")
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False,
                                     encoding="utf-8") as fh:
        fh.write(source)
        path = fh.name
    try:
        proc = panel_chrome.run(
            browser,
            ["--headless", "--no-sandbox", "--disable-gpu",
             "--disable-dev-shm-usage", "--virtual-time-budget=5000",
             "--window-size=" + size, "--dump-dom", "file://" + path],
            timeout=120)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    match = re.search(r'<pre id="overlapcheck">(.*?)</pre>', proc.stdout, re.S)
    if not match:
        raise SystemExit("no overlap probe output at " + size + "\n"
                         + (proc.stderr or "")[-800:])
    return json.loads(html.unescape(match.group(1)))


def main():
    browser = panel_chrome.find_chromium()
    if not browser:
        print("SKIP: no Chromium on this host")
        return 0
    if not os.path.exists(INDEX):
        print("SKIP: no panel at " + INDEX)
        return 0
    failures = []
    for size in SIZES:
        report = run(browser, size)
        review = report.get("review") or {}
        done = report.get("doneList") or {}
        if report["errors"]:
            failures.append(size + " probe errors: " + json.dumps(report["errors"]))
        if len(report["reviewIds"]) != len(REVIEWS):
            failures.append(size + " review missing: " + json.dumps(report["reviewIds"]))
        if len(report["doneIds"]) != len(DONE):
            failures.append(size + " done missing: " + json.dumps(report["doneIds"]))
        if set(report["reviewIds"]) & set(report["doneIds"]):
            failures.append(size + " review ids leaked into done list")
        if len(report["reviewIds"]) != len(set(report["reviewIds"])):
            failures.append(size + " duplicated review rows")
        if not report.get("reviewBeforeDone"):
            failures.append(size + " review block is not before done list")
        if (review.get("height") or 0) <= 0 or (done.get("height") or 0) <= 0:
            failures.append(size + " a row block collapsed: " + json.dumps(report))
        if report.get("listOverlapPx", 0) > 0.5:
            failures.append(size + " review list overlaps done list by "
                            + str(report["listOverlapPx"]) + "px")
        if report.get("adjacentOverlaps", 0):
            failures.append(size + " overlapping History rows: "
                            + str(report["adjacentOverlaps"]))
    if failures:
        print("FAIL: history review overlap\n- " + "\n- ".join(failures))
        return 1
    print("HISTORY OVERLAP OK: review block above done rows at " + ", ".join(SIZES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
