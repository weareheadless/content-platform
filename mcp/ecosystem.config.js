// PM2 config for the Casamigo MCP system (separate from REAIupdate's ecosystem).
// Usage: pm2 start /MCP/ecosystem.config.js

const mcpRuntimeEnv = {
  PYTHONPATH: "/MCP",
  MCP_STORAGE_DIR: "/mnt/storage/mcp_storage",
  MCP_LOGS_DIR: "/mnt/storage/mcp_logs",
  TMPDIR: "/mnt/storage/mcp_tmp",
  XDG_CACHE_HOME: "/mnt/storage/mcp_cache",
  HF_HOME: "/mnt/storage/mcp_cache/huggingface",
  TORCH_HOME: "/mnt/storage/mcp_cache/torch"
};

const mcpLogFiles = name => ({
  out_file: `/mnt/storage/mcp_logs/${name}.out.log`,
  error_file: `/mnt/storage/mcp_logs/${name}.err.log`,
  merge_logs: true
});

module.exports = {
  apps: [
    {
      name: "mcp_server",
      cwd: "/MCP",
      script: "/REAIupdate/reai-venv/bin/python",
      args: "mcp_server/server.py",
      ...mcpLogFiles("mcp_server"),
      env: {
        ...mcpRuntimeEnv,
        GOOGLE_APPLICATION_CREDENTIALS: "/REAIupdate/service-account.json"
      }
    },
    {
      name: "mcp_scanner",
      cwd: "/MCP",
      script: "/REAIupdate/reai-venv/bin/python",
      args: "scripts/run_mcp_scanner.py --cycle-seconds 3600 --poll-seconds 2",
      ...mcpLogFiles("mcp_scanner"),
      env: {
        ...mcpRuntimeEnv,
        GOOGLE_APPLICATION_CREDENTIALS: "/REAIupdate/service-account.json"
      }
    },
    {
      name: "mcp_landing",
      cwd: "/MCP",
      script: "/REAIupdate/reai-venv/bin/python",
      args: "web/landing.py",
      ...mcpLogFiles("mcp_landing"),
      env: {
        ...mcpRuntimeEnv,
        GOOGLE_APPLICATION_CREDENTIALS: "/REAIupdate/service-account.json",
        MCP_LANDING_HOST: "127.0.0.1",
        MCP_LANDING_PORT: "8766"
      }
    },
    {
      name: "mcp_admin",
      cwd: "/MCP",
      script: "/REAIupdate/reai-venv/bin/python",
      args: "web/admin.py",
      ...mcpLogFiles("mcp_admin"),
      env: {
        ...mcpRuntimeEnv,
        MCP_ADMIN_HOST: "127.0.0.1",
        MCP_ADMIN_PORT: "8767"
      }
    },
    {
      name: "mcp_jobs",
      cwd: "/MCP",
      script: "/REAIupdate/reai-venv/bin/python",
      args: "scripts/run_catalog_jobs.py --poll-seconds 5",
      ...mcpLogFiles("mcp_jobs"),
      env: {
        ...mcpRuntimeEnv,
        GOOGLE_APPLICATION_CREDENTIALS: "/REAIupdate/service-account.json"
        // The listing reviewer uses the host DeepSeek chain with its own 32k
        // output budget (and a 48k retry), so no model override is configured.
      }
    }
  ]
};
