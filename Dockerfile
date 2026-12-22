FROM python:3.13-slim
WORKDIR /app
COPY requirements*.txt ./
RUN pip install --no-cache-dir -r requirements-extra.txt
COPY config config
COPY mdmon mdmon
COPY web web
RUN useradd --system mdmon && mkdir /data && chown mdmon /data
USER mdmon
ENV MDMON_DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8000
ENTRYPOINT ["python", "-m", "mdmon"]
CMD ["serve", "--host", "0.0.0.0"]
