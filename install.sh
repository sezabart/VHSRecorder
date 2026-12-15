#!/bin/bash
# Install or update the VHS recorder on a Radxa Zero 3E running Armbian (Ubuntu resolute, vendor 6.1 kernel).
set -euo pipefail
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }
grep -q "^BOARD=radxa-zero3" /etc/armbian-release || { echo "This is not a Radxa Zero 3."; exit 1; }
uname -r | grep -q vendor || { echo "Needs Armbian's vendor kernel: the capture drivers are only checked there."; exit 1; }

FFVER=8.1.3-2
FFDEB=jellyfin-ffmpeg8_$FFVER-resolute_arm64.deb
FFSHA=7275caec563f0a306bae222767eb56510febac4245b62fcf25ab77bf85bf0f5c

echo "== Packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq samba alsa-utils v4l-utils device-tree-compiler gcc libc6-dev python3
if [ ! -x /usr/lib/jellyfin-ffmpeg/ffmpeg ]; then        # Ubuntu's ffmpeg cannot use the Rockchip encoder
	T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
	curl -fL -o "$T/$FFDEB" "https://github.com/jellyfin/jellyfin-ffmpeg/releases/download/v$FFVER/$FFDEB"
	echo "$FFSHA  $T/$FFDEB" | sha256sum -c
	chmod 755 "$T"; apt-get install -y -qq "$T/$FFDEB"
fi

echo "== Device tree overlay"
DTB=/boot/dtb/$(sed -n 's/^fdtfile=//p' /boot/armbianEnv.txt)
B=$(mktemp -d)
dtc -q -@ -I dts -O dtb -o "$B/vhs-c792.dtbo" overlay/vhs-c792.dts
fdtoverlay -i "$DTB" -o "$B/merged.dtb" "$B/vhs-c792.dtbo"        # refuse an overlay that does not apply
REBOOT=
mkdir -p /boot/overlay-user
if ! cmp -s "$B/vhs-c792.dtbo" /boot/overlay-user/vhs-c792.dtbo; then
	cp "$B/vhs-c792.dtbo" /boot/overlay-user/; REBOOT=1
fi
if ! grep -q '^user_overlays=.*vhs-c792' /boot/armbianEnv.txt; then
	[ -e /boot/armbianEnv.txt.pre-vhs ] || cp /boot/armbianEnv.txt /boot/armbianEnv.txt.pre-vhs
	if grep -q '^user_overlays=' /boot/armbianEnv.txt; then sed -i '/^user_overlays=/s/$/ vhs-c792/' /boot/armbianEnv.txt
	else echo 'user_overlays=vhs-c792' >> /boot/armbianEnv.txt; fi
	REBOOT=1
fi

echo "== Recorder"
gcc -O2 -Wall -o "$B/vhsgrab" device/vhsgrab.c -lm -lpthread
python3 device/make_edid.py > "$B/edid.bin"
getent group i2c >/dev/null || groupadd -r i2c
id vhs >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin -d /srv/vhs vhs
install -d -o vhs -g vhs -m 755 /srv/vhs
install -d /opt/vhs
systemctl stop vhs-recorder 2>/dev/null || true                  # saves a running recording first
install -m755 "$B/vhsgrab" device/vhsrec.py /opt/vhs/
install -m644 "$B/edid.bin" device/index.html /opt/vhs/
install -m644 device/99-vhs.rules /etc/udev/rules.d/
install -m644 device/vhs-recorder.service /etc/systemd/system/
rm -rf "$B"
udevadm control --reload; udevadm trigger
systemctl daemon-reload; systemctl enable -q vhs-recorder

echo "== Samba"
install -m644 device/smb-vhs.conf /etc/samba/vhs.conf
grep -q '^include = /etc/samba/vhs.conf' /etc/samba/smb.conf || printf '\ninclude = /etc/samba/vhs.conf\n' >> /etc/samba/smb.conf
testparm -s >/dev/null 2>&1
systemctl enable -q smbd; systemctl restart smbd

if [ -n "$REBOOT" ]; then echo "Done. Reboot to load the capture hardware."
else systemctl start vhs-recorder; echo "Done. Open http://$(hostname)/"; fi
