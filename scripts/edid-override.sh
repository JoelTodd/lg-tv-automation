#!/usr/bin/env bash
# Make the LG TV EDID override apply whatever the TV's connector is called.
#
# The TV's connector name depends on which GPU driver registers first at boot:
# nvidia first -> HDMI-A-1, amdgpu first -> HDMI-A-3. This sets the override for
# both names (the spare one lands on an unused iGPU port, which is harmless),
# puts the EDID file into the initramfs so early-loading drivers can read it,
# and regenerates the initramfs for the running kernel.
#
# Run:   sudo bash scripts/edid-override.sh     then reboot.
# Check: lg-tv-play --doctor   (the "EDID override" line should be ✓)
# Undo:  sudo grubby --update-kernel=ALL --remove-args=drm.edid_firmware
#        sudo rm /etc/dracut.conf.d/lg-tv-edid.conf && sudo dracut -f
set -euo pipefail

BLOB=edid/lg-tv-sscr2-no-allm-vrr.bin
FILE=/usr/lib/firmware/$BLOB
SHA=556231a8f459cecc687a28e165063698017cf8aca6cd7ed0101a7f330ee676d3
ARG="drm.edid_firmware=HDMI-A-1:$BLOB,HDMI-A-3:$BLOB"

[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }
echo "$SHA  $FILE" | sha256sum --check --quiet || { echo "$FILE is missing or not the patched EDID"; exit 1; }

echo "Kernel arguments: replacing any drm.edid_firmware with"
echo "  $ARG"
grubby --update-kernel=ALL --remove-args=drm.edid_firmware
grubby --update-kernel=ALL --args="$ARG"

echo "Initramfs: including $FILE"
echo "install_items+=\" $FILE \"" > /etc/dracut.conf.d/lg-tv-edid.conf
dracut -f --kver "$(uname -r)"

echo
grubby --info=DEFAULT | grep -E '^(kernel|args)='
echo
echo "Done. Reboot, then run: lg-tv-play --doctor"
