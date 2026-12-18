#!/usr/bin/env bash
# Start FragPro on Linux:
#
#     bash ./Start_FragPro_Linux.sh
#
# The first run uses conda to create a private Python environment in .runtime/.
# launch.py then installs the packages into it and opens the app.  Later runs
# call that environment's Python directly, so nothing has to be activated and
# this file does not need to be executable.
set -eu
cd -- "$(dirname -- "$0")"

if [[ ! -x "$PWD/.runtime/bin/python" ]]; then
    fragpro_conda=""
    for candidate in "${CONDA_EXE:-}" "$(type -P conda || true)" \
        "$HOME/miniconda3/bin/conda" "$HOME/anaconda3/bin/conda" \
        "$HOME/miniforge3/bin/conda" "/opt/conda/bin/conda" \
        "/opt/miniconda3/bin/conda" "/opt/anaconda3/bin/conda"; do
        if [[ -n "$candidate" && -x "$candidate" ]]; then
            fragpro_conda="$candidate"
            break
        fi
    done
    if [[ -z "$fragpro_conda" ]]; then
        printf '%s\n' "Install Miniconda for Linux (see START_HERE.html), open a new Terminal and try again."
        exit 1
    fi
    printf '%s\n' "First launch: creating a private Python environment. Keep this Terminal open."
    "$fragpro_conda" create --yes --prefix "$PWD/.runtime" \
        --override-channels --channel conda-forge python=3.12 pip
fi

exec "$PWD/.runtime/bin/python" "$PWD/launch.py"
