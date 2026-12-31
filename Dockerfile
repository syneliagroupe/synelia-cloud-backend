FROM rustfs/rc:latest AS rustfs-rc
FROM python:3.13-slim AS base
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
COPY --from=rustfs-rc /usr/bin/rc /usr/local/bin/rc
# Modules des clusters Magnum (`synelia_fournisseurs/helm.py`)
COPY --from=alpine/helm:3.22.2 /usr/bin/helm /usr/local/bin/helm
RUN ln -s /usr/local/bin/rc /usr/local/bin/mc
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/app/.venv
COPY pyproject.toml uv.lock ./
COPY apps ./apps
COPY packages ./packages
COPY tools ./tools
RUN uv sync --frozen --no-dev --extra temporal --extra openstack
RUN useradd -r -u 1001 synelia && mkdir -p /home/synelia && chown -R synelia /app /home/synelia
USER synelia
ENV HOME=/home/synelia PATH="/app/.venv/bin:$PATH" PORT=4000
EXPOSE 4000
ENTRYPOINT ["synelia"]
CMD ["api"]
