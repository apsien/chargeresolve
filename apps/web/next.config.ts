import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // The Playwright tests run their own server next to `make run-web`, with its own build dir.
  distDir: process.env.NEXT_DIST_DIR ?? ".next",
  // A self-contained server for the image (infra/docker/web.Dockerfile).
  output: "standalone",
  devIndicators: false,
  // Don't let `next dev` write an AGENTS.md into the project.
  agentRules: false,
  // No page may be framed by another site.
  async headers() {
    return [{ source: "/(.*)", headers: [{ key: "Content-Security-Policy", value: "frame-ancestors 'self'" }] }];
  },
};

export default nextConfig;
