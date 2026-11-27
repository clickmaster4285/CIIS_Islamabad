module.exports = {
  apps: [
    {
      name: "ml-services-gpu1",
      cwd: "/var/www/ciis-islamabad/ml_services",
      script: "api_server.py",
      interpreter: "/var/www/ciis-islamabad/ml_services/venv/bin/python3",
      env: {
        ML_API_HOST: "0.0.0.0",
        ML_API_PORT: "8101",
        ML_DEVICE: "0",
        CUDA_VISIBLE_DEVICES: "1",
        ML_PREFER_GPU: "true",
        // GPU only: the node refuses to start when the GPU cannot be used (never a silent CPU run).
        ML_GPU_CPU_FALLBACK: "false",
        // Per-process identity counter file + motion clip folder (data/identity_counters.gpu1.json,
        // motion_clips/gpu1/), and interleaved GP/GV/GO numbers so the two nodes never hand
        // out the same code (gpu0 = even, gpu1 = odd).
        ML_NODE_ID: "gpu1",
        ML_IDENTITY_CODE_STRIDE: "2",
        ML_IDENTITY_CODE_OFFSET: "1",
        // Set the same secret in the backend (sent as header X-ML-API-Key). Unset = every route refused (503).
        // ML_API_KEY: "",
      },
      autorestart: true,
      max_restarts: 10,
      restart_delay: 3000,
      watch: false,
      kill_timeout: 8000,
    },
  ],
};
