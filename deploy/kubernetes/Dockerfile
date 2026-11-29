FROM python:3.12-slim-bookworm
WORKDIR /opt/execsnap
COPY *.py ./
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN groupadd -g 10001 execsnap && useradd -u 10001 -g 10001 -M execsnap
USER 10001:10001
CMD ["python3", "kubernetes_controller.py", "--help"]
