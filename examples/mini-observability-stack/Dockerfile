FROM python:3.12-slim
WORKDIR /app
COPY app/server.py /app/server.py
ENV PORT=8080
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=5s --retries=5 \
  CMD python3 -c "import urllib.request;urllib.request.urlopen('http://localhost:8080/healthz',timeout=4)" || exit 1
CMD ["python3", "/app/server.py"]
