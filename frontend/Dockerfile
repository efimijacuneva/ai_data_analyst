# syntax=docker/dockerfile:1.7
#
# Frontend image (ADR-014): Node builds the static app, nginx serves it. No Node runtime in
# the final image, no local Node install needed.
#   target "check"   - format check, lint, typecheck and unit tests (docker build --target check)
#   target "runtime" - nginx (non-root) serving dist/ and proxying /api (default target)
# The build stage starts from "check", so an image is never built from code that fails it.

ARG NODE_IMAGE=node:22-alpine
ARG NGINX_IMAGE=nginxinc/nginx-unprivileged:1.28-alpine

FROM ${NODE_IMAGE} AS deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund

FROM deps AS check
COPY . .
RUN npm run check

FROM check AS build
RUN npm run build

FROM ${NGINX_IMAGE} AS runtime
# Where /api is forwarded (rendered into the server config at start-up).
ENV API_UPSTREAM=http://api:8000
COPY nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY nginx/security-headers.conf /etc/nginx/security-headers.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/healthz"]
