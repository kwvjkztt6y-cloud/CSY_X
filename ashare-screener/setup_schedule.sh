#!/bin/bash
# 安装 launchd 定时任务：每个工作日 15:30 自动增量刷新 + 扫描 + 落库
set -e
cd "$(dirname "$0")"
PLIST="$HOME/Library/LaunchAgents/com.ashare.screener.daily.plist"
PY="$PWD/.venv/bin/python"
mkdir -p "$HOME/Library/LaunchAgents" logs

if [ ! -x "$PY" ]; then
  echo "未找到虚拟环境，请先运行 bash start.sh 完成依赖安装"
  exit 1
fi

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.ashare.screener.daily</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PY</string>
    <string>$PWD/run_scan.py</string>
  </array>
  <key>WorkingDirectory</key><string>$PWD</string>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>15</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>15</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>15</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>15</integer><key>Minute</key><integer>30</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>15</integer><key>Minute</key><integer>30</integer></dict>
  </array>
  <key>StandardOutPath</key><string>$PWD/logs/launchd.out.log</string>
  <key>StandardErrorPath</key><string>$PWD/logs/launchd.err.log</string>
  <key>RunAtLoad</key><false/>
  <key>EnvironmentVariables</key>
  <dict><key>TQDM_DISABLE</key><string>1</string><key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
</dict>
</plist>
EOF

launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "已安装: $PLIST"
echo "定时: 每周一至周五 15:30（非交易日脚本会自动跳过）"
launchctl list | grep com.ashare.screener.daily || echo "（launchctl 未列出，请检查日志）"
