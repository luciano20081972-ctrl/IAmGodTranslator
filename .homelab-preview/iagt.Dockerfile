FROM python@sha256:1aaa65a85fda306ffb8b910824d4e93bdce61e212c7e87168123ea3073b41a1a
WORKDIR /app
COPY .github/qualification/python-linux-x86_64-cp312.lock /tmp/runtime.lock
RUN python -m pip --isolated --disable-pip-version-check install --no-cache-dir --require-hashes --only-binary :all: -r /tmp/runtime.lock && python -m pip check
COPY IAmGodTranslator_Render_Deploy/app ./app
COPY IAmGodTranslator_Render_Deploy/config ./config
COPY IAmGodTranslator_Render_Deploy/static ./static
COPY IAmGodTranslator_Render_Deploy/templates ./templates
COPY .homelab-preview/preview_app.py ./
ENV PREVIEW_APP=iagt PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp \
    AUTH_ENABLED=false IAGT_AUTH_MODE=supabase TRANSLATION_AUTOSTART=false \
    DATABASE_URL=sqlite:////tmp/preview.sqlite
USER 10000:10000
CMD ["python", "/app/preview_app.py"]
