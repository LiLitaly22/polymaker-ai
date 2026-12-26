FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY Requirements.txt ./Requirements.txt
RUN python -m pip install --no-cache-dir -r Requirements.txt
COPY . .
CMD ["python", "worker.py"]
