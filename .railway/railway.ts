/**
 * TrailForge api deploy settings that can be declared without replacing the
 * live image, start command, or pre-deploy command.
 *
 * Railway does not read this file on deploy. Nothing here changes the service
 * until `railway config plan`, then `railway config apply` with Jarel's yes.
 *
 * Builder, start, and preDeploy are omitted on purpose. The live api runs
 * ghcr.io/jremick/trailforge-backend:latest. Its dashboard start and
 * pre-deploy commands are not copied here.
 *
 * https://docs.railway.com/infrastructure-as-code and
 * https://docs.railway.com/config-as-code (checked 2026-12-01) say
 * railway.toml stays readable until 2027-01-01. This api service runs from
 * an image, so it did not read that file. The file stays deleted.
 */
import { defineRailway, project, service } from "railway/iac";

export const partial = "api";

export default defineRailway(() => {
  const api = service("api", {
    healthcheckPath: "/api/health",
    healthcheckTimeout: 300,
    deploy: {
      preDeployTimeoutSeconds: 600,
      restartPolicyType: "ON_FAILURE",
      restartPolicyMaxRetries: 5,
    },
  });

  return project("trailforge", {
    resources: [api],
  });
});
