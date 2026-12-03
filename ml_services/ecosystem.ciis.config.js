// CIIS ML nodes on this server: one process per GPU.
// gpu0 = port 8100 (CUDA device 0), gpu1 = port 8101 (CUDA device 1).
// Identity codes interleave (gpu0 even, gpu1 odd) so the two nodes never hand out the same code.
const common = {
  cwd: "/var/www/CIIS/ml_services",
  script: "api_server.py",
  interpreter: "python3",
  autorestart: true,
  max_restarts: 10,
  restart_delay: 3000,
  kill_timeout: 8000,
  watch: false,
};
const nodeEnv = (gpu, port) => ({
  ML_API_HOST: "0.0.0.0",
  ML_API_PORT: String(port),
  ML_DEVICE: "0",               // index inside CUDA_VISIBLE_DEVICES
  CUDA_VISIBLE_DEVICES: String(gpu),
  ML_PREFER_GPU: "true",
  ML_NODE_ID: `gpu${gpu}`,
  ML_IDENTITY_CODE_STRIDE: "2",
  ML_IDENTITY_CODE_OFFSET: String(gpu),
});
module.exports = {
  apps: [
    { ...common, name: "ciis-ml-api", env: nodeEnv(0, 8100) },
    { ...common, name: "ciis-ml-api-gpu1", env: nodeEnv(1, 8101) },
  ],
};
