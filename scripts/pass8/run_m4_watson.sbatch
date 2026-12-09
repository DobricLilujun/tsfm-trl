#!/bin/bash
#SBATCH --job-name=gift_m4_probe
#SBATCH --partition=gpu
#SBATCH --gres=gpu:rtx_a6000:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=32G
#SBATCH --time=02:00:00
#SBATCH --output=/home/lujun.li/tsfm-trl/reports/pass8_m4_%x_%j.log
# GIFT-Eval M4 (Econ/Fin) contamination probe.
# Hypothesis: M4 is heavily represented in TSFM pretraining, so a model's M4 rank
# should look better than its rank on the clean finance arena; correlate the two.
# Everything is logged; on any unexpected layout the job records the discovered
# paths and exits so the failure is inspectable rather than silent.
set -uo pipefail
REPO="$HOME/tsfm-trl"
CORE="$HOME/envs/tsfm-trl/core/bin/python"
DATA="$HOME/tsfm_data"
M4DIR="$DATA/GiftEval"
ARENA="$DATA/gift_m4"
export HF_HUB_DISABLE_TELEMETRY=1
cd "$REPO"
git -c user.email=agent@local -c user.name=agent pull --ff-only origin main 2>&1 | tail -2 || true
mkdir -p reports/pass8_m4

echo "=== 1. fetch GIFT-Eval (git clone only; lfs for m4 subsets) ==="
if [ ! -d "$M4DIR/.git" ]; then
  GIT_LFS_SKIP_SMUDGE=1 git clone --depth 1 https://huggingface.co/datasets/Salesforce/GiftEval "$M4DIR" 2>&1 | tail -3
fi
cd "$M4DIR"
echo "-- remote-tracked m4 objects (count) --"
git lfs ls-files 2>/dev/null | grep -i m4 | head -20
echo "-- pulling m4 lfs objects --"
git lfs pull -I 'm4*' 2>&1 | tail -3
git lfs pull -I '*m4*' 2>&1 | tail -3
cd "$REPO"

echo "=== 2. discover m4 data layout ==="
find "$M4DIR" -path '*m4*' \( -name '*.arrow' -o -name '*.parquet' -o -name '*.csv' -o -name 'state.json' \) 2>/dev/null | head -30
M4FOUND=$(find "$M4DIR" -path '*m4*' \( -name '*.arrow' -o -name '*.parquet' -o -name '*.csv' \) 2>/dev/null | wc -l)
echo "m4 data files found: $M4FOUND"
if [ "$M4FOUND" -eq 0 ]; then
  echo "FATAL: no m4 data files after clone+lfs; layout changed. Reporting tree and exiting."
  find "$M4DIR" -maxdepth 3 -type f 2>/dev/null | head -40
  echo '{"status":"failed","reason":"no m4 files found"}' > reports/pass8_m4/status.json
  git -c user.email=agent@local -c user.name=agent add reports/pass8_m4/status.json && git -c user.email=agent@local -c user.name=agent commit -qm "m4 probe: no m4 files found (layout)" || true
  exit 1
fi

echo "=== 3. convert m4 -> arena format ==="
"$CORE" scripts/pass8/gift_m4_to_arena.py --src "$M4DIR" --out "$ARENA" --clean 2>&1 | tail -8 || {
  echo "converter exit nonzero; recording"; echo '{"status":"failed","reason":"converter"}' > reports/pass8_m4/status.json; }
SERIES=$(find "$ARENA" -maxdepth 1 -mindepth 1 -type d 2>/dev/null | wc -l)
echo "converted series dirs: $SERIES"

echo "=== 4. run naive, generic chronos-2 and finance-patched regimepatch on m4 (contamination signal) ==="
SERIES_ARGS=()
for sd in "$ARENA"/std_fe_*; do
  [ -d "$sd" ] && SERIES_ARGS+=(--series "$sd")
done
echo "passing ${#SERIES_ARGS[@]} args (${SERIES} series)"
for MK in naive chronos-2 chronos-2-regimepatch; do
  TSFM_WEIGHTS_ROOT="$HOME/tsfm-trl/models" TSFM_MODEL_DIR="$HOME/tsfm-trl/models" "$CORE" scripts/sweep_evaluate.py \
    --models "$MK" "${SERIES_ARGS[@]}" --horizons 21,63 --max-windows 32 --ctx 256 \
    --seed 0 --device cuda --timeout 2400 --fresh \
    --out "reports/pass8_m4/${MK}.jsonl" 2>&1 | tail -8
done

echo "=== 5. commit lane + status ==="
git -c user.email=agent@local -c user.name=agent add reports/pass8_m4/ 2>&1 | tail -2
git -c user.email=agent@local -c user.name=agent commit -qm "m4 probe: gift-eval m4 arena lane (chronos-2 vs regimepatch)" 2>&1 | tail -2 || true
echo "DONE m4 probe; series=$SERIES"
