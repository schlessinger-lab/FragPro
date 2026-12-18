#!/bin/bash
# Start FragPro on macOS.  In Terminal:
#
#     bash "/path/to/FragPro_Review/Start_FragPro_Mac.command"
#
# The first run uses conda to create a private Python environment in .runtime/.
# launch.py then installs the packages into it and opens the app.
set -e
cd "$(dirname "$0")"
trap 'printf "\nSetup could not finish. Keep this window open and share the message above with the person who sent you FragPro.\n"; read -r -p "Press Return to close. "' ERR

fragpro_conda=""
for candidate in "${CONDA_EXE:-}" "$(command -v conda || true)" \
    "$HOME/miniconda3/bin/conda" "$HOME/anaconda3/bin/conda" \
    "$HOME/opt/anaconda3/bin/conda" "$HOME/opt/miniconda3/bin/conda" \
    "$HOME/miniforge3/bin/conda" \
    /opt/miniconda3/bin/conda /opt/anaconda3/bin/conda \
    /opt/homebrew/Caskroom/miniconda/base/bin/conda; do
    if [ -n "$candidate" ] && [ -x "$candidate" ]; then
        fragpro_conda="$candidate"
        break
    fi
done
if [ -z "$fragpro_conda" ]; then
    printf '\nPlease install Miniconda first using its graphical installer, then run the same Terminal command again.\nSee START_HERE.html in this folder.\n'
    open "START_HERE.html"
    read -r -p "Press Return to close. "
    exit 1
fi

if [ ! -x "$PWD/.runtime/bin/python" ]; then
    printf '\nFirst-time setup: downloading a private Python environment. Keep this window open.\n'
    "$fragpro_conda" create --yes --prefix "$PWD/.runtime" \
        --override-channels --channel conda-forge python=3.12 pip
fi
"$fragpro_conda" run --no-capture-output --prefix "$PWD/.runtime" python launch.py
