# syntax=docker/dockerfile:1
#
# Production image of the shop (Shopware 6), as in the Shopware hosting guide
# (developer.shopware.com/docs/guides/hosting/installation-updates/docker.html):
# shopware-cli installs the dependencies and builds the administration and storefront
# assets, the result is copied into the official FrankenPHP base image (port 8000).
# The image never installs nor migrates by itself: the `init` service of
# docker-compose.coolify.yml runs the Deployment Helper (install on first start, update after).

ARG PHP_VERSION=8.3

FROM ghcr.io/shopware/shopware-cli:latest-php-${PHP_VERSION} AS build
ADD . /src
WORKDIR /src
RUN --mount=type=cache,target=/root/.composer \
    --mount=type=cache,target=/root/.npm \
    /usr/local/bin/entrypoint.sh shopware-cli project ci /src

FROM ghcr.io/shopware/docker-base:${PHP_VERSION}-frankenphp
COPY --from=build --chown=82 --link /src /var/www/html
