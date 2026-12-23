ARG BASE=docker.io/library/python:3.13.18-slim-trixie
FROM ${BASE} AS build
COPY . /src
# With files in wheels/ the build needs no package index (see README: Air-gapped)
RUN python -m venv --without-pip /venv \
 && if ls /src/wheels/*.whl >/dev/null 2>&1; then set -- --no-index --find-links /src/wheels; fi \
 && pip --python /venv/bin/python install --no-cache-dir --disable-pip-version-check --only-binary :all: --require-hashes "$@" -r /src/requirements.txt \
 && /venv/bin/python -m compileall -q /src/app

FROM ${BASE}
RUN useradd --uid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin console
COPY --from=build /venv /venv
COPY --from=build /src/app /srv/app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
USER 10001:10001
EXPOSE 8080
CMD ["/venv/bin/python", "-m", "app.main"]
