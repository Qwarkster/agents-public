---
name: ascii-architecture-diagram
description: Draw a small ASCII diagram that names processes, stores, trust boundaries, arrow meaning and failure paths. Load when a design, handoff or doc page needs a system picture and no image tool is available.
when-to-load: A note, PR body or doc needs to show how parts connect, or a reviewer asks what talks to what.
inputs: The parts involved, the boundaries (host, sandbox, trust), the data crossing each link.
outputs: An ASCII diagram of at most 100 columns, a legend, and the out-of-scope list.
triggers:
  keywords: ["ascii diagram", "architecture diagram", "system picture"]
---

# ASCII architecture diagram

1. List the parts first as a plain list: processes, stores, external actors. Only
   draw what exists; a box that is a plan gets labelled "planned".
2. One box per process or store, one boundary line per trust edge (host, sandbox,
   network, human). Never draw a boundary you cannot name.
3. Name the payload on each arrow, not only the medium: "result.json",
   "message id", "HTTP 200 + JSON".
4. Mark failure paths: `-.->` for a path that can fail or is async, `-->` for the
   direct call. Say which arrows retry and which drop.
5. Keep it at most 100 columns so it renders in a terminal and a diff. ASCII only.
6. Put a legend under the diagram and list what is deliberately out of scope.

Example:

```text
          +-----------+  msg id   +-------------+
          | inbox db  |---------->| supervisor  |
          +-----------+           +------+------+
                                         |
                  run dir / result.json  |  (can fail -> dead letter)
                                         v
          +-----------+           +-------------+
          | runtime/  |<----------|   runner    |
          +-----------+   files   +-------------+

Legend: --> direct call; the runner path may fail and drop (dead letter).
Out of scope: external email transport, GitHub API internals.
```
