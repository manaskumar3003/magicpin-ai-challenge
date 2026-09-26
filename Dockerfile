FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY vera ./vera
EXPOSE 8080
CMD ["uvicorn", "vera.main:app", "--host", "0.0.0.0", "--port", "8080"]
