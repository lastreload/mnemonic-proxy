#!/usr/bin/env python3
# Author: Maurizio Verde — LastReload
"""Misura (sola lettura) di che cosa consegna `mode=output` (misura e proposta, nessun cambio di comportamento).

Per ogni evento `recall` del giornale con `id` e `mode=output`:
  - id di un'uscita (`r…`): la risposta è un PUNTATORE all'id della chiamata (`a…`), `results` vuoto;
  - id di argomenti (`a…`): la risposta elenca le uscite collegate, ciascuna accorciata a 700
    caratteri da `recall2._short`.
Si confronta quanto il modello ha ricevuto con la lunghezza reale del testo in archivio.

    python3 measure_output_mode.py <journal.jsonl> <archive.sqlite>

Non scrive nulla: l'archivio è aperto con mode=ro.
"""
from __future__ import annotations

import json
import sqlite3
import sys


def main(jpath: str, dbpath: str) -> None:
    db = sqlite3.connect("file:%s?mode=ro" % dbpath, uri=True)
    ev = [json.loads(l) for l in open(jpath, encoding="utf-8")]
    rec = [e for e in ev if e.get("event") == "recall"]
    ptr, exc, other = [], [], []
    for e in rec:
        a = e.get("args")
        if isinstance(a, str):
            try:
                a = json.loads(a)
            except ValueError:
                a = {}
        a = a if isinstance(a, dict) else {}
        rid = str(a.get("id") or "")
        if not rid or str(a.get("mode") or "") not in ("output", "uscita"):
            continue
        row = db.execute("SELECT role, length(content), tokens FROM archive WHERE rid=?", (rid,)).fetchone()
        role, n, tok = row if row else (None, None, None)
        got = int(e.get("chars") or 0)
        if role == "tool":          # id d'uscita -> puntatore
            # il testo vero di quell'uscita, che il puntatore NON contiene
            ptr.append((rid, n or 0, got, e.get("results") or []))
        elif role == "assistant-tool-args":
            # uscite collegate a questi argomenti: sono accorciate a 700 caratteri l'una
            full = sum(int(r.get("tokens") or 0) for r in (e.get("results") or []))
            tot = 0
            for r in (e.get("results") or []):
                rr = db.execute("SELECT length(content) FROM archive WHERE rid=?", (r.get("rid"),)).fetchone()
                tot += (rr[0] if rr else 0)
            exc.append((rid, tot, got, len(e.get("results") or []), full))
        else:
            other.append((rid, role, n, got))
    print("recall totali: %d; con id e mode=output: %d" % (len(rec), len(ptr) + len(exc) + len(other)))
    print("\n[A] id di un'uscita -> PUNTATORE (nessun testo d'archivio)")
    print("  chiamate: %d" % len(ptr))
    if ptr:
        print("  caratteri della risposta: min %d, max %d, medio %.1f"
              % (min(p[2] for p in ptr), max(p[2] for p in ptr), sum(p[2] for p in ptr) / len(ptr)))
        print("  `results` sempre vuoto: %s" % all(not p[3] for p in ptr))
        print("  caratteri in archivio dietro quegli id: %d (mai consegnati per questa via)"
              % sum(p[1] for p in ptr))
        print("  distinti: %d id, %d caratteri" % (len({p[0] for p in ptr}),
                                                   sum(dict((p[0], p[1]) for p in ptr).values())))
    print("\n[B] id di argomenti -> uscite collegate, accorciate a 700 caratteri")
    print("  chiamate: %d" % len(exc))
    for rid, tot, got, k, _ in exc:
        print("  id=%s: %d uscite collegate, %d caratteri in archivio, %d consegnati (%.1f%%)"
              % (rid, k, tot, got, 100.0 * got / tot if tot else 0.0))
    if exc:
        t, g = sum(x[1] for x in exc), sum(x[2] for x in exc)
        print("  totale: %d caratteri in archivio, %d consegnati (%.1f%%)" % (t, g, 100.0 * g / t if t else 0.0))
    if other:
        print("\n[C] altri ruoli: %s" % other)
    db.close()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
