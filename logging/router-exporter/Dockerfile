FROM python:3.14-alpine
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY exporter.py /app/exporter.py
USER nobody
CMD ["python", "-u", "/app/exporter.py"]
