#!/usr/bin/env bash
# 上线前实证门禁：
# 1) 验证 ProtectSystem=strict + SupplementaryGroups=crossex-ipc 下，crossex-exec 可经 /run/crossex-md/md.sock
#    完成真实 HELLO -> WELCOME（SO_PEERCRED + 布局指纹 + 同源单调钟证明）-> GOODBYE(release=true) 端到端握手；
# 2) 验证非授权用户（nobody）无法连接 md.sock，且 crossex-md 用户无法读取交易私钥 .env 与 SQLite（I11）；
# 3) 验证 crossex-md.service 重启后（保留 /run/crossex-md）仍可复连握手。
#
# 安全保护：默认仅允许在 crossex-exec 处于 MODE=off（或尚未配置）时执行重启复测；
# 若确需在在线灰度演练时执行，必须显式传入 --allow-restart-live。
set -euo pipefail

SOCK_PATH="/run/crossex-md/md.sock"
ENV_FILE="/opt/crossex-exec/crossex-exec.env"
EXEC_ROOT="/opt/crossex-exec"
ALLOW_RESTART_LIVE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --allow-restart-live)
      ALLOW_RESTART_LIVE=1
      shift
      ;;
    --env-file)
      ENV_FILE="$2"
      shift 2
      ;;
    --exec-root)
      EXEC_ROOT="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [SOCK_PATH] [--env-file PATH] [--exec-root DIR] [--allow-restart-live]"
      exit 0
      ;;
    *)
      SOCK_PATH="$1"
      shift
      ;;
  esac
done

if [[ "${ALLOW_RESTART_LIVE}" -ne 1 && -f "${ENV_FILE}" ]]; then
  ACTIVE_MODE=$(awk -F= '/^[[:space:]]*CROSSEX_MD_SIDECAR_MODE[[:space:]]*=/ {gsub(/[[:space:]\r]/, "", $2); print tolower($2)}' "${ENV_FILE}" | tail -n 1 || true)
  if [[ -n "${ACTIVE_MODE}" && "${ACTIVE_MODE}" != "off" ]]; then
    echo "REFUSED: ${ENV_FILE} 当前 CROSSEX_MD_SIDECAR_MODE=${ACTIVE_MODE}（非 off），为防止打断在线行情拒绝自动重启 crossex-md.service。" >&2
    echo "若确认进入维护/演练窗口，请显式传入 --allow-restart-live。" >&2
    exit 2
  fi
fi

probe_handshake() {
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
    -p Environment="PYTHONPATH=${EXEC_ROOT}" \
    -- timeout 10 python3 -c "
import json, socket, struct, sys, time
from tools.crossex_exec import _md_layout as L

sock_path = sys.argv[1]
hdr_struct = struct.Struct('<IBBBBQ')

def recv_exact(s, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise RuntimeError('unexpected_eof_during_handshake')
        buf.extend(chunk)
    return bytes(buf)

s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(3.0)
s.connect(sock_path)
t0_m = time.monotonic_ns()
t0_w = time.time_ns()
hello = json.dumps({
    'client_id': 'verify-systemd-uds',
    'session_gen': 1,
    'layout_fingerprint': L.LAYOUT_FINGERPRINT,
    't0_mono_ns': t0_m,
    't0_wall_ns': t0_w,
    'mode': 'shadow',
}, allow_nan=False).encode('utf-8')
s.sendall(hdr_struct.pack(len(hello), L.FRAME_MAGIC, L.PROTOCOL_VERSION, L.MSG_HELLO, L.FLAG_URGENT, 1) + hello)
plen, magic, ver, mtype, _flags, _seq = hdr_struct.unpack(recv_exact(s, hdr_struct.size))
assert magic == L.FRAME_MAGIC and ver == L.PROTOCOL_VERSION and mtype == L.MSG_WELCOME, (magic, ver, mtype)
welcome = json.loads(recv_exact(s, plen).decode('utf-8'))
t2_m = time.monotonic_ns()
assert welcome.get('layout_fingerprint') == L.LAYOUT_FINGERPRINT, welcome
assert welcome.get('top_levels_n') == L.TOP_LEVELS_N, welcome
t1_m = int(welcome['t1_mono_ns'])
assert t0_m <= t1_m <= t2_m, (t0_m, t1_m, t2_m)
gb = json.dumps({'release': True, 'reason': 'verify_probe'}, allow_nan=False).encode('utf-8')
s.sendall(hdr_struct.pack(len(gb), L.FRAME_MAGIC, L.PROTOCOL_VERSION, L.MSG_GOODBYE, L.FLAG_URGENT, 2) + gb)
s.close()
print('UDS_HANDSHAKE_OK', sock_path, f'rtt_us={(t2_m - t0_m) / 1000.0:.1f}', f'fp={L.LAYOUT_FINGERPRINT}')
" "${SOCK_PATH}"
}

probe_security_isolation() {
  echo "[负向门禁 1/2] 验证无 crossex-ipc 组用户（nobody）无法连接 ${SOCK_PATH}"
  systemd-run --wait --pipe --quiet \
    -p User=nobody \
    -p ProtectSystem=strict \
    -p NoNewPrivileges=true \
    -p MemoryMax=128M \
    -p MemorySwapMax=0 \
    -- timeout 10 python3 -c "
import socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(2.0)
try:
    s.connect(sys.argv[1])
except PermissionError:
    print('PEER_DENY_OK')
    sys.exit(0)
finally:
    s.close()
raise SystemExit('SECURITY_FAIL: nobody unexpectedly connected to md.sock')
" "${SOCK_PATH}"

  echo "[负向门禁 2/2] 验证 crossex-md 用户零权限读取交易密钥 .env 与 SQLite (I11)"
  systemd-run --wait --pipe --quiet \
    -p User=crossex-md \
    -p Group=crossex-ipc \
    -p ProtectSystem=strict \
    -p NoNewPrivileges=true \
    -p MemoryMax=128M \
    -p MemorySwapMax=0 \
    -- timeout 10 python3 -c "
import os, sys
for target in sys.argv[1:]:
    if not os.path.exists(target):
        continue
    try:
        with open(target, 'rb') as f:
            f.read(1)
    except PermissionError:
        continue
    raise SystemExit(f'SECURITY_FAIL: crossex-md unexpectedly read {target}')
print('SIDECAR_ZERO_SECRET_OK')
" "${ENV_FILE}" "${EXEC_ROOT}/var/crossex-exec.db"
}

echo "[1/4] 首次验证 ProtectSystem=strict + SO_PEERCRED + 同源单调钟端到端握手"
probe_handshake

echo "[2/4] 验证权限隔离与 I11 零密钥负向门禁"
probe_security_isolation

echo "[3/4] 重启 crossex-md.service 并等待 Type=notify 就绪"
systemctl restart crossex-md.service
systemctl is-active --quiet crossex-md.service

echo "[4/4] 复测 crossex-md 重启后端到端握手"
probe_handshake
echo "ALL_UDS_SANDBOX_CHECKS_PASSED"
