# syntax=docker/dockerfile:1
# The console (apps/web; DESIGN.md section 12), built from the repository root (make images;
# CI builds it for linux/amd64 and linux/arm64):
#   docker build -f infra/docker/web.Dockerfile --target web .
# Next.js's standalone server on Node, as a non-root user. The API's address
# (CHARGERESOLVE_API_URL) and the console's settings (CONSOLE_*, including its session
# secret) come from the environment at run time, so one image runs behind any address. No
# secrets in the image.

ARG NODE_IMAGE=node:24.22.2-bookworm-slim

FROM ${NODE_IMAGE} AS build
RUN corepack enable
WORKDIR /app/apps/web
COPY apps/web/package.json apps/web/pnpm-lock.yaml apps/web/pnpm-workspace.yaml ./
RUN --mount=type=cache,target=/root/.local/share/pnpm/store pnpm install --frozen-lockfile
COPY apps/web ./
ENV NEXT_TELEMETRY_DISABLED=1
RUN pnpm build

FROM ${NODE_IMAGE} AS web
WORKDIR /app/apps/web
ARG VERSION=dev
ENV NODE_ENV=production PORT=3100 HOSTNAME=0.0.0.0 NEXT_TELEMETRY_DISABLED=1 CHARGERESOLVE_VERSION=${VERSION}
LABEL org.opencontainers.image.source="chargeresolve" org.opencontainers.image.version=${VERSION}
COPY --from=build --chown=node /app/apps/web/.next/standalone ./
COPY --from=build --chown=node /app/apps/web/.next/static ./.next/static
# The site analytics' loader (apps/web/public/analytics.js).
COPY --from=build --chown=node /app/apps/web/public ./public
# The tour's guide, read at request time from the repository's docs (apps/web/src/app/try).
COPY --chown=node docs/TRY_CHARGERESOLVE.md /app/docs/TRY_CHARGERESOLVE.md
USER node
EXPOSE 3100
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["node", "-e", "fetch('http://localhost:3100/auth/failed').then((r) => process.exit(r.ok ? 0 : 1), () => process.exit(1))"]
CMD ["node", "server.js"]
