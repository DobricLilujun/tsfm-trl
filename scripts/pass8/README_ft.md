# Pass-8 Fine-Tune & Few-Shot Experiment Pack

Reproducible per-series fine-tuning (`lora` and `full`) and few-shot LoRA (`k = 8, 32, 128`)
ladders over the 5 core trainable TSFMs (`chronos-t5-small`, `chronos-2`, `ttm-r2`,
`timesfm-2.5-200m`, `patchtst-fm-r2`), evaluated on the exact pass-7 test split protocol
(`spans=("test",)`, `horizons=(21, 63)`, `max_windows=32`, `stride=horizon`).

## Files

| File | Purpose |
|---|---|
| `scripts/pass8/ft_ladder.py` | LoRA + full fine-tune ladder (`reports/pass8_ft/<key>_<method>.jsonl`), resumable, `--demo`, `--max-runtime`, `--report` |
| `scripts/pass8/few_shot_ladder.py` | LoRA few-shot ladder over `--shots 8,32,128` (`reports/pass8_fewshot/<key>_k<shots>.jsonl`), resumable, `--demo`, `--max-runtime`, `--report` |
| `scripts/pass8/run_ft_watson.sbatch` | 10-task Slurm array (`0..9` = 5 keys × 2 methods), `gpu:rtx_a6000:1`, 8 CPUs, 32G, 4h, module-free bash, resolves each key's env via `tsfm_trl.doctor`, prints `--report` to stdout |

## Exact Commands

### 1. Local / CPU-or-GPU Demo

```bash
python scripts/pass8/ft_ladder.py --demo
python scripts/pass8/few_shot_ladder.py --demo
```

Runs `chronos-t5-small` (`lora`, 2 series, 1 test window, 2 steps) on CUDA if available else CPU, falling back to `data/open` if `~/tsfm_data/standard` is absent.

### 2. Watson (Slurm, RTX A6000)

Setup on a fresh clone (note: login node has no `nvidia-smi`; all 101 `std_*` arena dirs live under `~/tsfm_data/standard`):

```bash
git clone https://github.com/DobricLilujun/tsfm-trl.git "$HOME/tsfm-trl"
cd "$HOME/tsfm-trl"
# Point tsfm_trl.doctor at watson's prebuilt venvs (or set TSFMTRL_ENVS_JSON):
cp "$HOME/TSFM4Finance-trl/trl/envs/local.json" "$HOME/tsfm-trl/envs/local.json"

# If ~/tsfm_data/standard is absent on a fresh host, copy the first 34 sorted series from spark:
mkdir -p "$HOME/tsfm_data/standard"
ssh spark 'ls -d ~/tsfm_data/standard/std_* | xargs -n1 basename | sort | head -n 34' \
  | rsync -av --files-from=- spark:~/tsfm_data/standard/ "$HOME/tsfm_data/standard/"
```

Submit ONE smoke task (`task 0 = chronos-t5-small / lora`, 3 series, 20-min wall guard):

```bash
cd "$HOME/tsfm-trl"
MAX_SERIES=3 MAX_RUNTIME=1200 sbatch --array=0 scripts/pass8/run_ft_watson.sbatch
```

> **Watson Slurm note:** pass environment overrides as prefix variables (`MAX_SERIES=3 sbatch ...`) rather than `sbatch --export=ALL,...`. Over non-login SSH on watson, `--export=ALL,...` triggers `PENDING (user_env_retrieval_failed_requeued_held)`.

Submit the staged 34-series ladder (all 10 tasks = 5 keys × 2 methods):

```bash
cd "$HOME/tsfm-trl"
MAX_SERIES=34 sbatch scripts/pass8/run_ft_watson.sbatch
```

Submit the full 101-series ladder (resumes cleanly from any completed 34-series rows):

```bash
cd "$HOME/tsfm-trl"
MAX_SERIES=101 sbatch scripts/pass8/run_ft_watson.sbatch
```

Monitor & summarize:

```bash
squeue -u "$USER"
sacct -j <JOBID> -o JobID,JobName,NodeList,State,ExitCode,Elapsed,MaxRSS
~/envs/tsfm-trl/core/bin/python scripts/pass8/ft_ladder.py --report reports/pass8_ft
```

### 3. Spark Fallback (aarch64 GB10, Interactive / `nohup`)

If watson's queue is blocked, run directly on `spark` (`gpu7`) under `envs/core/bin/python`:

```bash
cd "$HOME/tsfm-trl"
PY="$HOME/tsfm-trl/envs/core/bin/python"

# Single smoke (3 series, 20-min guard):
"$PY" -u scripts/pass8/ft_ladder.py \
  --keys chronos-t5-small --methods lora \
  --series-dir "$HOME/tsfm_data/standard" --max-series 3 \
  --max-runtime 1200 --device cuda \
  --out reports/pass8_ft

# Staged 34-series fine-tune ladder (background):
nohup "$PY" -u scripts/pass8/ft_ladder.py \
  --keys chronos-t5-small,chronos-2,ttm-r2,timesfm-2.5-200m,patchtst-fm-r2 \
  --methods lora,full \
  --series-dir "$HOME/tsfm_data/standard" --max-series 34 \
  --device cuda --out reports/pass8_ft \
  > reports/pass8_ft/spark_ft.log 2>&1 &

# Staged 34-series few-shot LoRA ladder (k=8,32,128):
nohup "$PY" -u scripts/pass8/few_shot_ladder.py \
  --keys chronos-t5-small,chronos-2,ttm-r2,timesfm-2.5-200m,patchtst-fm-r2 \
  --shots 8,32,128 \
  --series-dir "$HOME/tsfm_data/standard" --max-series 34 \
  --device cuda --out reports/pass8_fewshot \
  > reports/pass8_fewshot/spark_fewshot.log 2>&1 &
```

### 4. Air-Gapped H100 Note (`TSFM_MODEL_DIR` Git-Clone Directories)

On air-gapped H100 nodes where Hugging Face weights are pre-cloned as local directories under `$TSFM_MODEL_DIR/<org>/<repo>` (or `$TSFM_MODEL_DIR/<org>__<repo>` / `$TSFM_MODEL_DIR/<repo>`):

```bash
export TSFM_MODEL_DIR=/path/to/local/models
export TSFM_WEIGHTS_ROOT="$TSFM_MODEL_DIR"   # also auto-mapped by ft_ladder.py & run_ft_watson.sbatch
export TSFM_OFFLINE=1
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
```

Both `ft_ladder.py` and `run_ft_watson.sbatch` automatically forward `TSFM_MODEL_DIR` into `TSFM_WEIGHTS_ROOT` when `TSFM_WEIGHTS_ROOT` is unset, so `tsfm_trl.weights.resolve()` finds git-cloned model directories offline without touching Hugging Face Hub. For strict loaders that require Hub cache IDs, link them once via `python -m tsfm_trl.weights --link-into-cache "$HF_HOME/hub"`.

### 5. Trux Note

`trux` is currently saturated by another tenant; stage scripts only and do not launch training jobs there.

---

## Measured Smoke Timings (Watson `sedan-gpu2`, NVIDIA RTX A6000)

Verified via Slurm job **`3457_0`** (`scripts/pass8/run_ft_watson.sbatch`, `MAX_SERIES=3`, `MAX_RUNTIME=1200`, `budget=fs64` = 64 train windows / 120 steps / `bs=4`, `horizons=21,63`, `max_windows=32`, `sha=96f4209`, `torch 2.7.1+cu128`):

- Slurm state: `COMPLETED` (`ExitCode 0:0`), `Elapsed 00:01:07`, `MaxRSS 2.45 GB`
- `chronos-t5-small` (`lora`, `1,081,344` trainable params):
  - `std_equity_1d_10104` (cold CUDA init): `train = 13.25s`, `eval = 2.53s`, loss `1.8276 -> 1.7496`, `mase = 15.501`, `rmse = 7.785`, `dir_acc = 0.384`
  - `std_equity_1d_10107` (warm): `train = 9.15s`, `eval = 1.34s`, loss `1.9472 -> 1.8486`, `mase = 30.651`, `rmse = 21.935`, `dir_acc = 0.394`
  - `std_equity_1d_11308` (warm): `train = 9.18s`, `eval = 1.34s`, loss `1.4522 -> 1.4044`, `mase = 8.255`, `rmse = 2.929`, `dir_acc = 0.317`
- **Steady-state per-series timing:** `9.17s` train (`median 9.18s`), `1.34s` eval, `~3.0s` fresh weight reload/cleanup ≈ **`13.5s/series`** wall (`51.9s` total for 3 series including cold start).

---

## GPU-Hour Estimates (RTX A6000, `budget=fs64` = 120 steps, `bs=4`)

`chronos-t5-small / lora` is **directly measured** (`3457_0`); the remaining 9 cells are **projected** from that anchor combined with per-step GPU ratios in `reports/ft_smoke/*.json` (`chronos-t5-small`: 0.1s/2 steps, `ttm-r2`: 0.1s/2 steps, `timesfm-2.5-200m`: 0.6s/2 steps) plus reload/eval overhead.

| Key | Method | Basis | Train s / series | Wall s / series | 34-series (GPU-h) | 101-series (GPU-h) |
|---|---|---|---:|---:|---:|---:|
| `chronos-t5-small` | `lora` | **measured** (`3457_0`) | 9.2 | 13.5 | 0.13 | 0.38 |
| `chronos-t5-small` | `full` | projected (~1.4×) | 13.0 | 18.0 | 0.17 | 0.51 |
| `ttm-r2` | `lora` | projected (`ctx=512`) | 5.0 | 8.0 | 0.08 | 0.22 |
| `ttm-r2` | `full` | projected (`ctx=512`) | 6.0 | 9.0 | 0.09 | 0.25 |
| `patchtst-fm-r2` | `lora` | projected (`ctx=512`) | 8.0 | 12.0 | 0.11 | 0.34 |
| `patchtst-fm-r2` | `full` | projected (`ctx=512`) | 11.0 | 15.0 | 0.14 | 0.42 |
| `chronos-2` | `lora` | projected (`vendor_fit`) | 22.0 | 28.0 | 0.26 | 0.79 |
| `chronos-2` | `full` | projected (`vendor_fit`) | 34.0 | 40.0 | 0.38 | 1.12 |
| `timesfm-2.5-200m` | `lora` | projected (`ft_smoke` 6×) | 42.0 | 50.0 | 0.47 | 1.40 |
| `timesfm-2.5-200m` | `full` | projected (`ft_smoke` 6×) | 60.0 | 70.0 | 0.66 | 1.96 |
| **Total (5 keys × 2 methods)** | | | | | **2.49 GPU-h** | **7.39 GPU-h** |

- **34-series staged FT ladder:** ~**2.5 GPU-h** total across 10 array tasks (~0.9h wall on 3 idle A6000s; longest task ~40 min vs 4h Slurm cap).
- **101-series full FT ladder:** ~**7.4 GPU-h** total across 10 array tasks (~2.6h wall on 3 idle A6000s; longest task ~2.0h vs 4h Slurm cap).
- **Few-shot LoRA ladder (`k = 8, 32, 128`, `epochs=5` → `10 + 40 + 160 = 210` steps vs 120 for `fs64`, plus 3× eval/load):** ~**2.2 GPU-h** for 34 series, ~**6.5 GPU-h** for 101 series across all 5 keys.
- **H100 (80 GB) scaling:** expect ~2–3× faster per-step throughput (~0.9–1.2 GPU-h for 34-series FT, ~2.5–3.5 GPU-h for 101-series FT; use `--amp bf16` for additional speedup on `chronos-2` / `timesfm-2.5-200m`).
