FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY services/sample_app/app.py ./app.py

ENV APP_HOST=0.0.0.0
ENV APP_PORT=5001
EXPOSE 5001

CMD ["python", "app.py"]
