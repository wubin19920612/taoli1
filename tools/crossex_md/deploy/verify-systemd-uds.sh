#!/usr/bin/env bash
# 上线前实证门禁：验证 ProtectSystem=strict + SupplementaryGroups=crossex-ipc 下
# crossex-exec 可稳定 AF_UNIX connect() 至 /run/crossex-md/md.sock，且在 crossex-md 重启后仍可复连。
set -euo pipefail

SOCK_PATH="${1:-/run/crossex-md/md.sock}"

probe_connect() {
  systemd-run --wait --pipe --quiet \
    -p User=crossex-exec \
    -p Group=crossex-exec \
    -p SupplementaryGroups=crossex-ipc \
    -p ProtectSystem=strict \
    -p ProtectHome=yes \
    -p PrivateTmp=true \
    -p NoNewPrivileges=true \
    -p MemoryMax=192M \
    -p MemorySwapMax=0 \
    -p RestrictAddressFamilies="AF_INET AF_INET6 AF_UNIX" \
    -- timeout 10 python3 -c "
import socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(3.0)
s.connect(sys.argv[1])
s.close()
print('UDS_CONNECT_OK', sys.argv[1])
" "${SOCK_PATH}"
}

echo "[1/3] 首次验证 ProtectSystem=strict 下 AF_UNIX connect()"
probe_connect

echo "[2/3] 重启 crossex-md.service 并等待就绪"
systemctl restart crossex-md.service
systemctl is-active --quiet crossex-md.service

echo "[3/3] 复测 crossex-md 重启后 AF_UNIX connect()"
probe_connect
echo "ALL_UDS_SANDBOX_CHECKS_PASSED"
