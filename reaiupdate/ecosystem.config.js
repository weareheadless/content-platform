module.exports = {
  apps: [
    {
      name: "admin_app",
      cwd: "/REAIupdate",
      script: "reai-venv/bin/python",
      args: "-m uvicorn orchestrators.app:app --host 127.0.0.1 --port 8002 --workers 2",
      env: {
        PYTHONPATH: "/REAIupdate",
        GOOGLE_APPLICATION_CREDENTIALS: "/REAIupdate/service-account.json"
      }
    }
  ]
};
