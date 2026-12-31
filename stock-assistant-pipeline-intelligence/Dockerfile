FROM python:3.12-slim

WORKDIR /app

# requirements.lock pins every transitive dependency with hashes, generated with
# `uv pip compile requirements.txt -o requirements.lock --generate-hashes --python-version 3.12 --python-platform linux`;
# pip checks the hashes because the file declares them.
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock

COPY alembic/ alembic/
COPY alembic.ini .
COPY app/ app/

EXPOSE 8001

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8001"]
