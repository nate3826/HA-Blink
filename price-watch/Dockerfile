FROM python:3.13-alpine
WORKDIR /app
COPY app.py prices.py store.py ./
COPY static ./static
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data HOST=0.0.0.0
EXPOSE 8099
CMD ["python", "app.py"]
