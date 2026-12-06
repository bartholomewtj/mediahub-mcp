FROM rclone/rclone:1.68.2 AS rclone-bin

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

RUN sed -i 's/\r$//' /usr/local/bin/cloud-entrypoint.sh /usr/local/bin/cloud-mover.sh \
    && chmod 0755 /usr/local/bin/cloud-entrypoint.sh /usr/local/bin/cloud-mover.sh \
    && mkdir -p /config/rclone /local /mnt /cache

ENTRYPOINT ["/usr/local/bin/cloud-entrypoint.sh"]
