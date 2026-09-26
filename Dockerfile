FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY vera ./vera
EXPOSE 8080
# Hosts (Render, Railway, Cloud Run, Fly) inject $PORT. One worker only: all
# state lives in this process, so a second worker would split the contexts.
CMD ["sh", "-c", "uvicorn vera.main:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1"]
