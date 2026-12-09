#!/usr/bin/env python3
"""Pass-8 fine-tune ladder: per-series LoRA and full fine-tuning across core TSFMs.

For each (key, method, series):
  1. Load fresh base weights via ``ModelHub.load`` (respecting registry ``max_context``,
     checkpoint ``min_context``, and requested device).
  2. Sample training windows strictly from the ``train`` split and fine-tune via
     ``tsfm_trl.training.ForecastTrainer``.
  3. Evaluate the adapted model on the ``test`` split under the exact pass-7 protocol
     (horizons 21,63; up to 32 rolling-origin test windows; stride = horizon).
  4. Append one JSONL row per (key, method, series) into
     ``<out>/<key>_<method>.jsonl`` with a sweep_evaluate-style ``{"meta": ...}``
     header line. Resumable: triples already present in the output file are skipped.

Examples::

    # Quick smoke (chronos-t5-small, lora, 2 series, 1 test window):
    python scripts/pass8/ft_ladder.py --demo

    # Full 34-series ladder for one (key, method) pair:
    python scripts/pass8/ft_ladder.py --keys chronos-t5-small --methods lora \\
        --series-dir ~/tsfm_data/standard --max-series 34 \\
        --out reports/pass8_ft --device cuda

    # Summarize one or more lane JSONLs:
    python scripts/pass8/ft_ladder.py --report reports/pass8_ft/chronos-t5-small_lora.jsonl
"""
from __future__ import annotations

import argparse
import collections
import gc
import json
import math
import os
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Air-gapped H100 environments commonly set TSFM_MODEL_DIR for git-cloned model
# directories; tsfm_trl.weights resolves local checkpoints from TSFM_WEIGHTS_ROOT.
if os.environ.get("TSFM_MODEL_DIR") and not os.environ.get("TSFM_WEIGHTS_ROOT"):
    os.environ["TSFM_WEIGHTS_ROOT"] = os.environ["TSFM_MODEL_DIR"]

DEFAULT_KEYS = (
    "chronos-t5-small,chronos-2,ttm-r2,timesfm-2.5-200m,patchtst-fm-r2"
)
DEFAULT_METHODS = "lora,full"
DEFAULT_HORIZONS = "21,63"


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def jnum(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def mean_finite(vals) -> float | None:
    xs = [float(v) for v in vals if jnum(v) is not None]
    return sum(xs) / len(xs) if xs else None


def git_sha(root: Path = REPO_ROOT) -> str:
    try:
        r = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    rev = root / "REVISION"
    if rev.exists():
        return rev.read_text().strip()[:12]
    return "?"


def probe_torch() -> dict:
    try:
        import torch

        cuda = bool(torch.cuda.is_available())
        gpu = torch.cuda.get_device_name(0) if cuda else None
        return {"torch": torch.__version__, "cuda": cuda, "gpu": gpu}
    except Exception as e:  # noqa: BLE001
        return {"torch": "?", "cuda": False, "gpu": str(e)[:80]}


def resolve_device(requested: str) -> str:
    if requested and requested != "auto":
        return requested
    try:
        import torch

        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:  # noqa: BLE001
        return "cpu"


def data_kind_of(path: Path) -> str:
    s = str(path)
    if path.is_dir():
        return "arena_dir"
    if s.endswith(".csv"):
        return "csv"
    if s.endswith((".parquet", ".pq")):
        return "parquet_file"
    return "in-memory"


def discover_series(series_dir: str | Path, max_series: int = 34) -> list[Path]:
    """Return sorted arena directories (or flat CSV/parquet files) from ``series_dir``."""
    base = Path(str(series_dir)).expanduser()
    if not base.exists():
        raise SystemExit(f"FATAL: --series-dir does not exist: {base}")
    if base.is_file():
        return [base]
    arena_dirs = sorted(
        (
            p
            for p in base.iterdir()
            if p.is_dir()
            and ((p / "train.parquet").exists() or (p / "test.parquet").exists())
        ),
        key=lambda p: p.name,
    )
    if arena_dirs:
        found = arena_dirs
    else:
        found = sorted(
            (
                p
                for p in base.iterdir()
                if p.is_file() and p.suffix.lower() in (".csv", ".parquet", ".pq")
            ),
            key=lambda p: p.name,
        )
    if not found:
        raise SystemExit(
            f"FATAL: no arena series dirs or CSV/parquet files found in {base}"
        )
    if max_series and max_series > 0:
        found = found[: int(max_series)]
    return found


def resolve_ctx(model, spec, requested_ctx: int, train_len: int, train_horizon: int) -> int:
    """Respect registry max_context, model min_context, alignment step, and train length."""
    max_ctx = int(getattr(spec, "max_context", 512) or 512)
    req = min(int(requested_ctx), max_ctx)
    min_ctx = int(getattr(model, "min_context", 0) or 0)
    if min_ctx and req < min_ctx:
        req = min(min_ctx, max_ctx)
    step = int(getattr(model, "ctx_step", 1) or 1)
    avail = max(1, int(train_len) - int(train_horizon))
    if req > avail:
        req = avail
    if step > 1 and req >= step:
        req = (req // step) * step
    return max(8, int(req))


def load_done_keys(path: Path, key_fields: tuple[str, ...]) -> set[tuple]:
    done: set[tuple] = set()
    if not path.exists():
        return done
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "meta" in rec:
            continue
        vals = []
        for f in key_fields:
            if f == "key":
                vals.append(rec.get("key") or rec.get("model"))
            else:
                vals.append(rec.get(f))
        if all(v is not None for v in vals):
            done.add(tuple(vals))
    return done


def build_lane_meta(
    *,
    key: str,
    method: str,
    series_paths: list[Path],
    horizons: tuple[int, ...],
    max_windows: int,
    ctx: int,
    seed: int,
    device: str,
    torch_info: dict,
    extra: dict | None = None,
) -> dict:
    meta = {
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
        "machine": socket.gethostname(),
        "code_sha": git_sha(),
        "python": sys.version.split()[0],
        "interpreter": os.path.abspath(sys.executable),
        "torch": torch_info,
        "series": [p.name for p in series_paths],
        "data_kinds": sorted({data_kind_of(p) for p in series_paths}),
        "horizons": [int(h) for h in horizons],
        "spans": "test",
        "max_windows": int(max_windows),
        "ctx": int(ctx),
        "seed": int(seed),
        "device": device,
        "key": key,
        "method": method,
        "peft": method,
    }
    if extra:
        meta.update(extra)
    return meta


def open_lane_file(path: Path, meta: dict, fresh: bool):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "w" if fresh else "a"
    fh = path.open(mode)
    if fh.tell() == 0:
        fh.write(json.dumps({"meta": meta}, default=float) + "\n")
        fh.flush()
    return fh


def _load_vendor_weights(model, checkpoint: str, device: str) -> None:
    """Ensure vendor-fit checkpoints (e.g., Chronos-2) are loaded onto ``model`` before eval."""
    if not checkpoint:
        return
    p = Path(checkpoint)
    if p.is_dir():
        model.load_finetuned(str(p))
        return
    from tsfm_trl.training.checkpoints import load_ckpt

    obj = load_ckpt(p, map_location=device)
    state = obj.get("model", obj) if isinstance(obj, dict) else obj
    module = model.trainable()
    if module is None:
        raise RuntimeError(f"{getattr(model, 'key', '?')}: vendor_fit produced no trainable module")
    module.load_state_dict(state, strict=True)
    module.eval()


def _free_memory() -> None:
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001
        pass


def run_one_series(
    *,
    key: str,
    method: str,
    series_path: Path,
    horizons: tuple[int, ...],
    max_windows: int,
    ctx: int,
    budget: str,
    steps: int | None,
    epochs: int | None,
    n_windows: int | None,
    train_stride: int,
    lr: float | None,
    bs: int,
    eval_batch: int,
    lora_r: int,
    amp: str,
    seed: int,
    device: str,
    remaining_seconds: float,
    keep_ckpts: bool,
    ckpt_root: Path,
    code_sha: str,
    extra_row: dict | None = None,
) -> dict:
    from tsfm_trl import ForecastTrainer, ModelHub, TrainingConfig
    from tsfm_trl.data.series import SeriesDataset, train_windows
    from tsfm_trl.eval.evaluate import forecast_eval
    from tsfm_trl.model.registry import default_registry

    reg = default_registry()
    spec = reg.get(key)
    ds = SeriesDataset.load(series_path)
    train_horizon = max(int(h) for h in horizons)

    row = {
        "key": key,
        "model": key,
        "method": method,
        "series": ds.name,
        "status": "failed",
        "train_seconds": 0.0,
        "eval_seconds": 0.0,
        "trainable_params": 0,
        "train_steps": 0,
        "train_windows": 0,
        "first_loss": None,
        "final_loss": None,
        "mase": None,
        "rmse": None,
        "dir_acc": None,
        "by_horizon": {},
        "rows": [],
        "ctx": int(ctx),
        "horizons": [int(h) for h in horizons],
        "max_windows": int(max_windows),
        "seed": int(seed),
        "device": device,
        "budget": budget,
        "split_end": None,
        "data_kind": (ds.meta or {}).get("data_kind"),
        "data_hash": (ds.meta or {}).get("data_hash"),
        "machine": socket.gethostname(),
        "code_sha": code_sha,
        "error": "",
    }
    if extra_row:
        row.update(extra_row)

    tmp_dir: Path | None = None
    model = None
    try:
        if keep_ckpts:
            ckpt_dir = ckpt_root
            ckpt_dir.mkdir(parents=True, exist_ok=True)
        else:
            tmp_dir = Path(tempfile.mkdtemp(prefix=f"pass8_{key}_{method}_"))
            ckpt_dir = tmp_dir

        model = ModelHub.load(
            key,
            device=device,
            amp=amp,
            batch=eval_batch,
            ctx_cap=spec.max_context,
            seed=seed,
        )
        eff_ctx = resolve_ctx(model, spec, ctx, len(ds.split("train")), train_horizon)
        row["ctx"] = eff_ctx

        cfg = TrainingConfig(
            ctx=eff_ctx,
            horizon=train_horizon,
            budget=budget,
            split="train",
            steps=steps,
            epochs=epochs,
            n_windows=n_windows,
            lr=lr,
            bs=bs,
            amp=amp,
            device=device,
            seed=seed,
            peft=method,
            lora_r=lora_r,
            out_dir=str(ckpt_dir),
            tag=f"{key}_{method}_{ds.name}",
            max_seconds=max(0.0, float(remaining_seconds)),
        )
        req_train_win = cfg.eff_n_windows()
        tr_wins, tr_info = train_windows(
            ds,
            train_horizon,
            eff_ctx,
            split="train",
            stride=train_stride,
            max_windows=req_train_win,
            seed=seed,
        )
        row["split_end"] = tr_info.get("split_end")

        t_train = time.time()
        res = ForecastTrainer(model, cfg).fit({"windows": tr_wins, "info": tr_info})
        row["train_seconds"] = round(time.time() - t_train, 2)
        row["trainable_params"] = int(res.trainable_parameters or 0)
        row["train_steps"] = int(res.steps or 0)
        row["train_windows"] = int(res.n_windows or len(tr_wins))
        row["first_loss"] = jnum(res.first_loss)
        row["final_loss"] = jnum(res.final_loss)
        if res.device:
            row["device"] = res.device

        if res.status not in ("ok", "smoke"):
            row["status"] = res.status or "failed"
            row["error"] = (res.reason or f"train status={res.status}")[:400]
            return row

        # Vendor trainers (e.g., Chronos-2) train on an internal pipeline copy and save
        # the adapted state to res.checkpoint; load it onto `model` before evaluation.
        if getattr(model, "loss_kind", None) == "vendor" and res.checkpoint:
            _load_vendor_weights(model, res.checkpoint, row["device"])

        model.adaptation = f"ft_{method}"
        t_eval = time.time()
        ev_rows = forecast_eval(
            model,
            ds,
            horizons=horizons,
            spans=("test",),
            ctx=eff_ctx,
            max_windows=max_windows,
            batch=eval_batch,
            seed=seed,
        )
        row["eval_seconds"] = round(time.time() - t_eval, 2)
        for er in ev_rows:
            er["model_key"] = key
            er["method"] = method
            er["machine"] = row["machine"]
            er["code_sha"] = code_sha

        by_h = {}
        for er in ev_rows:
            h_str = str(int(er["horizon"]))
            by_h[h_str] = {
                "mase": jnum(er.get("mase")),
                "rmse": jnum(er.get("rmse")),
                "mae": jnum(er.get("mae")),
                "dir_acc": jnum(er.get("dir_acc")),
                "crps": jnum(er.get("crps")),
                "wql": jnum(er.get("wql")),
                "n_windows": int(er.get("n_windows", 0)),
                "ctx": int(er.get("ctx", eff_ctx)),
            }

        row["by_horizon"] = by_h
        row["rows"] = ev_rows
        row["mase"] = mean_finite(er.get("mase") for er in ev_rows)
        row["rmse"] = mean_finite(er.get("rmse") for er in ev_rows)
        row["dir_acc"] = mean_finite(er.get("dir_acc") for er in ev_rows)
        row["status"] = "ok"
        if keep_ckpts and res.checkpoint:
            row["checkpoint"] = str(res.checkpoint)
    except Exception as e:  # noqa: BLE001
        row["status"] = "failed"
        row["error"] = f"{type(e).__name__}: {e}"[:400]
    finally:
        if model is not None and hasattr(model, "close"):
            try:
                model.close()
            except Exception:  # noqa: BLE001
                pass
        del model
        _free_memory()
        if tmp_dir is not None and tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
    return row


def summarize_jsonl(report_spec: str, group_by_shots: bool = False) -> int:
    """Print a compact summary table for one or more pass-8 FT/few-shot JSONL files."""
    files: list[Path] = []
    for raw in [x.strip() for x in str(report_spec).split(",") if x.strip()]:
        p = Path(raw).expanduser()
        if p.is_dir():
            files.extend(sorted(p.glob("*.jsonl")))
        elif p.exists():
            files.append(p)
        else:
            log(f"WARNING: report input not found: {p}")
    if not files:
        print("No JSONL files found to summarize.")
        return 1

    groups: dict[tuple, list[dict]] = collections.defaultdict(list)
    for f in files:
        for line in f.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "meta" in rec:
                continue
            k = rec.get("key") or rec.get("model") or "?"
            m = rec.get("method") or "?"
            if group_by_shots:
                gk = (k, m, int(rec.get("shots", 0)))
            else:
                gk = (k, m)
            groups[gk].append(rec)

    def fmt(vals, digits: int = 3) -> str:
        xs = [float(v) for v in vals if jnum(v) is not None]
        return f"{statistics.median(xs):.{digits}f}" if xs else "-"

    header = (
        "| key | method | shots | ok/tot | med_train_s | tot_train_s | trainable_params | med_mase | med_rmse | med_dir_acc |"
        if group_by_shots
        else "| key | method | ok/tot | med_train_s | tot_train_s | trainable_params | med_mase | med_rmse | med_dir_acc |"
    )
    sep = (
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"
        if group_by_shots
        else "|---|---|---:|---:|---:|---:|---:|---:|---:|"
    )
    print(f"# Pass-8 {'Few-Shot' if group_by_shots else 'Fine-Tune'} Report ({len(files)} file(s))")
    print()
    print(header)
    print(sep)
    for gk in sorted(groups):
        recs = groups[gk]
        ok = [r for r in recs if r.get("status") == "ok"]
        t_vals = [r.get("train_seconds") for r in ok if jnum(r.get("train_seconds")) is not None]
        tot_t = sum(float(v) for v in t_vals)
        p_vals = [r.get("trainable_params") for r in ok if r.get("trainable_params")]
        params = f"{int(statistics.median(p_vals)):,}" if p_vals else "-"
        if group_by_shots:
            k, m, sh = gk
            print(
                f"| `{k}` | {m} | {sh} | {len(ok)}/{len(recs)} | "
                f"{fmt(t_vals, 2)} | {tot_t:.1f} | {params} | "
                f"{fmt([r.get('mase') for r in ok])} | "
                f"{fmt([r.get('rmse') for r in ok])} | "
                f"{fmt([r.get('dir_acc') for r in ok])} |"
            )
        else:
            k, m = gk
            print(
                f"| `{k}` | {m} | {len(ok)}/{len(recs)} | "
                f"{fmt(t_vals, 2)} | {tot_t:.1f} | {params} | "
                f"{fmt([r.get('mase') for r in ok])} | "
                f"{fmt([r.get('rmse') for r in ok])} | "
                f"{fmt([r.get('dir_acc') for r in ok])} |"
            )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Pass-8 fine-tune ladder (LoRA / full) with pass-7 test evaluation."
    )
    ap.add_argument("--keys", default=DEFAULT_KEYS, help="comma-separated model keys")
    ap.add_argument("--methods", default=DEFAULT_METHODS, help="comma-separated peft methods (lora,full)")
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
        default="reports/pass8_ft",
        help="output dir (writes <out>/<key>_<method>.jsonl) or single .jsonl path",
    )
    ap.add_argument("--horizons", default=DEFAULT_HORIZONS, help="evaluation horizons")
    ap.add_argument("--max-windows", type=int, default=32, help="test split eval windows (pass-7 = 32)")
    ap.add_argument("--ctx", type=int, default=256, help="requested context length (clamped/aligned to registry)")
    ap.add_argument("--budget", default="fs64", choices=("fs16", "fs64", "full", "custom"))
    ap.add_argument("--steps", type=int, default=None, help="override training steps")
    ap.add_argument("--epochs", type=int, default=None, help="override training epochs")
    ap.add_argument("--n-windows", type=int, default=None, help="override train window count")
    ap.add_argument("--train-stride", type=int, default=1, help="stride for sampling train windows")
    ap.add_argument("--lr", type=float, default=None, help="override learning rate")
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
        help="smoke mode: chronos-t5-small, lora, 2 series, 1 test window, 2 steps (GPU if present else CPU)",
    )
    ap.add_argument("--fresh", action="store_true", help="overwrite output JSONL instead of resuming")
    ap.add_argument("--keep-ckpts", action="store_true", help="retain saved checkpoints on disk")
    ap.add_argument("--report", default="", help="summarize JSONL file(s) or directory and exit")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.report:
        return summarize_jsonl(args.report, group_by_shots=False)

    if args.demo:
        args.keys = "chronos-t5-small"
        args.methods = "lora"
        args.max_series = 2
        args.max_windows = 1
        args.steps = 2
        args.n_windows = 4
        if not Path(args.series_dir).expanduser().exists():
            args.series_dir = str(REPO_ROOT / "data" / "open")

    keys = [k.strip() for k in args.keys.split(",") if k.strip()]
    methods = [m.strip() for m in args.methods.split(",") if m.strip()]
    horizons = tuple(int(h.strip()) for h in args.horizons.split(",") if h.strip())
    series_paths = discover_series(args.series_dir, args.max_series)

    device = resolve_device(args.device)
    torch_info = probe_torch()
    code_sha = git_sha()
    out_path = Path(args.out).expanduser()
    single_file = out_path.suffix == ".jsonl" and len(keys) == 1 and len(methods) == 1
    out_dir = out_path.parent if out_path.suffix == ".jsonl" else out_path
    ckpt_root = out_dir / "ckpts"

    t_start = time.time()
    n_ok = n_fail = n_skip = 0

    for key in keys:
        for method in methods:
            lane_file = out_path if single_file else (out_dir / f"{key}_{method}.jsonl")
            done = set() if args.fresh else load_done_keys(lane_file, ("key", "method", "series"))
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
                    "budget": args.budget,
                    "steps": args.steps,
                    "epochs": args.epochs,
                    "n_train_windows": args.n_windows,
                    "train_horizon": max(horizons),
                    "train_stride": args.train_stride,
                    "lr": args.lr,
                    "bs": args.bs,
                    "lora_r": args.lora_r,
                    "amp": args.amp,
                    "demo": bool(args.demo),
                    "protocol": "pass8_ft",
                },
            )
            fh = open_lane_file(lane_file, meta, fresh=args.fresh)
            log(f"== {key} [{method}] -> {lane_file} ({len(series_paths)} series, {len(done)} done, device={device})")
            try:
                for idx, sp in enumerate(series_paths, 1):
                    elapsed = time.time() - t_start
                    if args.max_runtime > 0 and elapsed >= args.max_runtime:
                        log(f"  STOP: --max-runtime {args.max_runtime:.0f}s reached ({elapsed:.1f}s)")
                        break
                    series_name = sp.stem if sp.is_file() else sp.name
                    if (key, method, series_name) in done:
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
                        budget=args.budget,
                        steps=args.steps,
                        epochs=args.epochs,
                        n_windows=args.n_windows,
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
                    )
                    fh.write(json.dumps(row, default=float) + "\n")
                    fh.flush()
                    done.add((key, method, row["series"]))
                    if row["status"] == "ok":
                        n_ok += 1
                        log(
                            f"  [{idx:02d}/{len(series_paths)}] {row['series']:24s} ok "
                            f"train={row['train_seconds']:5.1f}s eval={row['eval_seconds']:5.1f}s "
                            f"params={row['trainable_params']:,} mase={row['mase']} "
                            f"rmse={row['rmse']} dir_acc={row['dir_acc']}"
                        )
                    else:
                        n_fail += 1
                        log(
                            f"  [{idx:02d}/{len(series_paths)}] {row['series']:24s} "
                            f"{row['status'].upper()} {row['error'][:120]}"
                        )
            finally:
                fh.close()

    log(f"done in {time.time() - t_start:.1f}s: ok={n_ok} failed={n_fail} skipped={n_skip}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
