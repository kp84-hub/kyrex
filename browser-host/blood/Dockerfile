FROM debian:bookworm-slim AS download
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates
WORKDIR /download
RUN set -eu; url=https://github.com/context-dot-dev/blood-browser/releases/download/v0.1.2; \
    asset=blood-browser-linux-x64.gz; \
    curl -fsSL --retry 3 "$url/SHA256SUMS" -o sums; \
    curl -fsSL --retry 3 "$url/$asset" -o "$asset"; \
    awk -v file="$asset" '$2==file {print}' sums > selected; \
    grep -Fx '9b06a516c1c8c54c6b5aa3ebbbd49e14f526740f4cb144fe433f456e76700e90  blood-browser-linux-x64.gz' selected && sha256sum -c selected && gzip -dc "$asset" > blood-browser && chmod 0555 blood-browser

FROM python:3.12-slim-bookworm
COPY --from=download /download/blood-browser /usr/local/bin/blood-browser
COPY server.py /server.py
RUN mkdir /run/kyrex-blood && chown 1000:1000 /run/kyrex-blood
USER 1000:1000
CMD ["python", "-B", "/server.py"]
