#!/usr/bin/env bash
#SBATCH --job-name=pass8-ft
#SBATCH --partition=gpu
#SBATCH --gres=gpu:rtx_a6000:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=32G
#SBATCH --time=04:00:00
#SBATCH --array=0-9
#SBATCH --output=pass8_ft_%A_%a.out
#
# Pass-8 fine-tune ladder array job for watson (Slurm, RTX A6000, module-free bash).
# Array index 0..9 decodes 5 keys x 2 methods:
#   0: chronos-t5-small / lora    1: chronos-t5-small / full
#   2: chronos-2        / lora    3: chronos-2        / full
#   4: ttm-r2           / lora    5: ttm-r2           / full
#   6: timesfm-2.5-200m / lora    7: timesfm-2.5-200m / full
#   8: patchtst-fm-r2   / lora    9: patchtst-fm-r2   / full
#
# Override knobs via sbatch --export=ALL,MAX_SERIES=3,MAX_RUNTIME=1200 ...

set -euo pipefail

KEYS=(chronos-t5-small chronos-2 ttm-r2 timesfm-2.5-200m patchtst-fm-r2)
METHODS=(lora full)

TASK_ID="${SLURM_ARRAY_TASK_ID:-0}"
N_METHODS=${#METHODS[@]}
N_TASKS=$(( ${#KEYS[@]} * N_METHODS ))
if (( TASK_ID < 0 || TASK_ID >= N_TASKS )); then
  echo "FATAL: SLURM_ARRAY_TASK_ID=${TASK_ID} out of range 0..$((N_TASKS - 1))" >&2
  exit 2
fi

KEY_IDX=$(( TASK_ID / N_METHODS ))
METH_IDX=$(( TASK_ID % N_METHODS ))
KEY="${KEYS[$KEY_IDX]}"
METHOD="${METHODS[$METH_IDX]}"

REPO="${REPO:-$HOME/tsfm-trl}"
if [[ ! -d "$REPO/tsfm_trl" ]]; then
  echo "FATAL: repo not found at REPO=$REPO (expected fresh clone at \$HOME/tsfm-trl)" >&2
  exit 2
fi
cd "$REPO"

# Optional air-gapped weights mapping (H100 / local git-clone dirs)
if [[ -n "${TSFM_MODEL_DIR:-}" && -z "${TSFM_WEIGHTS_ROOT:-}" ]]; then
  export TSFM_WEIGHTS_ROOT="$TSFM_MODEL_DIR"
fi
export TSFMTRL_QUIET="${TSFMTRL_QUIET:-1}"
export PYTHONUNBUFFERED=1

SERIES_DIR="${SERIES_DIR:-$HOME/tsfm_data/standard}"
MAX_SERIES="${MAX_SERIES:-34}"
OUT_DIR="${OUT_DIR:-$REPO/reports/pass8_ft}"
OUT_FILE="${OUT_FILE:-$OUT_DIR/${KEY}_${METHOD}.jsonl}"
BUDGET="${BUDGET:-fs64}"
HORIZONS="${HORIZONS:-21,63}"
MAX_WINDOWS="${MAX_WINDOWS:-32}"
CTX="${CTX:-256}"
SEED="${SEED:-0}"
MAX_RUNTIME="${MAX_RUNTIME:-0}"
ENVS_DIR="${ENVS_DIR:-$REPO/envs}"

# Bootstrap python: system python3 on Slurm nodes often lacks numpy (which
# tsfm_trl/__init__.py imports eagerly), so pick an available venv python to run
# tsfm_trl.doctor.env_interpreters and resolve the key's exact family env python.
BOOT_PY="$(python3 - "$ENVS_DIR" <<'PYEOF'
import json, os, sys
from pathlib import Path

envs_dir = Path(sys.argv[1]).expanduser()
cands = [
    envs_dir / "core" / "bin" / "python",
    envs_dir / "core" / ".venv" / "bin" / "python",
    Path.home() / "envs" / "tsfm-trl" / "core" / "bin" / "python",
]
for cfg in (os.environ.get("TSFMTRL_ENVS_JSON"), str(envs_dir / "local.json")):
    if cfg and Path(cfg).expanduser().exists():
        try:
            d = json.loads(Path(cfg).expanduser().read_text())
            if d.get("core"):
                cands.insert(0, Path(d["core"]).expanduser())
            for v in d.values():
                if v:
                    cands.append(Path(v).expanduser())
        except Exception:
            pass
for c in cands:
    if c.exists():
        print(str(c))
        raise SystemExit(0)
print(sys.executable)
PYEOF
)"

# Resolve the key's family env python via tsfm_trl.doctor from $REPO
PY="$(PYTHONPATH="$REPO" "$BOOT_PY" - "$KEY" "$ENVS_DIR" <<'PYEOF'
import sys
from pathlib import Path
from tsfm_trl.doctor import env_interpreters
from tsfm_trl.model.registry import default_registry

key, envs_dir = sys.argv[1], sys.argv[2]
spec = default_registry().get(key)
search_dirs = [envs_dir, str(Path.home() / "envs" / "tsfm-trl")]
py = ""
for d in search_dirs:
    interp = env_interpreters(d)
    if spec.env in interp:
        py = interp[spec.env]
        break
if not py:
    raise SystemExit(
        f"FATAL: tsfm_trl.doctor found no interpreter for key={key!r} "
        f"(env={spec.env!r}) in {search_dirs}. "
        f"Provide envs/local.json or TSFMTRL_ENVS_JSON."
    )
print(py)
PYEOF
)"

export PATH="$(dirname "$PY"):$PATH"
mkdir -p "$OUT_DIR"

echo "== pass8-ft task=${TASK_ID} job=${SLURM_JOB_ID:-local} host=$(hostname) started=$(date '+%F %T')"
echo "== repo=$REPO sha=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo '?')"
echo "== key=$KEY method=$METHOD budget=$BUDGET max_series=$MAX_SERIES max_runtime=$MAX_RUNTIME"
echo "== python=$PY"
echo "== out=$OUT_FILE"
"$PY" -c "import torch, sys; print('== torch', torch.__version__, 'py', sys.version.split()[0], 'cuda', torch.cuda.is_available(), 'gpu', torch.cuda.get_device_name(0) if torch.cuda.is_available() else None)"

CMD=(
  "$PY" -u "$REPO/scripts/pass8/ft_ladder.py"
  --keys "$KEY"
  --methods "$METHOD"
  --series-dir "$SERIES_DIR"
  --max-series "$MAX_SERIES"
  --horizons "$HORIZONS"
  --max-windows "$MAX_WINDOWS"
  --ctx "$CTX"
  --budget "$BUDGET"
  --seed "$SEED"
  --device cuda
  --max-runtime "$MAX_RUNTIME"
  --out "$OUT_FILE"
)
if [[ -n "${EXTRA_ARGS:-}" ]]; then
  # shellcheck disable=SC2206
  CMD+=(${EXTRA_ARGS})
fi

T0=$(date +%s)
"${CMD[@]}"
T1=$(date +%s)
echo "== finished in $((T1 - T0))s"

echo ""
echo "== final --report ($OUT_FILE)"
"$PY" -u "$REPO/scripts/pass8/ft_ladder.py" --report "$OUT_FILE"
