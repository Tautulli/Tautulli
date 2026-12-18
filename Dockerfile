FROM ghcr.io/tautulli/tautulli-baseimage:python3

LABEL maintainer="Tautulli"

ARG BRANCH
ARG COMMIT
ARG TARGETARCH

ENV TAUTULLI_DOCKER=True
ENV TZ=UTC

WORKDIR /app
COPY . /app
RUN if [ "$TARGETARCH" != "arm" ]; then \
      pip install --no-cache-dir --only-binary=:all: "$(grep '^Pillow==' requirements.txt)"; \
    fi
RUN \
  groupadd -g 1000 tautulli && \
  useradd -u 1000 -g 1000 tautulli && \
  echo ${BRANCH} > /app/branch.txt && \
  echo ${COMMIT} > /app/version.txt

RUN \
  mkdir /config && \
  touch /config/DOCKER
VOLUME /config

CMD [ "python", "Tautulli.py", "--datadir", "/config" ]
ENTRYPOINT [ "./start.sh" ]

EXPOSE 8181
HEALTHCHECK --start-period=90s CMD curl -ILfks https://localhost:8181/status > /dev/null || curl -ILfs http://localhost:8181/status > /dev/null || exit 1
