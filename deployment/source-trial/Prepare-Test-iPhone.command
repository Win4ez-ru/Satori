#!/bin/zsh
set -eu
here=${0:A:h}
exec /usr/bin/python3 -I -B "$here/prepare_iphone.py" --open
