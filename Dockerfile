FROM node:22-bookworm-slim AS raydium-sdk
WORKDIR /sdk
COPY package.json ./package.json
RUN npm install --omit=dev --no-audit --no-fund

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/usr/local/bin:${PATH}"
WORKDIR /app
COPY --from=raydium-sdk /usr/local/bin/node /usr/local/bin/node
COPY --from=raydium-sdk /sdk/node_modules ./node_modules
COPY Requirements.txt ./Requirements.txt
RUN python -m pip install --no-cache-dir -r Requirements.txt
COPY . .
RUN node --check /app/raydium_launchlab_quote.mjs && node --check /app/raydium_launchlab_trade.mjs && node --input-type=module -e 'import { Raydium, LAUNCHPAD_PROGRAM, PlatformConfig, Curve, toTransferFeeConfig } from "@raydium-io/raydium-sdk-v2"; if (!Raydium || !LAUNCHPAD_PROGRAM || !PlatformConfig || !Curve || !toTransferFeeConfig) process.exit(1)'
CMD ["python", "worker.py"]
