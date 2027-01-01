FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends tzdata ffmpeg fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt && mkdir data && chown 10001 data
COPY *.py ./
COPY templates templates
COPY static static
ENV XDG_CACHE_HOME=/tmp/cache
USER 10001
EXPOSE 8080
CMD ["python", "-u", "app.py"]
