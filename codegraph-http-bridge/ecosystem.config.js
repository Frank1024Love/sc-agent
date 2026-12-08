/**
 * PM2 Ecosystem Config for CodeGraph HTTP Bridge
 *
 * Usage:
 *   pm2 start ecosystem.config.js
 *   pm2 restart codegraph-http
 *   pm2 logs codegraph-http
 */
module.exports = {
  apps: [
    {
      name: 'codegraph-http',
      script: './server.js',
      cwd: __dirname,
      instances: 1,
      exec_mode: 'fork',
      // Use Node 24 for node:sqlite support (system Node 20 doesn't have it)
      interpreter: '/home/momobot/.local/node24/bin/node',
      // V8 flag required by codegraph's tree-sitter WASM grammars
      node_args: '--liftoff-only',
      env: {
        NODE_ENV: 'production',
        CODEGRAPH_HTTP_PORT: '3004',
        CODEGRAPH_HTTP_TOKEN: 'soulchill-team-2026',
        CODEGRAPH_REPOS_ROOT: '/home/momobot/repos',
        // LRU cache: max 10 engines in memory (~50MB each)
        CODEGRAPH_MAX_ENGINES: '10',
        CODEGRAPH_SESSION_TTL_MS: '600000',
        // Pre-warm most-used projects on startup (others load on-demand)
        CODEGRAPH_PREWARM: [
          '/home/momobot/repos/live/fproject-api',
          '/home/momobot/repos/soulchill/room-web',
          '/home/momobot/repos/soulchill/user-web',
        ].join(','),
      },
      // Log settings
      log_date_format: 'YYYY-MM-DD HH:mm:ss',
      error_file: './logs/error.log',
      out_file: './logs/out.log',
      merge_logs: true,
      max_memory_restart: '1G',
      autorestart: true,
      max_restarts: 10,
      restart_delay: 3000,
    },
  ],
};
