#!/usr/bin/env python3
"""GIFT-Eval M4 (domain Econ/Fin) -> arena_dir parquet+meta, 80/20 self-split.

Contamination probe input for pass-8: M4 is a heavily pre-trained-on classic
benchmark. Running our models on it under the same protocol lets us compare
ranks vs the clean finance arena (paper ch4.3/6.4 leakage thread).
"""
from __future__ import annotations

import argparse
import json
import pathlib

import pandas as pd

M4 = ["m4_yearly", "m4_quarterly", "m4_monthly", "m4_weekly", "m4_daily", "m4_hourly"]
CTX_MIN = 320  # >= 256 ctx + horizon headroom at h=63


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--src", default=str(pathlib.Path.home() / "tsfm_data/GIFT-Eval"))
    p.add_argument("--out", default=str(pathlib.Path.home() / "tsfm_data/gift_m4"))
    p.add_argument("--per-freq", type=int, default=25)
    p.add_argument("--min-points", type=int, default=CTX_MIN)
    a = p.parse_args()

    from datasets import load_from_disk  # envs/core

    made = 0
    for freq in M4:
        d = pathlib.Path(a.src) / freq
        if not (d / "state.json").exists():
            print(f"skip {freq}: not downloaded")
            continue
        ds = load_from_disk(str(d))
        if hasattr(ds, "keys") and hasattr(ds, "values"):
            table = ds["train"] if "train" in ds else next(iter(ds.values()))
        else:
            table = ds
        rows = table.to_pandas()
        n = 0
        for i, r in rows.iterrows():
            if n >= a.per_freq:
                break
            tgt = list(r["target"])
            tgt = [float(x) for x in tgt if x is not None and x == x]
            if len(tgt) < a.min_points:
                continue
            tr, te = int(len(tgt) * 0.8), len(tgt)
            sdir = pathlib.Path(a.out) / f"std_fe_{freq}_s{n:02d}"
            sdir.mkdir(parents=True, exist_ok=True)
            pd.DataFrame({"target": [tgt[:tr]]}).to_parquet(sdir / "train.parquet")
            pd.DataFrame({"target": [tgt[tr:]]}).to_parquet(sdir / "validation.parquet")
            pd.DataFrame({"target": [tgt[tr:]]}).to_parquet(sdir / "test.parquet")
            (sdir / "meta.json").write_text(json.dumps({
                "series": sdir.name, "family": "finance_external",
                "class": "econfin_m4", "freq": freq, "origin": "GIFT-Eval M4 (Salesforce/GiftEval)",
                "license": "see GIFT-Eval repo", "n_points": len(tgt),
                "split": "self 80/20 (probe only; NOT the paper 101-series protocol)",
            }))
            n += 1
            made += 1
        print(f"{freq}: {n} series")
    print("total", made)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
