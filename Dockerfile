FROM python:3.12-slim
WORKDIR /app
COPY app.py .
ENV PORT=9797 DATA_DIR=/data
EXPOSE 9797
CMD ["python3", "-u", "app.py"]
