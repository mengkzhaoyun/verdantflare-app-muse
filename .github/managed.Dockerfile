FROM scratch
COPY --chown=65532:65532 rootfs/ /
COPY --chmod=0555 muse /muse
USER 65532:65532
ENV MUSE_MODE=managed MUSE_BIND=0.0.0.0 MUSE_DB=/data/orders.db
EXPOSE 8000 8001
ENTRYPOINT ["/muse"]
