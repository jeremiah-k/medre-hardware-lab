FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
COPY lab/fakes/telegram/ ./lab/fakes/telegram/
EXPOSE 18080
CMD ["python", "-m", "lab.fakes.telegram", "--host", "0.0.0.0", "--port", "18080"]
