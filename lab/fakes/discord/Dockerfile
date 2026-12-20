# Fake Discord service for the MEDRE hardware lab. Stdlib only; no build step.
FROM python:3.12-slim

COPY fake_discord.py /app/fake_discord.py
WORKDIR /app

EXPOSE 18080 18081 18082

# In compose, pass --advertise-gateway <service-name> so /gateway/bot hands the
# adapter a gateway URL reachable from inside the network.
CMD ["python", "fake_discord.py", "--host", "0.0.0.0"]
