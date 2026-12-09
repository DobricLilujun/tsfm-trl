#!/usr/bin/env bash
# E3 multi-seed lane: chronos-t5-small/base at seeds 1 and 2 on the published
# arena protocol (spark/gpu7, aarch64 GB10). Seed 0 already exists in pass7.
# Output schema = pass7 lane JSONL (meta line + row lines) via sweep_evaluate.py.
set -euo pipefail
cd "$HOME/tsfm-trl"
git pull --ff-only
DIR=reports/pass8_seeds_spark
mkdir -p "$DIR"

CSV_DIR="$HOME/tsfm_data/standard"
mapfile -t SERIES < <(ls -d "$CSV_DIR"/std_*)
echo "series: ${#SERIES[@]} (expect 101)  host: $(hostname)"
[[ ${#SERIES[@]} -eq 101 ]] || { echo "FATAL: expected 101 arena series dirs in $CSV_DIR"; exit 1; }

SERIES_ARGS=()
for s in "${SERIES[@]}"; do SERIES_ARGS+=(--series "$s"); done

launch() { # $1=seed $2=logfile
  nohup bash -c "
    set -x
    for KEY in chronos-t5-small chronos-t5-base; do
      "$HOME/tsfm-trl/envs/core/bin/python" scripts/sweep_evaluate.py \
        --models \"\$KEY\" ${SERIES_ARGS[*]} \
        --horizons 21,63 --max-windows 32 --ctx 256 --seed $1 \
        --device cuda --timeout 2400 \
        --out $DIR/\${KEY}_seed$1.jsonl
    done
  " > "$2" 2>&1 &
  echo "seed $1 pid $! -> $2"
}

launch 1 "$DIR/seed1.log"
sleep 5
launch 2 "$DIR/seed2.log"
echo "lanes launched; watch: tail -f $DIR/seed*.log ; rows: wc -l $DIR/*.jsonl"
