#!/usr/bin/env bash
# Turnkey 4xH100 runner for pass-8 (pure git-clone + offline weights + 101-series arena).
#
# Usage:
#   # Step 1: clone data & models (git-lfs required for HF models)
#   bash scripts/pass8/run_h100.sh clone
#
#   # Step 2: build core venv (requires pip/uv; or set PY=/path/to/existing/python)
#   bash scripts/pass8/run_h100.sh env
#
#   # Step 3: run all P0+P1 experiments across 4xH100 (resumable JSONL lanes)
#   bash scripts/pass8/run_h100.sh all
#
#   # Or run individually: ft | fewshot | seeds | verify
set -euo pipefail

CMD="${1:-help}"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO"

DATA_DIR="${DATA_DIR:-$HOME/tsfm_data/standard}"
DATA_REPO="${DATA_REPO:-https://github.com/DobricLilujun/tsfm-standard-data.git}"
MODEL_DIR="${TSFM_MODEL_DIR:-${TSFM_WEIGHTS_ROOT:-$HOME/models}}"
PY="${PY:-$REPO/envs/core/bin/python}"
NGPUS="${NGPUS:-4}"

export TSFM_MODEL_DIR="$MODEL_DIR"
export TSFM_WEIGHTS_ROOT="$MODEL_DIR"
export TSFM_OFFLINE=1
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export TSFMTRL_QUIET=1
export PYTHONUNBUFFERED=1

CORE_MODELS=(
  "amazon/chronos-t5-small"
  "amazon/chronos-t5-base"
  "amazon/chronos-2"
  "google/timesfm-2.5-200m-pytorch"
  "ibm-granite/granite-timeseries-ttm-r2"
  "MubitLabs/Mubit-Chronos-2-RegimePatch"
)

NEW_MODELS=(
  "amazon/chronos-3-small"
  "amazon/chronos-3-base"
  "abel-lab/Simons-60M"
)

clone_repo() {
  local url="$1" dst="$2"
  if [[ -d "$dst/.git" ]]; then
    echo "[skip] already cloned: $dst"
  else
    mkdir -p "$(dirname "$dst")"
    echo "[clone] $url -> $dst"
    git clone "$url" "$dst"
  fi
}

do_clone() {
  command -v git-lfs >/dev/null || { echo "FATAL: git-lfs not installed!"; exit 1; }
  git lfs install --skip-repo >/dev/null 2>&1 || git lfs install

  echo "=== 1/3. Cloning private 101-series financial arena dataset (15 MB) ==="
  clone_repo "$DATA_REPO" "$DATA_DIR"
  echo "series dirs present: $(find "$DATA_DIR" -maxdepth 1 -mindepth 1 -type d -name 'std_*' | wc -l)"

  echo "=== 2/3. Cloning core HF model weights ==="
  for m in "${CORE_MODELS[@]}"; do
    clone_repo "https://huggingface.co/$m" "$MODEL_DIR/$m"
  done

  echo "=== 3/3. Cloning 2026 new candidate models (best-effort) ==="
  for m in "${NEW_MODELS[@]}"; do
    clone_repo "https://huggingface.co/$m" "$MODEL_DIR/$m" || echo "[warn] optional clone failed: $m"
  done

  echo "=== Sanity-check: verify no 130-byte LFS pointers in weights ==="
  bad=0
  while IFS= read -r f; do
    sz=$(stat -c%s "$f")
    if (( sz < 1024 )); then
      echo "  [LFS POINTER DETECTED] $f ($sz bytes) — run 'git lfs pull' inside $(dirname "$f")"
      bad=$((bad + 1))
    fi
  done < <(find "$MODEL_DIR" \( -name "*.safetensors" -o -name "*.bin" \) -type f)
  if (( bad > 0 )); then
    echo "FATAL: $bad weight file(s) are still LFS pointers!" >&2
    exit 1
  fi
  echo "OK: all cloned weight files are real binaries."
}

do_env() {
  if [[ ! -x "$PY" ]]; then
    ./scripts/make_envs.sh core
  fi
  "$PY" -m tsfm_trl.weights --verify
}

do_ft() {
  mkdir -p reports/pass8_ft_h100
  echo "=== P0-A: Full 101-series Fine-Tune ladder (LoRA + Full) on ${NGPUS} GPUs ==="
  KEYS=(chronos-t5-small chronos-2 ttm-r2 timesfm-2.5-200m)
  for i in "${!KEYS[@]}"; do
    k="${KEYS[$i]}"
    gpu=$(( i % NGPUS ))
    echo "  [GPU $gpu] $k (lora,full -> reports/pass8_ft_h100)"
    CUDA_VISIBLE_DEVICES="$gpu" "$PY" -u scripts/pass8/ft_ladder.py \
      --keys "$k" --methods lora,full \
      --series-dir "$DATA_DIR" --max-series 101 \
      --device cuda --out reports/pass8_ft_h100 \
      > "reports/pass8_ft_h100/run_${k}.log" 2>&1 &
    if (( (i + 1) % NGPUS == 0 )); then wait; fi
  done
  wait
  "$PY" scripts/pass8/ft_ladder.py --report reports/pass8_ft_h100 | tee reports/pass8_ft_h100/REPORT.md
}

do_fewshot() {
  mkdir -p reports/pass8_fewshot_h100
  echo "=== P0-B: Full 101-series Few-Shot LoRA ladder (k=8,32,128) on ${NGPUS} GPUs ==="
  KEYS=(chronos-t5-small chronos-2 ttm-r2 timesfm-2.5-200m)
  for i in "${!KEYS[@]}"; do
    k="${KEYS[$i]}"
    gpu=$(( i % NGPUS ))
    echo "  [GPU $gpu] $k (k=8,32,128 -> reports/pass8_fewshot_h100)"
    CUDA_VISIBLE_DEVICES="$gpu" "$PY" -u scripts/pass8/few_shot_ladder.py \
      --keys "$k" --shots 8,32,128 \
      --series-dir "$DATA_DIR" --max-series 101 \
      --device cuda --out reports/pass8_fewshot_h100 \
      > "reports/pass8_fewshot_h100/run_${k}.log" 2>&1 &
    if (( (i + 1) % NGPUS == 0 )); then wait; fi
  done
  wait
  "$PY" scripts/pass8/few_shot_ladder.py --report reports/pass8_fewshot_h100 | tee reports/pass8_fewshot_h100/REPORT.md
}

do_seeds() {
  mkdir -p reports/pass8_seeds_h100
  echo "=== P1: Extended 5-seed variance (seeds 0..4, 101 series) on ${NGPUS} GPUs ==="
  SERIES_ARGS=()
  for d in "$DATA_DIR"/std_*; do [[ -d "$d" ]] && SERIES_ARGS+=(--series "$d"); done
  for s in 0 1 2 3 4; do
    gpu=$(( s % NGPUS ))
    echo "  [GPU $gpu] seed=$s (chronos-t5-small,chronos-t5-base,chronos-2)"
    CUDA_VISIBLE_DEVICES="$gpu" "$PY" -u scripts/sweep_evaluate.py \
      --models chronos-t5-small,chronos-t5-base,chronos-2 \
      "${SERIES_ARGS[@]}" --horizons 21,63 --max-windows 32 --ctx 256 \
      --seed "$s" --device cuda --timeout 3600 \
      --out "reports/pass8_seeds_h100/seed${s}.jsonl" \
      > "reports/pass8_seeds_h100/run_seed${s}.log" 2>&1 &
    if (( (s + 1) % NGPUS == 0 )); then wait; fi
  done
  wait
  echo "DONE 5-seed lanes -> reports/pass8_seeds_h100/"
}

case "$CMD" in
  clone)   do_clone ;;
  env)     do_env ;;
  verify)  "$PY" -m tsfm_trl.weights --verify ;;
  ft)      do_ft ;;
  fewshot) do_fewshot ;;
  seeds)   do_seeds ;;
  all)     do_ft; do_fewshot; do_seeds ;;
  *)
    echo "Usage: bash scripts/pass8/run_h100.sh {clone|env|verify|ft|fewshot|seeds|all}"
    exit 1
    ;;
esac
