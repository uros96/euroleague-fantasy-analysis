FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY elf ./elf
RUN pip install --no-cache-dir .
ENV ELF_DB=/data/elf.db PYTHONUNBUFFERED=1
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health', timeout=4)"]
CMD ["elf", "serve", "--bind", "0.0.0.0"]
