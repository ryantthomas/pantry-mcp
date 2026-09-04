FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

# Cloud Run injects PORT and mounts the persistent volume at this path — see
# README.md's "Hosting on Cloud Run" section for the matching gcloud commands.
ENV PANTRY_HOME=/pantry

CMD ["pantry-mcp"]
