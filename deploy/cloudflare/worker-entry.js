/**
 * TrailForge Cloudflare Worker + Static Assets Entrypoint.
 *
 * Wraps `pages-proxy-worker.js` for Cloudflare Workers with Static Assets
 * (configured with `binding = "ASSETS"`, `not_found_handling = "single-page-application"`,
 * and `run_worker_first = ["/api", "/api/*", "/mcp", "/mcp/*", "/.well-known/oauth-*"]`).
 *
 * Required Worker environment variables / secrets:
 *   RAILWAY_API_ORIGIN    = "https://api.example.com" (plain text var)
 *   ORIGIN_SHARED_SECRET  = "<same-secret-as-TRAILFORGE_ORIGIN_SHARED_SECRET>" (secret)
 */
import { onRequest } from "./pages-proxy-worker.js";

export default {
  async fetch(request, env, ctx) {
    return onRequest({
      request,
      env,
      next: () => env.ASSETS.fetch(request),
      waitUntil: (promise) => ctx.waitUntil(promise),
    });
  },
};
