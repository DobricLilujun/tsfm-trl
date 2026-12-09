#!/usr/bin/env python3
"""GIFT-Eval M4 (domain Econ/Fin) -> arena_dir parquet+meta, 65/15/20 time split.

Contamination probe input for pass-8: M4 is a heavily pre-trained-on classic
benchmark. Running our models on it under the same protocol lets us compare
ranks vs the clean finance arena (paper ch4.3/6.4 leakage thread).
"""
from __future__ import annotations

import argparse
import json
import pathlib
import shutil

import numpy as np
import pandas as pd

M4 = ["m4_yearly", "m4_quarterly", "m4_monthly", "m4_weekly", "m4_daily", "m4_hourly"]
FREQ_MAP = {
    "m4_yearly": ("YS", "year"),
    "m4_quarterly": ("QS", "quarter"),
    "m4_monthly": ("MS", "month"),
    "m4_weekly": ("W", "week"),
    "m4_daily": ("D", "day"),
    "m4_hourly": ("h", "hour"),
}
CTX_MIN = 400  # >= 256 ctx + horizon headroom at h=63 across 65/15/20 split


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--src", default=str(pathlib.Path.home() / "tsfm_data/GiftEval"))
    p.add_argument("--out", default=str(pathlib.Path.home() / "tsfm_data/gift_m4"))
    p.add_argument("--per-freq", type=int, default=25)
    p.add_argument("--min-points", type=int, default=CTX_MIN)
    p.add_argument("--clean", action="store_true", help="remove existing output dirs first")
    a = p.parse_args()

    from datasets import load_from_disk  # envs/core

    out_root = pathlib.Path(a.out)
    if a.clean and out_root.exists():
        shutil.rmtree(out_root)
    out_root.mkdir(parents=True, exist_ok=True)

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
        pd_freq, freq_label = FREQ_MAP[freq]
        n = 0
        for _, r in rows.iterrows():
            if n >= a.per_freq:
                break
            raw = list(r["target"])
            vals = np.array([float(x) for x in raw if x is not None and x == x], dtype=np.float64)
            if len(vals) < a.min_points:
                continue
            start_ts = pd.Timestamp(r["start"]) if "start" in r and pd.notna(r["start"]) else pd.Timestamp("2000-01-01")
            try:
                ts = pd.date_range(start=start_ts, periods=len(vals), freq=pd_freq)
            except Exception:
                ts = pd.date_range(start="2000-01-01", periods=len(vals), freq=pd_freq)
            df = pd.DataFrame({"timestamp": ts, "close": vals})
            a_idx = int(len(df) * 0.65)
            b_idx = int(len(df) * 0.80)
            sdir = out_root / f"std_fe_{freq}_s{n:02d}"
            sdir.mkdir(parents=True, exist_ok=True)
            df.iloc[:a_idx].to_parquet(sdir / "train.parquet", index=False)
            df.iloc[a_idx:b_idx].to_parquet(sdir / "validation.parquet", index=False)
            df.iloc[b_idx:].to_parquet(sdir / "test.parquet", index=False)
            (sdir / "meta.json").write_text(json.dumps({
                "name": sdir.name,
                "series": sdir.name,
                "domain": "econfin_m4",
                "family": "finance_external",
                "task": "forecast",
                "frequency": freq_label,
                "target": "close",
                "n_obs": int(len(df)),
                "source": f"GIFT-Eval M4 ({freq})",
                "license": "open",
                "split": {
                    "train": [str(ts[0]), str(ts[a_idx - 1])],
                    "validation": [str(ts[a_idx]), str(ts[b_idx - 1])],
                    "test": [str(ts[b_idx]), str(ts[-1])],
                },
            }, indent=2))
            n += 1
            made += 1
        print(f"{freq}: {n} series")
    print("total", made)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
