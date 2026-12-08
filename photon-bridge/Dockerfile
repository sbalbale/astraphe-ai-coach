# Build from this directory:  docker build -t astraphe-photon-bridge photon-bridge
# Run exactly ONE replica: the Photon gRPC stream has a single consumer.
# Node 24 is the active LTS (20 reached end of life in April 2026). Pinned by version and
# digest so a rebuild never silently picks up a different base; bump both together.
FROM node:24.23.0-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev

COPY index.mjs lib.mjs ./

ENV PORT=8790
EXPOSE 8790
USER node
CMD ["node", "index.mjs"]
