// PM2 config for the Casamigo MCP system (separate from REAIupdate's ecosystem).
// Usage: pm2 start /MCP/ecosystem.config.js
module.exports = {
  apps: [
    {
      name: "mcp_server",
      cwd: "/MCP",
      script: "/REAIupdate/reai-venv/bin/python",
      args: "mcp_server/server.py",
      env: {
        PYTHONPATH: "/MCP",
        GOOGLE_APPLICATION_CREDENTIALS: "/REAIupdate/service-account.json"
      }
    },
    {
      name: "mcp_scanner",
      cwd: "/MCP",
      script: "/REAIupdate/reai-venv/bin/python",
      args: "scripts/scan_mcp_updates.py --cycle-seconds 3600",
      env: {
        PYTHONPATH: "/MCP",
        GOOGLE_APPLICATION_CREDENTIALS: "/REAIupdate/service-account.json"
      }
    },
    {
      name: "mcp_landing",
      cwd: "/MCP",
      script: "/REAIupdate/reai-venv/bin/python",
      args: "web/landing.py",
      env: {
        PYTHONPATH: "/MCP",
        GOOGLE_APPLICATION_CREDENTIALS: "/REAIupdate/service-account.json",
        MCP_LANDING_HOST: "127.0.0.1",
        MCP_LANDING_PORT: "8766"
      }
    }
  ]
};