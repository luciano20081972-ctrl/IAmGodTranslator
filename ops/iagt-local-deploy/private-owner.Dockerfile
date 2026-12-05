FROM python@sha256:1aaa65a85fda306ffb8b910824d4e93bdce61e212c7e87168123ea3073b41a1a
ARG SOURCE_SHA
ARG SOURCE_TREE
ARG FRONTEND_BUILD
LABEL org.opencontainers.image.revision=$SOURCE_SHA org.iagt.git-tree=$SOURCE_TREE \
      org.iagt.frontend-build=$FRONTEND_BUILD
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TRANSLATION_AUTOSTART=false
WORKDIR /app
RUN --mount=type=bind,source=wheels,target=/wheels \
    --mount=type=bind,source=runtime.lock,target=/runtime.lock \
    python -m pip --isolated --disable-pip-version-check install --no-index \
    --find-links=/wheels --require-hashes --only-binary :all: -r /runtime.lock && python -m pip check
COPY --from=website app ./app
COPY --from=website config ./config
COPY --from=website static ./static
COPY --from=website templates ./templates
COPY --from=website tools/enroll_local_account.py tools/prepare_translation_queue.py ./tools/
RUN chmod -R a+rX /app
USER 10000:10000
CMD ["python", "-m", "app.owner_server"]
