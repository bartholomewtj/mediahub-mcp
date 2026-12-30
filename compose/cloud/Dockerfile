# rclone 1.76.1 + rclone-parallel-reader.patch. Every release so far hangs a read forever, with nothing
# logged, when one --vfs-read-chunk-streams chunk fails (https://github.com/rclone/rclone/pull/9916).
# When a release has the fix the patch stops applying: delete it and this stage, and use
# `FROM rclone/rclone:<version> AS rclone-bin` again.
#
# The compiler runs on the build machine's own CPU and cross-compiles for the target (rclone is pure Go
# here). Under QEMU the arm64 build took 27 minutes.
FROM --platform=$BUILDPLATFORM golang:1.26.12-bookworm AS rclone-bin
ARG TARGETOS TARGETARCH

ADD https://github.com/rclone/rclone.git#90b51bb9bccc1df9ab0edb9524b30345315ab00b /src
COPY rclone-parallel-reader.patch /tmp/
WORKDIR /src
# -p=4 keeps the build from taking every core while the stack is playing something.
ENV CGO_ENABLED=0 GOFLAGS="-p=4 -buildvcs=false"
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    git apply /tmp/rclone-parallel-reader.patch \
    && go test ./fs/chunkedreader \
    && GOOS=$TARGETOS GOARCH=$TARGETARCH go build -trimpath -ldflags "-s -X github.com/rclone/rclone/fs.Version=v1.76.1-mediahub" \
        -o /usr/local/bin/rclone .

FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        fuse3 \
        mergerfs \
        procps \
        socat \
        tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && sed -i 's/^#user_allow_other/user_allow_other/' /etc/fuse.conf

COPY --from=rclone-bin /usr/local/bin/rclone /usr/local/bin/rclone
COPY entrypoint.sh /usr/local/bin/cloud-entrypoint.sh
COPY mover.sh /usr/local/bin/cloud-mover.sh
COPY retention.sh /usr/local/bin/retention.sh

RUN sed -i 's/\r$//' /usr/local/bin/cloud-entrypoint.sh /usr/local/bin/cloud-mover.sh /usr/local/bin/retention.sh \
    && chmod 0755 /usr/local/bin/cloud-entrypoint.sh /usr/local/bin/cloud-mover.sh \
    && mkdir -p /config/rclone /local /mnt /cache

ENTRYPOINT ["/usr/local/bin/cloud-entrypoint.sh"]
