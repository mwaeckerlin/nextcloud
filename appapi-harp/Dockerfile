FROM ghcr.io/nextcloud/nextcloud-appapi-harp:release AS build
USER root
RUN mkdir -p /certs /run/harp
RUN chown 65532:65532 /certs /run/harp

FROM build
USER 65532:65532
WORKDIR /run/harp
VOLUME ["/certs"]
EXPOSE 8780 8782
ENTRYPOINT ["/usr/local/bin/start.sh"]
CMD []
