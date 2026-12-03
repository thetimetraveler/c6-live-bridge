FROM python:3.13-alpine
WORKDIR /app
# zoneinfo needs the system time zone database to evaluate shows in local time.
RUN apk add --no-cache tzdata
COPY app.py n4_fallback.py ha_lights.py ketra-ca.pem ccx_events.py cca.py cca_mqtt.py cca_occupancy.py cca_occupancy_bridge.py index.html cca.js live.js cca-decoder.js ./
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8099
CMD ["python3", "/app/app.py"]
