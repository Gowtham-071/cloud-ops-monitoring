FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY services/remediator/remediator.py ./remediator.py

ENV REMEDIATOR_HOST=0.0.0.0
ENV REMEDIATOR_PORT=5002
EXPOSE 5002

CMD ["python", "remediator.py"]
