/**
 * TrailForge `api` service — Railway Infrastructure as Code.
 *
 * Migrated from railway.toml. Config as Code (railway.toml / railway.json)
 * stopped being read on 2026-12-01. Preview with `railway config plan` and
 * apply with `railway config apply` (`npm install railway`, import `railway/iac`).
 * https://docs.railway.com/infrastructure-as-code
 *
 * `partial` owns only the api service. postgis, worker, volumes, and variables
 * stay dashboard-managed and are not declared here.
 *
 * Build, preDeploy, and start match the former railway.toml. healthcheckTimeout
 * is 300 seconds (was 120). This file does not declare a container image.
 * The running api service uses ghcr.io/jremick/trailforge-backend:latest, and
 * its dashboard start and pre-deploy commands are not in this repository.
 * Confirm both before apply.
 */
import { defineRailway, project, service } from "railway/iac";

export const partial = "api";

export default defineRailway(() => {
  const api = service("api", {
    build: {
      builder: "DOCKERFILE",
      dockerfilePath: "Dockerfile",
    },
    preDeploy: ["alembic upgrade head"],
    start:
      "sh -c 'exec uvicorn trailforge.api.main:app --host 0.0.0.0 --port ${PORT:-8000}'",
    healthcheck: "/api/health",
    healthcheckTimeout: 300,
    deploy: {
      restartPolicyType: "ON_FAILURE",
      restartPolicyMaxRetries: 5,
    },
  });

  return project("trailforge", {
    resources: [api],
  });
});
