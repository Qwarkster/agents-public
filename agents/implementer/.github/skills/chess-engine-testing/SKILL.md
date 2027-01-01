---
name: chess-engine-testing
description: Chess rules and Stockfish UCI adapter testing - perft vectors, FEN/SAN/PGN round-trip, illegal-move rejection, recorded-UCI fixtures, bounded queues, pinned-engine smoke.
when-to-load: Before changing or reviewing chess rules, FEN/SAN/PGN, perft, UCI adapter, engine queues or tools/smoke-engine.sh in chess-trainer.
inputs: chess-trainer checkout at the task head; optional vendor/stockfish/stockfish or CHESS_ENGINE_PATH; tests/fixtures/uci transcripts.
outputs: local gate and targeted unittest commands with result lines; failing test names; smoke SKIP or SMOKE OK line.
provenance: msg_17985822161978d3c75; proven at chess-trainer 2a6286e5a154f09a853b10b3672a862f95992797 (2026-12-29)
---
# Chess rules and engine testing
Pure rules live in `server/chess/` (zero I/O), engine I/O in `server/engine/`; never mix them. New regression test: `shared/skills/programming/python-test-slice/SKILL.md`.

## 0. Local gate (zero install)
```sh
python3 -m unittest discover -s tests -v    # 118 tests OK at the cited head
```

## 1. Rules: perft, FEN, SAN/PGN, illegal moves
```sh
python3 -m unittest tests.test_chess_rules -v    # 32 tests OK
python3 -m unittest tests.test_chess_san_pgn -v  # 16 tests OK
```

- Perft (`tests/test_chess_rules.py:25`, `server/chess/perft.py`): startpos depth 1-4 = 20/400/8902/197281;
  Kiwipete 1-3 = 48/2039/97862; positions 3-5 depth 3-4 = 43238/62379/89890; `perft_divide` sums
  to perft; `board.fen()` unchanged. Any movegen change must keep all vectors green.
- FEN/SAN/PGN/illegal: `Board(fen)` rejects malformed ranks/pieces, missing/duplicate kings, bad
  castling/en-passant squares, opposite check and CR/LF; `board.fen()` round-trips. Serialize then
  parse preserves moves/headers; comments/variations strip; per-game errors isolate; bad moves
  raise. `parse_uci`/`push_uci` raise `IllegalMove` on illegal or injected UCI
  (`^[a-h][1-8][a-h][1-8][qrbn]?$`), `InvalidFen` on bad FEN; re-validate every client or engine
  FEN/move through `Board` before `position`/`go`.

## 2. UCI adapter and bounded queues (no engine needed)
```sh
python3 -m unittest tests.test_engine_uci -v      # 16 tests OK
python3 -m unittest tests.test_engine_manager -v  # 17 tests OK
```

- Fixture: `tests/fixtures/uci/fake_engine.py` + `transcripts/` (Stockfish-19 shaped `uci`/`uciok`/
  `info`); env switches force timeout, hang/kill, crash, cancel; `FAKE_UCI_LOG` logs commands;
  failure modes in `tests/fixtures/uci/README.md`.
- Contract (`server/engine/uci.py`, `manager.py`): fixed argv `[binary]`, `shell=False`, minimal
  env; whitelist only (`Threads` 1-2, `Hash` 1-256, `Skill Level` 0-20, `UCI_Elo` 1320-3190,
  `MultiPV` 1-5, `Move Overhead` 0-5000); handshake 10 s; `go` timeout 60 s -> `stop` -> SIGTERM
  -> SIGKILL; crash or `CRITICAL ERROR` respawns; one play + one analysis pool, FIFO queues max
  4 each (429 when full), `MAX_ANALYSIS_JOBS=256`; `quit` reaps; smoke checks orphans.

## 3. Pinned Stockfish and real-engine smoke
```sh
tools/install-stockfish.sh   # sf_19; archive sha256 9defc0d4...e03611f, binary 0f83d24c...c12da19
tools/smoke-engine.sh        # SKIP exit 0 without a binary; else legal bestmove, SMOKE OK
```

- Smoke searches depth 10 from startpos and after `e2e4 e7e5`, requires depth >= 10, fails on an
  illegal bestmove or leaked process; `CHESS_ENGINE_PATH` or gitignored
  `vendor/stockfish/stockfish` selects the binary. Unit tests need no Stockfish; paste the SKIP
  line when absent.

Example: change movegen in `server/chess/board.py` -> `python3 -m unittest tests.test_chess_rules -v`
-> `python3 -m unittest discover -s tests -v` -> `tools/smoke-engine.sh` -> paste commands/results.
