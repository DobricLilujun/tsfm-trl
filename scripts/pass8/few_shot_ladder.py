#!/usr/bin/env python3
"""Pass-8 few-shot LoRA ladder: sweep training windows per series (k = 8, 32, 128).

Shares the exact training/evaluation/provenance skeleton of ``ft_ladder.py``:
  - method = ``lora`` (default; overridable via ``--method``)
  - ``--shots 8,32,128`` training windows sampled strictly inside the ``train`` split
    (with ``--train-stride 1`` so 1510-point train splits yield >= 128 distinct windows)
  - test evaluation follows pass-7 protocol (horizons 21,63; up to 32 test windows)
  - incremental lane JSONL ``<out>/<key>_k<shots>.jsonl`` with sweep_evaluate-style
    ``{"meta": ...}`` header; resumable by skipping ``(key, shots, series)`` already present.

Examples::

    # Quick smoke (chronos-t5-small, lora, k=8, 2 series, 1 test window):
    python scripts/pass8/few_shot_ladder.py --demo

    # Full 34-series few-shot sweep for one key:
    python scripts/pass8/few_shot_ladder.py --keys chronos-t5-small \\
        --shots 8,32,128 --series-dir ~/tsfm_data/standard --max-series 34 \\
        --out reports/pass8_fewshot --device cuda

    # Summarize lane JSONLs:
    python scripts/pass8/few_shot_ladder.py --report reports/pass8_fewshot
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from ft_ladder import (  # noqa: E402
    DEFAULT_HORIZONS,
    DEFAULT_KEYS,
    REPO_ROOT,
    build_lane_meta,
    discover_series,
    git_sha,
    load_done_keys,
    log,
    open_lane_file,
    probe_torch,
    resolve_device,
    run_one_series,
    summarize_jsonl,
)

DEFAULT_SHOTS = "8,32,128"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Pass-8 few-shot LoRA ladder (shots = 8, 32, 128) with pass-7 test evaluation."
    )
    ap.add_argument("--keys", default=DEFAULT_KEYS, help="comma-separated model keys")
    ap.add_argument("--method", default="lora", help="adaptation method (default: lora)")
    ap.add_argument(
        "--shots",
        default=DEFAULT_SHOTS,
        help="comma-separated training window counts per series (default: 8,32,128)",
    )
    ap.add_argument(
        "--series-dir",
        default="~/tsfm_data/standard",
        help="directory of arena series subdirs (or CSV/parquet files)",
    )
    ap.add_argument(
        "--max-series",
        type=int,
        default=34,
        help="first N alphabetically sorted series (<=0 means all)",
    )
    ap.add_argument(
        "--out",
        default="reports/pass8_fewshot",
        help="output dir (writes <out>/<key>_k<shots>.jsonl) or single .jsonl path",
    )
    ap.add_argument("--horizons", default=DEFAULT_HORIZONS, help="evaluation horizons")
    ap.add_argument("--max-windows", type=int, default=32, help="test split eval windows (pass-7 = 32)")
    ap.add_argument("--ctx", type=int, default=256, help="requested context length (clamped/aligned to registry)")
    ap.add_argument(
        "--epochs",
        type=int,
        default=5,
        help="epochs over k shots when --steps is unset (steps = epochs * ceil(k / bs))",
    )
    ap.add_argument("--steps", type=int, default=None, help="fixed training steps override")
    ap.add_argument("--train-stride", type=int, default=1, help="stride for sampling k train windows")
    ap.add_argument("--lr", type=float, default=1e-5, help="learning rate")
    ap.add_argument("--bs", type=int, default=4, help="training minibatch size")
    ap.add_argument("--eval-batch", type=int, default=16, help="evaluation batch size")
    ap.add_argument("--lora-r", type=int, default=8, help="LoRA rank")
    ap.add_argument("--amp", default="fp32", choices=("fp32", "bf16", "fp16"))
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--device", default="auto", help="auto | cuda | cpu")
    ap.add_argument(
        "--max-runtime",
        type=float,
        default=0.0,
        help="wall-clock guard in seconds (0 = unlimited)",
    )
    ap.add_argument(
        "--demo",
        action="store_true",
        help="smoke mode: chronos-t5-small, lora, k=8, 2 series, 1 test window, 2 steps",
    )
    ap.add_argument("--fresh", action="store_true", help="overwrite output JSONL instead of resuming")
    ap.add_argument("--keep-ckpts", action="store_true", help="retain saved checkpoints on disk")
    ap.add_argument("--report", default="", help="summarize JSONL file(s) or directory and exit")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.report:
        return summarize_jsonl(args.report, group_by_shots=True)

    if args.demo:
        args.keys = "chronos-t5-small"
        args.method = "lora"
        args.shots = "8"
        args.max_series = 2
        args.max_windows = 1
        args.steps = 2
        if not Path(args.series_dir).expanduser().exists():
            args.series_dir = str(REPO_ROOT / "data" / "open")

    keys = [k.strip() for k in args.keys.split(",") if k.strip()]
    method = args.method.strip()
    shots_list = [int(s.strip()) for s in args.shots.split(",") if s.strip()]
    horizons = tuple(int(h.strip()) for h in args.horizons.split(",") if h.strip())
    series_paths = discover_series(args.series_dir, args.max_series)

    device = resolve_device(args.device)
    torch_info = probe_torch()
    code_sha = git_sha()
    out_path = Path(args.out).expanduser()
    single_file = out_path.suffix == ".jsonl" and len(keys) == 1 and len(shots_list) == 1
    out_dir = out_path.parent if out_path.suffix == ".jsonl" else out_path
    ckpt_root = out_dir / "ckpts"

    t_start = time.time()
    n_ok = n_fail = n_skip = 0

    for key in keys:
        for k_shots in shots_list:
            eff_steps = (
                int(args.steps)
                if args.steps is not None
                else max(1, int(args.epochs) * math.ceil(k_shots / max(1, int(args.bs))))
            )
            lane_file = out_path if single_file else (out_dir / f"{key}_k{k_shots}.jsonl")
            done = set() if args.fresh else load_done_keys(lane_file, ("key", "shots", "series"))
            meta = build_lane_meta(
                key=key,
                method=method,
                series_paths=series_paths,
                horizons=horizons,
                max_windows=args.max_windows,
                ctx=args.ctx,
                seed=args.seed,
                device=device,
                torch_info=torch_info,
                extra={
                    "shots": int(k_shots),
                    "budget": "custom",
                    "epochs": int(args.epochs) if args.steps is None else None,
                    "steps": eff_steps,
                    "n_train_windows": int(k_shots),
                    "train_horizon": max(horizons),
                    "train_stride": args.train_stride,
                    "lr": args.lr,
                    "bs": args.bs,
                    "lora_r": args.lora_r,
                    "amp": args.amp,
                    "demo": bool(args.demo),
                    "protocol": "pass8_fewshot",
                },
            )
            fh = open_lane_file(lane_file, meta, fresh=args.fresh)
            log(
                f"== {key} [{method} k={k_shots} steps={eff_steps}] -> {lane_file} "
                f"({len(series_paths)} series, {len(done)} done, device={device})"
            )
            try:
                for idx, sp in enumerate(series_paths, 1):
                    elapsed = time.time() - t_start
                    if args.max_runtime > 0 and elapsed >= args.max_runtime:
                        log(f"  STOP: --max-runtime {args.max_runtime:.0f}s reached ({elapsed:.1f}s)")
                        break
                    series_name = sp.stem if sp.is_file() else sp.name
                    if (key, int(k_shots), series_name) in done:
                        n_skip += 1
                        continue
                    rem = max(0.0, args.max_runtime - elapsed) if args.max_runtime > 0 else 0.0
                    row = run_one_series(
                        key=key,
                        method=method,
                        series_path=sp,
                        horizons=horizons,
                        max_windows=args.max_windows,
                        ctx=args.ctx,
                        budget="custom",
                        steps=eff_steps,
                        epochs=None,
                        n_windows=int(k_shots),
                        train_stride=args.train_stride,
                        lr=args.lr,
                        bs=args.bs,
                        eval_batch=args.eval_batch,
                        lora_r=args.lora_r,
                        amp=args.amp,
                        seed=args.seed,
                        device=device,
                        remaining_seconds=rem,
                        keep_ckpts=args.keep_ckpts,
                        ckpt_root=ckpt_root,
                        code_sha=code_sha,
                        extra_row={"shots": int(k_shots)},
                    )
                    fh.write(json.dumps(row, default=float) + "\n")
                    fh.flush()
                    done.add((key, int(k_shots), row["series"]))
                    if row["status"] == "ok":
                        n_ok += 1
                        log(
                            f"  [{idx:02d}/{len(series_paths)}] {row['series']:24s} k={k_shots:<3d} ok "
                            f"train={row['train_seconds']:5.1f}s eval={row['eval_seconds']:5.1f}s "
                            f"params={row['trainable_params']:,} mase={row['mase']} "
                            f"rmse={row['rmse']} dir_acc={row['dir_acc']}"
                        )
                    else:
                        n_fail += 1
                        log(
                            f"  [{idx:02d}/{len(series_paths)}] {row['series']:24s} k={k_shots:<3d} "
                            f"{row['status'].upper()} {row['error'][:120]}"
                        )
            finally:
                fh.close()

    log(f"done in {time.time() - t_start:.1f}s: ok={n_ok} failed={n_fail} skipped={n_skip}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
