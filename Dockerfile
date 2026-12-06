FROM node:22-bookworm-slim AS build
WORKDIR /web
COPY package*.json ./
RUN if [ -f package-lock.json ]; then npm ci --no-audit --no-fund; else npm install --no-audit --no-fund; fi
COPY index.html vite.config.js ./
COPY src ./src
RUN npm run build

FROM nginx:1.28-alpine
COPY nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /web/dist/ /usr/share/nginx/html/
ENV WEB_BIND_ADDRESS=127.0.0.1 WEB_PORT=18082 PIXIV_BACKEND_URL=http://127.0.0.1:18081
ENV NGINX_ENVSUBST_FILTER="^(WEB_BIND_ADDRESS|WEB_PORT|PIXIV_BACKEND_URL)$"
EXPOSE 18082
