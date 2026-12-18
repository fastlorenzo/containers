FROM docker.io/library/python:3.14-alpine

# cryptography signs the GitHub App JWT (RS256); everything else is the
# standard library (http.server, urllib).
COPY ./requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY ./src/pr_gateway /app/pr_gateway

USER 65534:65534
WORKDIR /app
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

EXPOSE 8080
CMD ["python", "-m", "pr_gateway.server"]
