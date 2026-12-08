# SoulChill 数据运营监控系统

每日自动巡检 20 个 Eden 报表，通过异常检测发现数据波动和趋势偏离，并将预警结果发送到钉钉群。

## 快速开始

```bash
# 安装依赖
pip3 install -r scripts/eden_data_ops/requirements.txt

# dry-run（仅打印结果，不发钉钉）
python3 -m scripts.eden_data_ops.main --dry-run

# 正式运行（发送钉钉告警）
python3 -m scripts.eden_data_ops.main
```

## 定时任务配置

Eden 报表数据 T-1 产出，建议每天 10:00 运行。

### macOS crontab

```bash
crontab -e
# 添加以下行：
0 10 * * * cd /Users/momo/dev/sc-agent && /usr/bin/python3 -m scripts.eden_data_ops.main >> /tmp/eden_data_ops.log 2>&1
```

### macOS launchd（推荐）

创建 `~/Library/LaunchAgents/com.soulchill.eden-data-ops.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.soulchill.eden-data-ops</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>-m</string>
        <string>scripts.eden_data_ops.main</string>
    </array>
    <key>WorkingDirectory</key>
    <string>/Users/momo/dev/sc-agent</string>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>10</integer>
        <key>Minute</key>
        <integer>0</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>/tmp/eden_data_ops.log</string>
    <key>StandardErrorPath</key>
    <string>/tmp/eden_data_ops.log</string>
</dict>
</plist>
```

加载定时任务：

```bash
launchctl load ~/Library/LaunchAgents/com.soulchill.eden-data-ops.plist
```

## 配置说明

编辑 `config.yaml` 调整：

- **thresholds** — 异常检测阈值（日环比 / 周环比 / 趋势天数）
- **reports** — 监控的报表列表和维度拆分规则
- **dingtalk** — 钉钉机器人凭据
