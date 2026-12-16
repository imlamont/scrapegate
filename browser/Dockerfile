# Shared headless browser: a Playwright server any app on the LAN (or scrapegate) can drive.
#   Python: (await p.chromium.connect("ws://192.168.8.117:8004/<PLAYWRIGHT_TOKEN>"))
#   Node:   await chromium.connect("ws://192.168.8.117:8004/<PLAYWRIGHT_TOKEN>")
# Clients must use Playwright 1.66.x to match this server.
FROM mcr.microsoft.com/playwright:v1.66.0-noble
RUN npm install -g playwright@1.66.0 && npm cache clean --force
USER pwuser
EXPOSE 3000
CMD ["sh", "-c", "exec playwright run-server --host 0.0.0.0 --port 3000 --path \"/${PLAYWRIGHT_TOKEN:?PLAYWRIGHT_TOKEN required}\" --max-clients \"${PLAYWRIGHT_MAX_CLIENTS:-8}\""]
