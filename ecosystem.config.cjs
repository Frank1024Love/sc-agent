module.exports = {
  apps: [
    {
      name: "sc-agent",
      script: "/home/deploy/sc-agent/.venv/bin/uvicorn",
      args: `server:app --host 0.0.0.0 --port 8200 --workers ${process.env.SC_AGENT_WORKERS || 1}`,
      cwd: "/home/deploy/sc-agent",
      interpreter: "none",
      env: {
        LLM_MODEL: "google/gemini-3.8-flash",
        LLM_MODEL_FAST: "google/gemini-3.8-flash",
        LLM_MODEL_FALLBACK: "alibaba_alt_1/deepseek-v4-flash-0731",
        LLM_BASE_URL: "http://api-moai.momo.com/api/v1",
        LLM_BASE_URL_STRONG: "http://api-moai.momo.com/api/v1",
        VISION_MODEL: "google/gemini-3.8-flash",
        DIRECT_VISION_MODEL: "google/gemini-3.8-flash",
        VISION_MODEL_FALLBACK: "google/gemini-3.8-flash",
        VISION_BASE_URL: "http://api-moai.momo.com/api/v1",
        VISION_ALLOWED_IMAGE_HOSTS: "projectx.momocdn.com",
        VISION_BATCH_SIZE: "4",
        VISION_MAX_IMAGES: "20",
        DATA_DIR: "/home/deploy/sc-agent/data",
        // Outer catastrophic guard; normal stopping is evidence/no-progress based.
        RECURSION_LIMIT: "100",
        TEAM_LENS_TOOL_PROFILE: "teamlens_analysis",
        // Keep the complete safe catalog discoverable, but attach only the
        // highest-priority schemas to each Flash call. One no-progress round
        // expands the prefix automatically, preserving long-tail capability.
        AGENT_MAX_BOUND_TOOLS: "24",
        AGENT_TOOL_EXPANSION_STEP: "12",
        GROUNDING_REVIEW_TIMEOUT_S: "20",
        SYNTHESIS_EVIDENCE_MAX_CHARS: "56000",
        // Normal completion comes from the agent; only duplicate/no-progress
        // protection remains. Zero disables fixed iteration/tool/time cutoffs.
        AGENT_MAX_ITERATIONS_SIMPLE: "0",
        AGENT_MAX_TOOL_CALLS_SIMPLE: "0",
        AGENT_MAX_EXECUTION_SECONDS_SIMPLE: "0",
        AGENT_MAX_ITERATIONS_MODERATE: "0",
        AGENT_MAX_TOOL_CALLS_MODERATE: "0",
        AGENT_MAX_EXECUTION_SECONDS_MODERATE: "0",
        AGENT_MAX_ITERATIONS_COMPLEX: "0",
        AGENT_MAX_TOOL_CALLS_COMPLEX: "0",
        AGENT_MAX_EXECUTION_SECONDS_COMPLEX: "0",
        // Keep the complete tool catalog, but stop repeated searches that do
        // not produce usable evidence. Steering grants a small extra reserve.
        AGENT_MAX_NO_PROGRESS_ROUNDS_SIMPLE: "4",
        AGENT_MAX_NO_PROGRESS_ROUNDS_MODERATE: "5",
        AGENT_MAX_NO_PROGRESS_ROUNDS_COMPLEX: "6",
        AGENT_MAX_CALLS_PER_TOOL: "48",
        AGENT_MAX_SEARCH_CALLS: "24",
        CG_BRIDGE_URL: "http://127.0.0.1:3004",
        CG_BRIDGE_TOKEN: "soulchill-team-2026",
        MEMFORGE_GATEWAY_URL: "http://127.0.0.1:3000",
      },
      max_restarts: 10,
      restart_delay: 3000,
      log_date_format: "YYYY-MM-DD HH:mm:ss Z",
    },
    {
      name: "sc-agent-cleanup",
      script: "/home/deploy/sc-agent/.venv/bin/python",
      args: "scripts/cleanup_old_threads.py --days 90",
      cwd: "/home/deploy/sc-agent",
      interpreter: "none",
      cron_restart: "0 3 * * 0",
      autorestart: false,
      log_date_format: "YYYY-MM-DD HH:mm:ss Z",
    },
    {
      name: "sc-agent-feedback-report",
      script: "/home/deploy/sc-agent/.venv/bin/python",
      args: "-m scripts.feedback_attribution.main",
      cwd: "/home/deploy/sc-agent",
      interpreter: "none",
      cron_restart: "0 8 * * 1",
      autorestart: false,
      max_restarts: 0,
      env: {
        PYTHONUNBUFFERED: "1",
      },
      out_file: "/home/deploy/sc-agent/logs/feedback-report-out.log",
      error_file: "/home/deploy/sc-agent/logs/feedback-report-err.log",
      log_date_format: "YYYY-MM-DD HH:mm:ss Z",
    }
  ]
}
