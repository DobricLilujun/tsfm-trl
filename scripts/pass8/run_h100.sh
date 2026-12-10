#!/usr/bin/env bash
# Turnkey 4xH100 batch runner for pass-8 (pure git-clone + offline weights + 101-series arena).
# Designed for non-interactive, pull-only, email-export servers (no rsync, no git push).
#
# One-shot batch usage:
#   export GITHUB_TOKEN="<readonly_pat_for_tsfm-standard-data>"
#   bash scripts/pass8/run_h100.sh full
#
# Or step by step:
#   bash scripts/pass8/run_h100.sh clone    # clone private 101-series data + 6 core HF models (git-lfs)
#   bash scripts/pass8/run_h100.sh env      # build envs/core via uv OR standard python3.11+pip
#   bash scripts/pass8/run_h100.sh verify   # verify GPU + imports + local weights
#   bash scripts/pass8/run_h100.sh all      # run ft + fewshot + seeds + pack (resumable JSONL)
#   bash scripts/pass8/run_h100.sh pack     # build email-friendly tar.gz bundles
#
# Individual lanes: ft | fewshot | seeds
set -euo pipefail

CMD="${1:-help}"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO"

export GIT_TERMINAL_PROMPT=0   # never hang waiting for interactive auth in batch mode

DATA_DIR="${DATA_DIR:-$HOME/tsfm_data/standard}"
if [[ -n "${DATA_REPO:-}" ]]; then
  _DATA_URL="$DATA_REPO"
elif [[ -n "${GITHUB_TOKEN:-}" ]]; then
  _DATA_URL="https://x-access-token:${GITHUB_TOKEN}@github.com/DobricLilujun/tsfm-standard-data.git"
else
  _DATA_URL="https://github.com/DobricLilujun/tsfm-standard-data.git"
fi
MODEL_DIR="${TSFM_MODEL_DIR:-${TSFM_WEIGHTS_ROOT:-$HOME/models}}"
PY="${PY:-$REPO/envs/core/bin/python}"
BASE_PY="${BASE_PY:-$(command -v python3.11 || command -v python3)}"
NGPUS="${NGPUS:-4}"
CLONE_NEW="${CLONE_NEW:-0}"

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
  local url="$1" dst="$2" label="${3:-$1}"
  if [[ -d "$dst/.git" ]]; then
    echo "[skip] already cloned: $dst"
  else
    mkdir -p "$(dirname "$dst")"
    echo "[clone] $label -> $dst"
    git clone --depth 1 "$url" "$dst"
  fi
}

do_clone() {
  command -v git-lfs >/dev/null || { echo "FATAL: git-lfs not installed!"; exit 1; }
  git lfs install --skip-repo >/dev/null 2>&1 || git lfs install

  echo "=== 1/3. Cloning private 101-series financial arena dataset (15 MB, no LFS) ==="
  clone_repo "$_DATA_URL" "$DATA_DIR" "github.com/DobricLilujun/tsfm-standard-data.git"
  local n_ser
  n_ser=$(find "$DATA_DIR" -maxdepth 1 -mindepth 1 -type d -name 'std_*' | wc -l)
  echo "series dirs present: $n_ser"
  if (( n_ser < 101 )); then
    echo "FATAL: expected 101 std_* series in $DATA_DIR, found $n_ser" >&2
    exit 1
  fi

  echo "=== 2/3. Cloning 6 core HF model weights (shallow + git-lfs) ==="
  for m in "${CORE_MODELS[@]}"; do
    clone_repo "https://huggingface.co/$m" "$MODEL_DIR/$m" "huggingface.co/$m"
    (cd "$MODEL_DIR/$m" && git lfs pull >/dev/null 2>&1 || true)
  done

  if [[ "$CLONE_NEW" == "1" ]]; then
    echo "=== 3/3. Cloning optional 2026 candidate models (best-effort) ==="
    for m in "${NEW_MODELS[@]}"; do
      clone_repo "https://huggingface.co/$m" "$MODEL_DIR/$m" "huggingface.co/$m" || echo "[warn] optional clone failed: $m"
    done
  else
    echo "=== 3/3. Skipping optional 2026 candidate models (set CLONE_NEW=1 to include) ==="
  fi

  echo "=== Sanity-check: verify no <1KB LFS pointers in core model weights ==="
  bad=0
  for m in "${CORE_MODELS[@]}"; do
    while IFS= read -r f; do
      sz=$(stat -c%s "$f")
      if (( sz < 1024 )); then
        echo "  [LFS POINTER DETECTED] $f ($sz bytes) — run 'git lfs pull' inside $(dirname "$f")"
        bad=$((bad + 1))
      fi
    done < <(find "$MODEL_DIR/$m" \( -name "*.safetensors" -o -name "*.bin" \) -type f)
  done
  if (( bad > 0 )); then
    echo "FATAL: $bad core weight file(s) are still LFS pointers!" >&2
    exit 1
  fi
  echo "OK: all core weight files are real binaries."
}

do_env() {
  if [[ -x "$PY" ]]; then
    echo "[skip] Python already present: $PY"
  elif command -v uv >/dev/null 2>&1; then
    echo "=== Building envs/core via uv (scripts/make_envs.sh) ==="
    ./scripts/make_envs.sh core
  else
    echo "=== Building envs/core via standard venv + pip ($BASE_PY) ==="
    "$BASE_PY" -m venv "$REPO/envs/core"
    "$PY" -m pip install --upgrade pip setuptools wheel
    "$PY" -m pip install "${TORCH_SPEC:-torch==2.8.0}"
    "$PY" -m pip install --no-deps -r "$REPO/envs/core.lock.txt"
    "$PY" -m pip install --no-deps -e "$REPO"
  fi
  do_verify
}

do_verify() {
  echo "=== Verifying GPU, core imports, dataset, and offline weights ==="
  "$PY" - <<'PY'
import torch, transformers, peft, chronos, timesfm, tsfm_public, pyarrow, pandas
n = torch.cuda.device_count()
print(f"torch={torch.__version__} cuda={torch.version.cuda} gpus={n}")
for i in range(n):
    print(f"  GPU {i}: {torch.cuda.get_device_name(i)}")
assert n >= 1, "No CUDA GPU visible!"
print(f"transformers={transformers.__version__} peft={peft.__version__}")
PY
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

do_pack() {
  local ts summary email_tar full_tar
  ts="$(date -u +%Y%m%d_%H%M%SZ)"
  mkdir -p reports
  summary="reports/SUMMARY_h100_${ts}.txt"
  {
    echo "=== pass-8 4xH100 summary ($ts) ==="
    echo "git_head=$(git rev-parse --short HEAD)"
    nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null || true
    echo ""
    echo "--- JSONL line counts ---"
    find reports/pass8_ft_h100 reports/pass8_fewshot_h100 reports/pass8_seeds_h100 -name '*.jsonl' 2>/dev/null | sort | xargs -r wc -l
    echo ""
    [[ -f reports/pass8_ft_h100/REPORT.md ]] && { echo "--- FT REPORT ---"; cat reports/pass8_ft_h100/REPORT.md; echo ""; }
    [[ -f reports/pass8_fewshot_h100/REPORT.md ]] && { echo "--- FEW-SHOT REPORT ---"; cat reports/pass8_fewshot_h100/REPORT.md; echo ""; }
  } > "$summary"

  email_tar="reports/pass8_h100_email_${ts}.tar.gz"
  full_tar="reports/pass8_h100_full_${ts}.tar.gz"

  # Compact bundle for email attachment: pure JSONL + REPORT.md + SUMMARY (no verbose logs)
  local -a email_files=("$summary")
  while IFS= read -r f; do email_files+=("$f"); done < <(
    find reports/pass8_ft_h100 reports/pass8_fewshot_h100 reports/pass8_seeds_h100 \
      \( -name '*.jsonl' -o -name 'REPORT.md' \) 2>/dev/null | sort
  )
  tar -czf "$email_tar" "${email_files[@]}"

  # Full bundle including run_*.log
  local -a full_dirs=("$summary")
  for d in reports/pass8_ft_h100 reports/pass8_fewshot_h100 reports/pass8_seeds_h100; do
    [[ -d "$d" ]] && full_dirs+=("$d")
  done
  tar -czf "$full_tar" "${full_dirs[@]}"

  echo "=== Email-ready archives created ==="
  ls -lh "$summary" "$email_tar" "$full_tar"
}

case "$CMD" in
  clone)   do_clone ;;
  env)     do_env ;;
  verify)  do_verify ;;
  ft)      do_ft ;;
  fewshot) do_fewshot ;;
  seeds)   do_seeds ;;
  pack)    do_pack ;;
  all)     do_ft; do_fewshot; do_seeds; do_pack ;;
  full)    do_clone; do_env; do_ft; do_fewshot; do_seeds; do_pack ;;
  *)
    echo "Usage: bash scripts/pass8/run_h100.sh {full|clone|env|verify|ft|fewshot|seeds|pack|all}"
    exit 1
    ;;
esac
