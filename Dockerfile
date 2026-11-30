# Base images are pinned by digest, Electrum-Mars by commit, and every Python
# package by version and hash (requirements-docker.txt), so a rebuild gets
# exactly what was reviewed. To move a base image: docker pull <tag>, then
# docker inspect --format '{{index .RepoDigests 0}}' <tag>.

# ---------------------------------------------------------------- dashboard
# node:22-slim
FROM node:22-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS web
WORKDIR /web
COPY web-src/package.json web-src/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web-src/ ./
RUN npx tsc --noEmit && npx vite build --outDir /web/dist --emptyOutDir

# ---------------------------------------------------------------- libsecp256k1
# The exact version and modules Electrum-Mars pins (contrib/make_libsecp256k1.sh).
# debian:bookworm-slim
FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS secp
ARG LIBSECP_VERSION=1253a27756540d2ca526b2061d98d54868e9177c
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates build-essential autoconf automake libtool \
 && rm -rf /var/lib/apt/lists/*
RUN git clone https://github.com/bitcoin-core/secp256k1.git /secp \
 && cd /secp && git checkout "${LIBSECP_VERSION}^{commit}" \
 && ./autogen.sh \
 && ./configure --enable-module-recovery --enable-experimental --enable-module-ecdh \
      --disable-benchmark --disable-tests --disable-exhaustive-tests --disable-static --enable-shared \
 && make -j4 \
 && cp -L .libs/libsecp256k1.so.0 /libsecp256k1.so.0

# ---------------------------------------------------------------- Electrum-Mars
# Release 4.4.6 by commit, not by tag: a tag can be moved, a commit can't.
# debian:bookworm-slim
FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS electrum
ARG ELECTRUM_MARS_COMMIT=38837533f86fd5b37a340552fc8324098c8fef5a
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN git init -q /electrum-mars && cd /electrum-mars \
 && git fetch -q --depth 1 https://github.com/marscoin/electrum-mars.git "${ELECTRUM_MARS_COMMIT}" \
 && git checkout -q --detach FETCH_HEAD \
 && test "$(git rev-parse HEAD)" = "${ELECTRUM_MARS_COMMIT}" \
 && rm -rf .git

# ---------------------------------------------------------------- runtime
# python:3.11-slim-bookworm
FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    ATOMICSWAPD_DATA=/data

COPY --from=secp /libsecp256k1.so.0 /usr/local/lib/libsecp256k1.so.0
RUN ldconfig

# Every Python package, hash-checked and from wheels only: Electrum-Mars's
# requirements, native scrypt (fast header checks), cryptography (DNSSEC,
# wallet file encryption), aiohttp, and setuptools to build the two below.
COPY requirements-docker.txt /tmp/requirements-docker.txt
RUN pip install --require-hashes --no-deps --only-binary :all: -r /tmp/requirements-docker.txt \
 && rm /tmp/requirements-docker.txt

COPY --from=electrum /electrum-mars /tmp/electrum-mars
RUN pip install --no-deps --no-build-isolation /tmp/electrum-mars \
 && rm -rf /tmp/electrum-mars \
 && python -c "import electrum_mars.ecc_fast, scrypt; print('electrum-mars ok')"

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY atomicswapd ./atomicswapd
COPY --from=web /web/dist ./atomicswapd/web
RUN pip install --no-deps --no-build-isolation . && pip check && atomicswapd --version

RUN useradd --create-home --uid 1000 maker && mkdir -p /data && chown maker:maker /data
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

EXPOSE 8080
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["atomicswapd"]
