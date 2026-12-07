FROM ghcr.io/astral-sh/uv:python3.14-trixie-slim
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev
COPY loan_agent loan_agent
# Applications, uploads and checkpoints. Mount a volume here to keep them across restarts.
ENV LOAN_DATA_DIR=/data
RUN mkdir /data && chown nobody /data
USER nobody
EXPOSE 8000
CMD [".venv/bin/uvicorn", "loan_agent.web:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
