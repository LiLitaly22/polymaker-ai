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
CMD ["python", "worker.py"]
