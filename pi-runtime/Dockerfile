# Build from repo root:
#   docker build -f pi-runtime/Dockerfile -t gold-bot-pi-runtime .
FROM node:24-alpine

WORKDIR /app

COPY pi-runtime/package.json pi-runtime/package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force

COPY pi-runtime/src ./src

ENV NODE_ENV=production \
    PI_RUNTIME_HOST=0.0.0.0 \
    PI_RUNTIME_PORT=3000

USER node
EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:3000/healthz').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"

CMD ["node", "src/server.mjs"]
