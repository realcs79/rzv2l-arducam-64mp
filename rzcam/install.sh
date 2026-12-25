#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
#
# Install rzcam into /home/root/rzcam ONLY after SHA256 manifest verification.
# Strictly forbids writing to /usr, /etc, /boot, or any path outside /home/root/rzcam.
set -eu
umask 022

INSTALL_DIR='/home/root/rzcam'
DRY_RUN=0

usage() {
    cat <<'EOF'
Usage:
  sh install.sh [--dry-run] [-h|--help]

Verifies SHA256SUMS in the source directory and copies rzcam files ONLY into
/home/root/rzcam (never touches /usr, /etc, /boot, or system PATH configs).
EOF
}

die() {
    echo "rzcam-install: ERROR: $*" >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown_option:$1" ;;
    esac
done

SRC_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || die script_dir_failed
MANIFEST="$SRC_DIR/SHA256SUMS"
[ -f "$MANIFEST" ] && [ ! -L "$MANIFEST" ] || die "manifest_missing_or_symlink:$MANIFEST"

for tool in sha256sum mkdir cp chmod rm cut awk; do
    command -v "$tool" >/dev/null 2>&1 || die "missing_tool:$tool"
done

# 1. Validate manifest paths strictly (relative to SRC_DIR, no traversal, no symlinks)
FILE_LIST=''
FILE_CNT=0
while IFS= read -r line || [ -n "$line" ]; do
    [ -n "$line" ] || continue
    case "$line" in
        *'  '*) ;;
        *) die "malformed_manifest_line:$line" ;;
    esac
    rel=${line#*  }
    rel=${rel#./}
    case "$rel" in
        ''|/*|*'..'*|*\\*|*/*)
            die "unsafe_manifest_entry:$rel" ;;
    esac
    [ -f "$SRC_DIR/$rel" ] && [ ! -L "$SRC_DIR/$rel" ] || die "missing_or_symlink_file:$rel"
    FILE_LIST="$FILE_LIST $rel"
    FILE_CNT=$((FILE_CNT + 1))
done < "$MANIFEST"

[ "$FILE_CNT" -gt 0 ] || die empty_manifest

# 2. Verify SHA256SUMS BEFORE touching /home/root/rzcam
(cd "$SRC_DIR" && sha256sum -c SHA256SUMS) || die source_sha256_verification_failed
AF_SRC=''  # lens tools, present when prepare_upload.py staged them
if [ "$SRC_DIR" != "$INSTALL_DIR" ] && [ -d "$SRC_DIR/af-tools" ]; then
    AF_SRC="$SRC_DIR/af-tools"
    (cd "$AF_SRC" && sha256sum -c SHA256SUMS) || die af_tools_sha256_verification_failed
fi

if [ "$DRY_RUN" = 1 ]; then
    echo "RZCAM_INSTALL_DRY_RUN=OK files=${FILE_CNT} target=${INSTALL_DIR}"
    exit 0
fi

# 3. Root check and safe target directory check (ONLY /home/root/rzcam)
[ "$(id -u)" = 0 ] || die not_root
[ ! -L "$INSTALL_DIR" ] || die "install_dir_is_symlink:$INSTALL_DIR"
[ ! -L /home/root ] || die "home_root_is_symlink"

mkdir -p "$INSTALL_DIR" || die "mkdir_failed:$INSTALL_DIR"
chmod 0755 "$INSTALL_DIR"

# 4. Copy verified files only into /home/root/rzcam
for rel in $FILE_LIST; do
    tmp_dst="$INSTALL_DIR/.${rel}.install-tmp.$$"
    cp "$SRC_DIR/$rel" "$tmp_dst" || { rm -f "$tmp_dst"; die "copy_failed:$rel"; }
    case "$rel" in
        rzcam-still|rzcam-raw|rzcam-list|rzcam-selftest|rzcam-fulltest|rzcam-common.sh|rzcam_convert.py|install.sh|uninstall.sh|prepare_upload.py)
            chmod 0755 "$tmp_dst" ;;
        *)
            chmod 0644 "$tmp_dst" ;;
    esac
    mv -f "$tmp_dst" "$INSTALL_DIR/$rel" || { rm -f "$tmp_dst"; die "rename_failed:$rel"; }
done

tmp_mf="$INSTALL_DIR/.SHA256SUMS.install-tmp.$$"
cp "$MANIFEST" "$tmp_mf" || { rm -f "$tmp_mf"; die copy_manifest_failed; }
chmod 0644 "$tmp_mf"
mv -f "$tmp_mf" "$INSTALL_DIR/SHA256SUMS" || { rm -f "$tmp_mf"; die rename_manifest_failed; }

# 5. Re-verify SHA256SUMS inside /home/root/rzcam
(cd "$INSTALL_DIR" && sha256sum -c SHA256SUMS) || die installed_sha256_verification_failed
if [ -n "$AF_SRC" ]; then
    [ ! -L "$INSTALL_DIR/af-tools" ] || die "af_tools_is_symlink:$INSTALL_DIR/af-tools"
    mkdir -p "$INSTALL_DIR/af-tools" && cp "$AF_SRC"/* "$INSTALL_DIR/af-tools/" || die copy_af_tools_failed
    (cd "$INSTALL_DIR/af-tools" && sha256sum -c SHA256SUMS) || die installed_af_tools_sha256_verification_failed
fi

echo "RZCAM_INSTALL=OK dir=${INSTALL_DIR} files=${FILE_CNT}"
echo "Run directly: ${INSTALL_DIR}/rzcam-list"
echo "Optional session PATH: export PATH=\"${INSTALL_DIR}:\$PATH\""
