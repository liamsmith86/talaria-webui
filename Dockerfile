FROM python:3.15.2-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock hatch_build.py README.md LICENSE /app/
COPY src /app/src
RUN uv sync --locked --no-dev --no-editable --python /usr/local/bin/python

FROM python:3.15.2-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 XDG_CONFIG_HOME=/data TALARIA_CONTAINER=1
ENV PATH="/app/.venv/bin:$PATH"
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
RUN useradd --create-home talaria && mkdir /data && chown talaria /data
USER talaria
VOLUME ["/data"]
EXPOSE 8766
HEALTHCHECK --interval=30s --timeout=3s CMD ["talaria", "healthcheck"]
ENTRYPOINT ["talaria"]
CMD ["--host", "0.0.0.0"]
