#!/usr/bin/env bash
# ==============================================================================
# install-test-host.example.com.sh —— 在 Linux KVM 节点上安装 kvmconsole 技术栈
#
# 依据：docs/design/kvm-console-final-design.md §15（一期不引入 RabbitMQ / Celery /
#       Redis，状态库只有 PostgreSQL，时序只有 VictoriaMetrics）+ backend/pyproject.toml
#       的精确钉版（fastapi 0.165.0 / sqlalchemy 2.1.9 / ruff 0.17.6）。
#
# 用法（在目标机上以 root 运行）：
#   bash install-test-host.example.com.sh                     # 全量安装
#   bash install-test-host.example.com.sh --only base,node    # 只跑指定阶段
#   bash install-test-host.example.com.sh --skip qemu         # 跳过指定阶段
#   bash install-test-host.example.com.sh --dry-run           # 只打印将执行的步骤
#
# 阶段名：mirrors base cli node python go libvirt qemu postgres verify
#
# 设计约束：
#   1. 幂等——每一项先检查现状，达标即跳过；
#   2. 不静默降级——版本不达标记为 FAIL 并给出退出码 1，不写"已安装"；
#   3. 所有下载走国内镜像（apt 阿里云 / pip 清华 / npm npmmirror / go goproxy.cn）；
#   4. QEMU 不落仓库源里的低版本：默认从 /root 下已下载的源码包编译；
#   5. 不改动已有业务配置，只在首次运行时备份 apt 源。
# ==============================================================================
set -Eeuo pipefail

# ── 镜像与基线（改版本只改这里）───────────────────────────────────────────────
PIP_MIRROR="https://pypi.tuna.tsinghua.edu.cn/simple"
PIP_HOST="pypi.tuna.tsinghua.edu.cn"
NPM_REG="https://registry.npmmirror.com"
NODE_BIN_MIRROR="https://registry.npmmirror.com/-/binary/node"
GO_MIRROR="https://mirrors.aliyun.com/golang"
GO_PROXY="https://goproxy.cn,direct"
APT_MIRROR="https://mirrors.aliyun.com"
PGDG_MIRROR="https://mirrors.tuna.tsinghua.edu.cn/postgresql/repos/apt"
UV_PY_MIRROR="https://registry.npmmirror.com/-/binary/python-build-standalone"

BASE_PY=3.14
BASE_NODE=26
BASE_GO=1.27.4
BASE_KVM_MIN=11.1.3
BASE_LIBVIRT=12.0.0
BASE_PG=18

ALL_STAGES="mirrors base cli node python pydeps go libvirt qemu postgres verify"
ONLY=""
SKIP=""
DRY_RUN=0
LOGFILE="/var/log/kvmconsole-install.$(date +%Y%m%d-%H%M%S).log"
declare -a RESULTS=()

# ── 输出与记录 ────────────────────────────────────────────────────────────────
c_ok()   { printf '  \033[32m[ OK ]\033[0m %s\n' "$*"; }
c_warn() { printf '  \033[33m[WARN]\033[0m %s\n' "$*"; }
c_fail() { printf '  \033[31m[FAIL]\033[0m %s\n' "$*"; }
c_info() { printf '  [ .. ] %s\n' "$*"; }
step()   { printf '\n\033[1m=== %s ===\033[0m\n' "$*"; }
record() { RESULTS+=("$1|$2|$3"); }   # 名称|状态|实测值
die()    { c_fail "$*"; exit 1; }
run() {
  # 统一入口：dry-run 只打印，正常执行并把 stdout/stderr 一并写日志
  if [ "$DRY_RUN" -eq 1 ]; then printf '  $ %s\n' "$*"; return 0; fi
  printf '  $ %s\n' "$*" >>"$LOGFILE"
  if ! "$@" >>"$LOGFILE" 2>&1; then
    printf '  \033[31m命令失败\033[0m: %s（详见 %s）\n' "$*" "$LOGFILE"
    return 1
  fi
}
version_ge() {  # version_ge 11.1.2 11.1.3
  [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]
}
need_root() { [ "$(id -u)" -eq 0 ] || die "必须以 root 运行"; }

# ── 参数解析 ──────────────────────────────────────────────────────────────────
while [ $# -gt 0 ]; do
  case "$1" in
    --only) ONLY="${2:-}"; shift 2 ;;
    --skip) SKIP="${2:-}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,28p' "$0"; exit 0 ;;
    *) die "未知参数：$1" ;;
  esac
done

wanted() {
  local s="$1"
  case " $SKIP " in *" $s "*) return 1 ;; esac
  [ -z "$ONLY" ] && return 0
  case ",$ONLY," in *",$s,"*) return 0 ;; *) return 1 ;; esac
}

need_root
touch "$LOGFILE" || die "无法写日志 $LOGFILE"
printf '安装日志：%s\n' "$LOGFILE"

. /etc/os-release
case "${ID:-}" in
  ubuntu|debian) : ;;
  *) die "只支持 Ubuntu / Debian，当前 ID=${ID:-unknown}" ;;
esac
CODENAME="${VERSION_CODENAME:-}"
[ -n "$CODENAME" ] || die "无法确定发行版代号（VERSION_CODENAME 为空）"
ARCH="$(dpkg --print-architecture)"
printf '系统：%s %s（%s / %s）\n' "${PRETTY_NAME:-$ID}" "$CODENAME" "$ARCH" "$(uname -r)"

# ── 1. 镜像源 ─────────────────────────────────────────────────────────────────
stage_mirrors() {
  step "1. 软件源换成国内镜像"
  local f
  for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list; do
    [ -f "$f" ] || continue
    [ -f "${f}.kvmconsole-bak" ] || cp -a "$f" "${f}.kvmconsole-bak"
    sed -i -E \
      -e "s#https?://(archive|security)\.ubuntu\.com(:[0-9]+)?/ubuntu/?#${APT_MIRROR}/ubuntu/#g" \
      -e "s#https?://(deb|ftp)\.debian\.org/debian/?#${APT_MIRROR}/debian/#g" \
      -e "s#https?://security\.debian\.org(/debian-security)?/?#${APT_MIRROR}/debian-security/#g" \
      "$f"
  done
  run apt-get update -o Acquire::Retries=3 || die "apt update 失败（检查网络或镜像源）"
  record "apt 源" OK "$APT_MIRROR"

  # pip 全局配置
  if [ "$DRY_RUN" -eq 0 ]; then
    cat >/etc/pip.conf <<EOF
[global]
index-url = ${PIP_MIRROR}
trusted-host = ${PIP_HOST}
timeout = 60
EOF
  fi
  c_ok "pip 已指向 ${PIP_MIRROR}"
  record "pip 源" OK "tuna"
}

# ── 2. 基础包 ─────────────────────────────────────────────────────────────────
stage_base() {
  step "2. 基础构建与运维包"
  local pkgs=(ca-certificates curl wget git make jq unzip xz-utils tar
              build-essential pkg-config python3 python3-pip python3-venv python3-dev
              libssl-dev libxml2-dev libglib2.0-dev libpixman-1-dev libslirp-dev
              zlib1g-dev libfdt-dev ninja-build meson
              nftables iproute2 bridge-utils dnsmasq-base lvm2 acl genisoimage)
  run env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${pkgs[@]}" \
    || die "基础包安装失败"
  c_ok "基础包就绪（${#pkgs[@]} 个）"
  record "基础包" OK "${#pkgs[@]} 个"
}

# ── 3. CLI 工具（fd/bat 需软链，非交互 shell 不读 alias）─────────────────────
stage_cli() {
  step "3. 检索类 CLI 工具"
  run env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ripgrep fd-find bat fzf || c_warn "部分 CLI 包安装失败，继续"
  [ "$DRY_RUN" -eq 0 ] || return 0
  command -v fdfind >/dev/null && ln -sfn "$(command -v fdfind)" /usr/local/bin/fd || true
  command -v batcat  >/dev/null && ln -sfn "$(command -v batcat)"  /usr/local/bin/bat || true
  local missing=""
  local t; for t in rg fd bat fzf; do command -v "$t" >/dev/null || missing="$missing $t"; done
  if [ -n "$missing" ]; then c_warn "缺失：$missing"; record "CLI 工具" WARN "缺$missing"
  else c_ok "rg/fd/bat/fzf 均在 PATH"; record "CLI 工具" OK "rg fd bat fzf"; fi
}

# ── 4. Node 26 + pnpm ────────────────────────────────────────────────────────
stage_node() {
  step "4. Node ${BASE_NODE} + pnpm"
  if command -v node >/dev/null; then
    local cur; cur="$(node -v | sed 's/^v//')"
    if [ "${cur%%.*}" -ge "$BASE_NODE" ]; then
      c_ok "已满足：node ${cur}"; record "node" OK "$cur"
      stage_node_pnpm; return 0
    fi
    c_warn "现有 node ${cur} 低于基线，覆盖安装"
  fi
  local sums fname
  sums="$(curl -fsSL --max-time 30 "${NODE_BIN_MIRROR}/latest-v${BASE_NODE}.x/SHASUMS256.txt")" \
    || die "无法获取 Node 版本清单（${NODE_BIN_MIRROR}）"
  fname="$(printf '%s\n' "$sums" | awk '/linux-x64\.tar\.xz$/ {print $2; exit}')"
  [ -n "$fname" ] || die "未在清单中找到 linux-x64 包"
  run curl -fL --retry 3 --max-time 600 -o "/tmp/${fname}" "${NODE_BIN_MIRROR}/latest-v${BASE_NODE}.x/${fname}" \
    || die "Node 下载失败"
  run tar -xJf "/tmp/${fname}" -C /usr/local --strip-components=1 || die "Node 解包失败"
  [ "$DRY_RUN" -eq 0 ] || return 0
  hash -r
  c_ok "node $(node -v)"
  record "node" OK "$(node -v)"
  stage_node_pnpm
}

stage_node_pnpm() {
  [ "$DRY_RUN" -eq 0 ] || return 0
  npm config set registry "$NPM_REG" >/dev/null 2>&1 || true
  if command -v pnpm >/dev/null; then
    c_ok "pnpm $(pnpm -v)"; record "pnpm" OK "$(pnpm -v)"; return 0
  fi
  if corepack enable >/dev/null 2>&1 && corepack prepare pnpm@latest --activate >/dev/null 2>&1; then
    c_ok "pnpm $(pnpm -v)（corepack）"; record "pnpm" OK "$(pnpm -v)"
  else
    npm install -g pnpm --registry "$NPM_REG" >/dev/null 2>&1 \
      && { c_ok "pnpm $(pnpm -v)"; record "pnpm" OK "$(pnpm -v)"; } \
      || { c_warn "pnpm 安装失败"; record "pnpm" FAIL "install failed"; }
  fi
}

# ── 5. Python 3.14 ───────────────────────────────────────────────────────────
stage_python() {
  step "5. Python ${BASE_PY}"
  if command -v "python${BASE_PY}" >/dev/null; then
    c_ok "已满足：$(python${BASE_PY} -V 2>&1)"; record "python" OK "$(python${BASE_PY} -V 2>&1)"; return 0
  fi
  # 首选 uv（免编译，python-build-standalone 走 npmmirror）
  if ! command -v uv >/dev/null && [ "$DRY_RUN" -eq 0 ]; then
    python3 -m pip install --break-system-packages -q --index-url "$PIP_MIRROR" uv 2>/dev/null \
      || python3 -m pip install -q --index-url "$PIP_MIRROR" uv 2>/dev/null || true
  fi
  if command -v uv >/dev/null; then
    if run env UV_PYTHON_INSTALL_MIRROR="$UV_PY_MIRROR" uv python install "$BASE_PY"; then
      [ "$DRY_RUN" -eq 0 ] || return 0
      local pybin; pybin="$(uv python find "$BASE_PY" 2>/dev/null || true)"
      if [ -n "$pybin" ]; then
        ln -sfn "$pybin" "/usr/local/bin/python${BASE_PY}"
        ln -sfn "$pybin" "/usr/local/bin/python3.14"
        c_ok "$(python3.14 -V 2>&1) -> $pybin"
        record "python" OK "$(python3.14 -V 2>&1)"
        return 0
      fi
    fi
    c_warn "uv 安装 Python 失败，尝试源码编译"
  fi
  # 兜底：源码编译（耗时 10-20 分钟）。版本号从 python.org 实时取 3.14 最新补丁
  local tarball url
  url="$(curl -fsSL --max-time 30 https://www.python.org/ftp/python/ 2>/dev/null \
        | grep -oE '3\.14\.[0-9]+/' | sort -V | tail -1 || true)"
  [ -n "$url" ] || die "无法确定 Python 3.14 补丁版本；请手动安装后重跑"
  tarball="Python-${url%/}.tgz"
  run curl -fL --retry 3 --max-time 900 -o "/tmp/${tarball}" "https://www.python.org/ftp/python/${url%/}/${tarball}" \
    || die "Python 源码下载失败"
  run tar -xf "/tmp/${tarball}" -C /tmp || die "解包失败"
  run bash -c "cd /tmp/Python-${url%/} && ./configure --prefix=/usr/local --enable-shared --with-ensurepip=install"
  run bash -c "cd /tmp/Python-${url%/} && make -j\"\$(nproc)\""
  run bash -c "cd /tmp/Python-${url%/} && make altinstall"
  [ "$DRY_RUN" -eq 0 ] || return 0
  ldconfig || true
  c_ok "$(python3.14 -V 2>&1)"
  record "python" OK "$(python3.14 -V 2>&1)"
}

# ── 5b. 后端 Python 依赖（按 pyproject.toml 精确钉版）────────────────────────
stage_pydeps() {
  step "5b. 后端 venv 与依赖（fastapi 0.165.0 / sqlalchemy 2.1.9 / ruff 0.17.6）"
  local spec="/root/kvmconsole-backend/requirements-dev.txt"
  [ -f "$spec" ] || { c_warn "未找到 $spec，跳过；先把仓库 backend/requirements-dev.txt scp 过去"; record "后端依赖" SKIP "no requirements"; return 0; }
  local venv="/opt/kvmconsole/.venv"
  if [ ! -x "$venv/bin/python" ]; then
    run python3.14 -m venv "$venv" || die "创建 venv 失败"
  fi
  run bash -c "'$venv/bin/python' -m pip install --upgrade pip setuptools wheel --index-url '$PIP_MIRROR'" \
    || die "venv 基础工具安装失败"
  run bash -c "'$venv/bin/python' -m pip install --index-url '$PIP_MIRROR' -r '$spec'" \
    || die "后端依赖安装失败"
  [ "$DRY_RUN" -eq 0 ] || return 0
  # 验收：把 pyproject 的钉版逐个 import，不能只看 pip 退出码
  local bad=""
  local chk
  for chk in "fastapi==0.165.0" "sqlalchemy==2.1.9" "pydantic==2.14.4" "uvicorn==0.55.0" "ruff==0.17.6"; do
    "$venv/bin/python" -c "import importlib.metadata as m; n,v='$chk'.split('=='); assert m.version(n)==v, (n,m.version(n),v)" 2>/dev/null \
      || bad="$bad $chk"
  done
  if [ -n "$bad" ]; then c_warn "钉版不符：$bad"; record "后端依赖" WARN "钉版不符:$bad"
  else c_ok "venv 就绪：$($venv/bin/python -V)，钉版全部匹配"; record "后端依赖" OK "exact pins"; fi
}

# ── 6. Go ────────────────────────────────────────────────────────────────────
stage_go() {
  step "6. Go ${BASE_GO}"
  if command -v go >/dev/null; then
    local cur; cur="$(go version | awk '{print $3}' | sed 's/^go//')"
    if version_ge "$cur" "$BASE_GO"; then
      c_ok "已满足：go ${cur}"; record "go" OK "$cur"; stage_go_env; return 0
    fi
    c_warn "现有 go ${cur} 低于基线，覆盖安装"
  fi
  local url="${GO_MIRROR}/go${BASE_GO}.linux-${ARCH}.tar.gz"
  run curl -fL --retry 3 --max-time 900 -o "/tmp/go${BASE_GO}.tar.gz" "$url" \
    || die "Go 下载失败（$url）"
  run rm -rf /usr/local/go
  run tar -C /usr/local -xzf "/tmp/go${BASE_GO}.tar.gz" || die "Go 解包失败"
  [ "$DRY_RUN" -eq 0 ] || return 0
  ln -sfn /usr/local/go/bin/go /usr/local/bin/go
  ln -sfn /usr/local/go/bin/gofmt /usr/local/bin/gofmt
  c_ok "$(go version)"
  record "go" OK "$(go version | awk '{print $3}')"
  stage_go_env
}

stage_go_env() {
  [ "$DRY_RUN" -eq 0 ] || return 0
  go env -w GOPROXY="$GO_PROXY" >/dev/null 2>&1 || true
  go env -w GOSUMDB=sum.golang.google.cn >/dev/null 2>&1 || true
  c_ok "GOPROXY=$(go env GOPROXY)"
}

# ── 7. libvirt ───────────────────────────────────────────────────────────────
stage_libvirt() {
  step "7. libvirt + libvirt-dev（cgo 构建期必需）"
  run env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      libvirt-daemon-system libvirt-clients libvirt-dev virtinst qemu-utils \
    || die "libvirt 安装失败"
  run systemctl enable --now libvirtd || c_warn "libvirtd 启动失败（无 systemd 时忽略）"
  [ "$DRY_RUN" -eq 0 ] || return 0
  local lv="absent"
  lv="$(libvirtd --version 2>/dev/null | awk '{print $NF}' || echo absent)"
  if version_ge "$lv" "$BASE_LIBVIRT"; then
    c_ok "libvirtd ${lv}"; record "libvirt" OK "$lv"
  else
    c_warn "libvirtd ${lv} 低于基线 ${BASE_LIBVIRT}（发行版仓库上限）；如需 12.x 需源码编译"
    record "libvirt" WARN "$lv < ${BASE_LIBVIRT}"
  fi
  if pkg-config --exists libvirt; then c_ok "libvirt-dev 可用（pkg-config 通过）"
  else c_warn "pkg-config 找不到 libvirt，cgo 构建会失败"; fi
}

# ── 8. QEMU（从 /root 已下载的源码编译，不用仓库低版本）──────────────────────
stage_qemu() {
  step "8. QEMU（源码编译，≥${BASE_KVM_MIN}）"
  # 必须以 /usr/bin/qemu-system-x86_64 为准：libvirt 的 qemu driver 按这个绝对路径
  # 找二进制（不是 PATH），装到 /usr/local/bin 只是影子，virsh 仍会起 10.2.1。
  local cur="absent"
  if [ -x /usr/bin/qemu-system-x86_64 ] && [ "$DRY_RUN" -eq 0 ]; then
    cur="$(/usr/bin/qemu-system-x86_64 --version | head -1 | awk '{print $4}')"
    if version_ge "$cur" "$BASE_KVM_MIN"; then
      local i386cur="absent"
      [ -x /usr/bin/qemu-system-i386 ] && i386cur="$(/usr/bin/qemu-system-i386 --version | head -1 | awk '{print $4}')"
      if version_ge "$i386cur" "$BASE_KVM_MIN"; then
        c_ok "已满足：x86_64 ${cur} / i386 ${i386cur}"; record "qemu" OK "$cur"; return 0
      fi
      c_warn "x86_64 已达标但 i386 仍是 ${i386cur}，重编以覆盖两个模拟器"
    else
      c_warn "现有 /usr/bin/qemu-system-x86_64 ${cur} 低于基线，编译后直接覆盖系统路径"
    fi
  fi
  local src=""
  src="$(ls -1d /root/qemu-*.tar.* 2>/dev/null | sort -V | tail -1 || true)"
  [ -n "$src" ] || src="$(ls -1d /root/qemu-[0-9]* 2>/dev/null | sort -V | tail -1 || true)"
  [ -n "$src" ] || die "未在 /root 找到 qemu 源码包（期望 /root/qemu-*.tar.xz 或已解包目录）"
  c_info "源码：$src"
  local dir
  case "$src" in
    *.tar.*)
      run tar -xf "$src" -C /tmp || die "QEMU 源码解包失败"
      dir="$(ls -1d /tmp/qemu-[0-9]* 2>/dev/null | sort -V | tail -1)"
      ;;
    *) dir="$src" ;;
  esac
  [ -n "$dir" ] && [ -d "$dir" ] || die "QEMU 源码目录不存在"
  # meson / ninja 已由 apt 提供（本项目目标机仓库有 meson 1.10.1 + ninja 1.13.2），
  # 不走 pip：configure 自建 venv 会绕过 /etc/pip.conf，版本漂移不可控。
  for dep in meson ninja pkg-config; do
    command -v "$dep" >/dev/null 2>&1 || die "缺少构建依赖 $dep，请先跑 base 阶段"
  done
  # prefix 必须是 /usr：覆盖 dpkg 安装的 /usr/bin/qemu-system-x86_64 与 qemu-img，
  # 让 libvirt、virsh、backup job 全部落到同一份二进制。绝不用 /usr/local 另装一份。
  if [ "$DRY_RUN" -eq 0 ] && command -v dpkg >/dev/null; then
    run apt-mark hold qemu-system-x86 qemu-utils || c_warn "apt-mark hold 失败，后续 apt upgrade 可能把 QEMU 降回仓库版本"
  fi
  # i386-softmmu 必须一起编：libvirt 的 x86 capabilities 同时列了 qemu-system-i386，
  # 只编 x86_64 会留下一个 10.2.1 的 i386 模拟器，32 位 guest 仍走旧二进制。
  run bash -c "cd '$dir' && ./configure --prefix=/usr --target-list=x86_64-softmmu,i386-softmmu --enable-kvm --disable-docs --disable-werror"
  run bash -c "cd '$dir' && make -j\"\$(nproc)\""
  run bash -c "cd '$dir' && make install"
  [ "$DRY_RUN" -eq 0 ] || return 0
  hash -r
  # 验收必须打系统路径，不能打 PATH 里第一个
  local ver; ver="$(/usr/bin/qemu-system-x86_64 --version | head -1 | awk '{print $4}')"
  if version_ge "$ver" "$BASE_KVM_MIN"; then
    c_ok "QEMU ${ver} -> /usr/bin/qemu-system-x86_64（系统路径已覆盖）"
    c_info "qemu-img: $(/usr/bin/qemu-img --version | head -1)"
    record "qemu" OK "$ver"
  else
    c_fail "编译后 /usr/bin/qemu-system-x86_64 仍是 ${ver}，覆盖失败"; record "qemu" FAIL "$ver"
  fi
  # 把 apt 遗留的独立 microvm 二进制归一到主程序；spice 是包装脚本（exec 主程序），
  # amd64 是指向主程序的软链，两者自动跟随，无需处理。
  if [ -f /usr/bin/qemu-system-x86_64-microvm ] && [ ! -L /usr/bin/qemu-system-x86_64-microvm ] && [ "$DRY_RUN" -eq 0 ]; then
    ln -sfn qemu-system-x86_64 /usr/bin/qemu-system-x86_64-microvm
    c_ok "qemu-system-x86_64-microvm -> qemu-system-x86_64（软链）"
  fi
  local i386v="absent"
  [ -x /usr/bin/qemu-system-i386 ] && i386v="$(/usr/bin/qemu-system-i386 --version | head -1 | awk '{print $4}')"
  if version_ge "$i386v" "$BASE_KVM_MIN"; then
    c_ok "qemu-system-i386 ${i386v}"; record "qemu-i386" OK "$i386v"
  else
    c_warn "qemu-system-i386 仍是 ${i386v}"; record "qemu-i386" WARN "$i386v"
  fi
  if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then c_ok "/dev/kvm 可读写"; record "/dev/kvm" OK "rw"
  else c_warn "/dev/kvm 不可用 —— S1/S4 无法执行（DIE 级）"; record "/dev/kvm" FAIL "unavailable"; fi
}

# ── 9. PostgreSQL 18 ────────────────────────────────────────────────────────
stage_postgres() {
  step "9. PostgreSQL ${BASE_PG}"
  if command -v psql >/dev/null && [ "$DRY_RUN" -eq 0 ]; then
    local cur; cur="$(psql --version | awk '{print $3}')"
    if [ "${cur%%.*}" -ge "$BASE_PG" ]; then
      c_ok "已满足：PostgreSQL ${cur}"; record "postgresql" OK "$cur"; return 0
    fi
  fi
  # 目标机为 Ubuntu 26.04，仓库自带 postgresql-18（18.6）。优先用发行版包，
  # 不再无条件加 PGDG：清华 PGDG 镜像路径在 resolute 上实测 404，加了反而 apt update 失败。
  local cand
  cand="$(apt-cache policy "postgresql-${BASE_PG}" 2>/dev/null | awk '/Candidate:/{print $2}')"
  case "$cand" in
    ''|'(none)' )
      c_warn "仓库无 postgresql-${BASE_PG}，需人工配置 PGDG 后重跑本阶段"
      record "postgresql" FAIL "no candidate in apt"; return 0 ;;
  esac
  c_info "仓库候选：postgresql-${BASE_PG} ${cand}"
  run env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      "postgresql-${BASE_PG}" "postgresql-client-${BASE_PG}" || die "PostgreSQL 安装失败"
  run systemctl enable --now "postgresql@${BASE_PG}-main" \
    || run systemctl enable --now postgresql || c_warn "postgresql 启动失败"
  [ "$DRY_RUN" -eq 0 ] || return 0
  local pgver; pgver="$(psql --version | awk '{print $3}')"
  c_ok "PostgreSQL ${pgver}"
  record "postgresql" OK "$pgver"
}

# ── 10. 验收 ─────────────────────────────────────────────────────────────────
stage_verify() {
  step "10. 验收"
  if [ "$DRY_RUN" -eq 1 ]; then c_info "dry-run 模式跳过验收"; return 0; fi
  local py node go qe lv pg
  py="$(command -v python3.14 >/dev/null && python3.14 -V 2>&1 | awk '{print $2}' || echo absent)"
  node="$(command -v node >/dev/null && node -v | sed 's/^v//' || echo absent)"
  go="$(command -v go >/dev/null && go version | awk '{print $3}' | sed 's/^go//' || echo absent)"
  qe="$( [ -x /usr/bin/qemu-system-x86_64 ] && /usr/bin/qemu-system-x86_64 --version | head -1 | awk '{print $4}' || echo absent )"
  lv="$(command -v libvirtd >/dev/null && libvirtd --version 2>/dev/null | awk '{print $NF}' || echo absent)"
  pg="$(command -v psql >/dev/null && psql --version | awk '{print $3}' || echo absent)"

  printf '\n%-12s %-10s %-12s %s\n' 组件 基线 实测 判定
  printf '%-12s %-10s %-12s %s\n' ---- ---- ---- ----
  printf '%-12s %-10s %-12s %s\n' python "$BASE_PY" "$py" "$([ "$py" != absent ] && version_ge "$py" "$BASE_PY" && echo OK || echo FAIL)"
  printf '%-12s %-10s %-12s %s\n' node "$BASE_NODE" "$node" "$([ "$node" != absent ] && [ "${node%%.*}" -ge "$BASE_NODE" ] && echo OK || echo FAIL)"
  printf '%-12s %-10s %-12s %s\n' go "$BASE_GO" "$go" "$([ "$go" != absent ] && version_ge "$go" "$BASE_GO" && echo OK || echo FAIL)"
  printf '%-12s %-10s %-12s %s\n' qemu "$BASE_KVM_MIN" "$qe" "$([ "$qe" != absent ] && version_ge "$qe" "$BASE_KVM_MIN" && echo OK || echo FAIL)"
  printf '%-12s %-10s %-12s %s\n' libvirt "$BASE_LIBVIRT" "$lv" "$([ "$lv" != absent ] && version_ge "$lv" "$BASE_LIBVIRT" && echo OK || echo WARN)"
  printf '%-12s %-10s %-12s %s\n' postgresql "$BASE_PG" "$pg" "$([ "$pg" != absent ] && [ "${pg%%.*}" -ge "$BASE_PG" ] && echo OK || echo FAIL)"
  printf '%-12s %-10s %-12s %s\n' /dev/kvm rw "$([ -w /dev/kvm ] && echo rw || echo absent)" "$([ -w /dev/kvm ] && echo OK || echo FAIL)"
  printf '\n'
  printf '说明：本脚本不安装 RabbitMQ / Redis / Celery —— 定稿 §15 已明确一期不用。\n'
  printf 'VictoriaMetrics 属控制面组件，未在本节点安装。\n'
}

# ── 执行 ────────────────────────────────────────────────────────────────────
for s in $ALL_STAGES; do
  wanted "$s" || { c_info "跳过阶段：$s"; continue; }
  "stage_$s"
done

if [ "$DRY_RUN" -eq 0 ]; then
  step "结果汇总"
  local_fail=0
  for r in ${RESULTS[@]+"${RESULTS[@]}"}; do
    IFS='|' read -r n st v <<<"$r"
    printf '  %-12s %-6s %s\n' "$n" "$st" "$v"
    if [ "$st" = FAIL ]; then local_fail=$((local_fail+1)); fi
  done
  printf '\n日志：%s\n' "$LOGFILE"
  if [ "$local_fail" -gt 0 ]; then
    printf '\033[31m有 %d 项 FAIL，环境未达标\033[0m\n' "$local_fail"
    exit 1
  fi
  printf '\033[32m全部阶段无 FAIL\033[0m\n'
fi
