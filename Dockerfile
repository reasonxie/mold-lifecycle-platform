FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com -r /app/requirements.txt

ENV PYTHONPATH=/app

COPY app /app/app
COPY tests /app/tests

RUN mkdir -p /app/data/uploads

EXPOSE 8860

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8860"]
