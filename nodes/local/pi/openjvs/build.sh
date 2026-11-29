#!/usr/bin/env bash
# Build CPC's OpenJVS on the Pi: upstream (https://github.com/OpenJVS/OpenJVS, GPL-3) at a
# pinned commit plus the patches in patches/. Run it from the Lab:
#
#   nodes/local/pi/openjvs/build.sh <pi ssh alias>
#
# It builds in ~/openjvs-cpc on the Pi and installs NOTHING: the running service is untouched
# (compiling does load the Pi, so not during a game). It prints the install command at the end.
#
#   patches/number-wiimotes-separately.patch
#       Wii Remotes are numbered apart from other controllers: remote 1 shares player 1 with
#       pad 1, remote 2 shares player 2 with pad 2. Upstream gives every device the next number,
#       so a pad and a remote for one player can't be expressed in its config files.
set -euo pipefail

PI="${1:?usage: build.sh <pi ssh alias>}"
COMMIT=649ee2fdc572d4282585219223bb68a6a5a003f0
HERE="$(cd "$(dirname "$0")" && pwd)"

ssh "$PI" "set -e
  [ -d openjvs-cpc ] || git clone -q https://github.com/OpenJVS/OpenJVS openjvs-cpc
  cd openjvs-cpc
  git fetch -q origin
  git checkout -q -f $COMMIT
  git clean -qfdx"

for p in "$HERE"/patches/*.patch; do
  echo "applying $(basename "$p")"
  ssh "$PI" "cd openjvs-cpc && git apply" < "$p"
done

ssh "$PI" "cd openjvs-cpc && make"

echo
echo "Built, not installed. To install (restarts OpenJVS, so not during a game):"
echo "  ssh $PI 'sudo cp -n /usr/local/bin/openjvs /usr/local/bin/openjvs.upstream && sudo install -m755 openjvs-cpc/build/openjvs /usr/local/bin/openjvs && sudo systemctl restart openjvs'"
