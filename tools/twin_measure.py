#!/usr/bin/env python3
# Author: Maurizio Verde — LastReload
"""Measure the twin-protocol placeholder against the prose one, on a real archive.

For every masked block of a real `archive.sqlite` the tool rebuilds both forms of the placeholder — the prose
receipt the proxy writes today and the `<|mem …|>` marker of the twin protocol — and counts their tokens with the
tokenizer you pass (`--tokenizer`, a Hugging Face `tokenizer.json` or a Strata tokenizer pack). Without a
tokenizer it falls back to the estimated count (`chars_per_token`) and says so.

The archive is opened on a COPY: nothing is written to the file you point at, and the copy is where the fts5vocab
view of the FTS index (the source of the `key` terms) is created.

    python3 tools/twin_measure.py --db data/archive.sqlite --tokenizer /path/to/tokenizer.json
    python3 tools/twin_measure.py --db data/archive.sqlite --json
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxproxy import twin                                                   # noqa: E402
from ctxproxy.core import Config, Journal, Manager, Store, TokenCounter      # noqa: E402


def call_info_of(db, conv, idx):
    """The tool call that produced the block at (conv, idx), from the fileops register (name and path)."""
    row = db.execute("SELECT op, path FROM fileops WHERE conv=? AND idx=? LIMIT 1", (conv, idx)).fetchone()
    if not row:
        return None
    return {"name": row[0] or "?", "args": {"path": row[1] or ""}, "path": row[1] or "", "cmd": ""}


def measure(db_path: str, tokenizer: str | None, keywords: int, limit: int) -> dict:
    tmp = tempfile.mkdtemp(prefix="twin-measure-")
    try:
        copy = os.path.join(tmp, "archive.sqlite")
        shutil.copyfile(db_path, copy)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(db_path + suffix):
                shutil.copyfile(db_path + suffix, copy + suffix)
        store = Store(copy)
        cfg = Config(twin_keywords=keywords)
        tc = TokenCounter(cfg.chars_per_token, tokenizer or None)
        off = Manager(cfg, store, tc, Journal(None))
        on = Manager(cfg, store, tc, Journal(None))
        on.twin = twin.VERSION
        rows = store.db.execute(
            "SELECT m.rid, a.conv, a.idx, a.content, m.tokens FROM masks m JOIN archive a ON a.rid = m.rid "
            "WHERE a.role='tool' ORDER BY a.conv, a.idx").fetchall()
        if limit:
            rows = rows[:limit]
        out, prose_n, twin_n, index_n = [], [], [], []
        for rid, conv, idx, content, tokens in rows:
            info = call_info_of(store.db, conv, idx)
            a = off.out_placeholder(info, content or "", int(tokens or 0), rid)
            b = on.out_placeholder(info, content or "", int(tokens or 0), rid)
            keys = on.twin_keywords(rid, content or "")
            line = twin.index_line(rid, "tool", int(tokens or 0),
                                   on.twin_prov("tool", content or "", (info or {}).get("name", "")), keys)
            na, nb, ni = tc.count(a), tc.count(b), tc.count(line)
            prose_n.append(na)
            twin_n.append(nb)
            index_n.append(ni)
            out.append({"id": rid, "prose": na, "twin": nb, "index_line": ni, "keys": keys,
                        "block_tokens": int(tokens or 0)})
        store.db.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    def stats(xs):
        return {"n": len(xs), "total": sum(xs), "mean": round(statistics.fmean(xs), 1) if xs else 0,
                "median": statistics.median(xs) if xs else 0, "min": min(xs) if xs else 0,
                "max": max(xs) if xs else 0}

    return {"db": os.path.abspath(db_path), "tokenizer": tokenizer or "", "exact_count": tc.exact,
            "twin_keywords": keywords, "blocks": len(out),
            "prose_placeholder": stats(prose_n), "twin_placeholder": stats(twin_n), "index_line": stats(index_n),
            "saved_total": sum(prose_n) - sum(twin_n),
            "saved_share": round(1 - (sum(twin_n) / sum(prose_n)), 3) if sum(prose_n) else 0,
            "samples": out[:5]}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", required=True, help="path of a real archive.sqlite (opened on a copy, never written)")
    p.add_argument("--tokenizer", default="", help="Hugging Face tokenizer.json or Strata tokenizer pack")
    p.add_argument("--keywords", type=int, default=4, help="rare terms per placeholder (twin_keywords)")
    p.add_argument("--limit", type=int, default=0, help="measure at most this many blocks (0 = all)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    a = p.parse_args(argv)
    res = measure(a.db, a.tokenizer, a.keywords, a.limit)
    if a.json:
        json.dump(res, sys.stdout, ensure_ascii=False, indent=1, sort_keys=True)
        print()
        return 0
    print("archive            %s" % res["db"])
    print("token count        %s%s" % ("exact" if res["exact_count"] else "estimated (chars/token)",
                                       (" — " + res["tokenizer"]) if res["tokenizer"] else ""))
    print("masked tool blocks %d" % res["blocks"])
    for name in ("prose_placeholder", "twin_placeholder", "index_line"):
        s = res[name]
        print("%-18s total %7d  mean %6.1f  median %5.0f  min %3d  max %4d"
              % (name, s["total"], s["mean"], s["median"], s["min"], s["max"]))
    print("saved              %d tokens (%.1f%% of the prose form)"
          % (res["saved_total"], 100 * res["saved_share"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
