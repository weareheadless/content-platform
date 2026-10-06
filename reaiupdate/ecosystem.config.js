module.exports = {
  apps: [
    {
      name: "news_processor",
      cwd: "/REAIupdate",
      script: "reai-venv/bin/python",
      args: "pipeline/news_processor.py",
      env: {
        PYTHONPATH: "/REAIupdate",
        GOOGLE_APPLICATION_CREDENTIALS: "/REAIupdate/service-account.json",
        DRIVE_TOKEN_FILE: "/MCP/token.json"
      }
    },
    {
      name: "admin_app",
      cwd: "/REAIupdate",
      script: "reai-venv/bin/python",
      args: "-m uvicorn orchestrators.app:app --host 127.0.0.1 --port 8002 --workers 2",
      env: {
        PYTHONPATH: "/REAIupdate",
        GOOGLE_APPLICATION_CREDENTIALS: "/REAIupdate/service-account.json"
      }
    },
    {
      name: "city_brochures_weekly_refresh",
      cwd: "/REAIupdate",
      script: "bin/launch_city_brochures_weekly.sh",
      interpreter: "none",
      autorestart: false,
      cron_restart: "30 6 * * 1",
      watch: false,
      env: {
        PYTHONPATH: "/REAIupdate",
        GOOGLE_APPLICATION_CREDENTIALS: "/REAIupdate/service-account.json"
      }
    }
  ]
};
