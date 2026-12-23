#!/bin/bash
# Deja el comando `enjambre` en ~/.local/bin. No usa sudo ni instala nada más.
set -e
aca="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' || { echo "Hace falta Python 3.8 o más nuevo."; exit 1; }
for p in ssh rsync; do command -v $p >/dev/null || { echo "Falta $p: sudo apt install openssh-client rsync"; exit 1; }; done
destino="$HOME/.local/bin/enjambre"
mkdir -p "$HOME/.local/bin"
if [ -e "$destino" ] && [ ! -L "$destino" ]; then echo "Ya hay un $destino que no es de acá. No lo piso."; exit 1; fi
ln -sfn "$aca/bin/enjambre" "$destino"
echo "Listo: $destino"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "Agregá ~/.local/bin al PATH." ;; esac
"$destino" estado
