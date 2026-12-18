#!/bin/bash
# A股选股与个股分析 —— 启动脚本
# 用法：bash start.sh            （默认端口 8010）
#      ASHARE_PORT=8011 bash start.sh
set -e
cd "$(dirname "$0")"
PORT="${ASHARE_PORT:-8010}"
MIRROR="${PIP_MIRROR:-https://pypi.tuna.tsinghua.edu.cn/simple}"

echo "========================================"
echo " A股选股与个股分析 · 本地服务"
echo " 工作目录: $(pwd)"
echo "========================================"

if [ ! -x ".venv/bin/python" ]; then
  echo "[1/3] 首次运行：创建虚拟环境 .venv ..."
  python3 -m venv .venv
else
  echo "[1/3] 已存在虚拟环境 .venv"
fi

echo "[2/3] 检查依赖 ..."
if ! .venv/bin/python -c "import fastapi, uvicorn, akshare, pandas, openpyxl" >/dev/null 2>&1; then
  echo "      缺少依赖，开始安装（首次约 1-3 分钟，走清华镜像；失败会自动重试官方源）"
  .venv/bin/python -m pip install --upgrade pip -i "$MIRROR" >/dev/null 2>&1 || true
  if ! .venv/bin/python -m pip install -r requirements.txt -i "$MIRROR"; then
    echo "      镜像安装失败，改用官方 PyPI 重试 ..."
    .venv/bin/python -m pip install -r requirements.txt
  fi
  echo "      依赖安装完成"
else
  echo "      依赖已就绪（akshare / fastapi / uvicorn / pandas / openpyxl）"
fi

echo "[3/3] 启动服务： http://127.0.0.1:${PORT}"
echo
echo "  首次使用请先点右上角「刷新数据」："
echo "    - 全市场约 5200 只，行情快照约 20 秒"
echo "    - 财务/资金/日线首次全量约 6-12 分钟（8 核并发，可断点续拉）"
echo "    - 之后每天增量刷新约 1-3 分钟"
echo
echo "  每日 15:30 自动扫描：运行 bash setup_schedule.sh 安装定时任务"
echo "  仅供研究参考，不构成投资建议。"
echo

exec .venv/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port "$PORT"
