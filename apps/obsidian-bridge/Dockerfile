# Debian slim rather than Alpine: pydantic-core and the rest of the FastAPI /
# MCP stack ship manylinux wheels, so this builds without a compiler.
FROM docker.io/library/python:3.14-slim AS base

COPY ./requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

# Matches the `node` user (uid 1000) that owns the OpenClaw PVC this runs
# beside: the bridge writes captures and transcripts into the shared vault,
# so a different uid cannot write the volume.
USER 1000
WORKDIR /app
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1

# The unit tests run here, on a disposable vault. The last stage takes the code
# from this one, so an image can't be built from code that fails them.
FROM base AS test

COPY ./src/bridge /app/bridge
COPY ./tests /tests

RUN PYTHONDONTWRITEBYTECODE=1 python -m unittest discover --start-directory /tests --buffer

FROM base

COPY --from=test /app/bridge /app/bridge

CMD ["python", "-m", "bridge.main"]
