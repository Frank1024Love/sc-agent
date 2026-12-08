module.exports = {
  apps: [
    {
      name: "eden-data-ops",
      script: "/home/deploy/sc-agent/.venv/bin/python",
      args: "-m scripts.eden_data_ops.main --config-override=config.server.yaml",
      cwd: "/home/deploy/sc-agent",
      cron_restart: "0 9 * * 1,3,5",
      autorestart: false,
      max_restarts: 0,
      interpreter: "none",
      env: {
        PYTHONUNBUFFERED: "1",
      },
      out_file: "/home/deploy/sc-agent/logs/eden-data-ops-out.log",
      error_file: "/home/deploy/sc-agent/logs/eden-data-ops-err.log",
      log_date_format: "YYYY-MM-DD HH:mm:ss",
      merge_logs: true,
    },
  ],
};
