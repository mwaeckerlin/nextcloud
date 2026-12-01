FROM mwaeckerlin/very-base AS init
RUN $PKG_INSTALL g++
COPY init.cpp .
RUN g++ -static -Os -flto=auto -fno-rtti -ffunction-sections -fdata-sections -Wl,--gc-sections -Wl,-s -std=c++20 -o init init.cpp

FROM strukturag/nextcloud-spreed-signaling AS upstream
RUN mkdir -p /out/usr/bin /out/etc/ssl/certs
RUN cp /usr/bin/nextcloud-spreed-signaling /out/usr/bin/nextcloud-spreed-signaling
RUN cp /etc/ssl/certs/ca-certificates.crt /out/etc/ssl/certs/
RUN cd / && tar cph lib/ld-musl-*.so.1 $(ldd /usr/bin/nextcloud-spreed-signaling 2>/dev/null | sed -n 's,.* => /\([^ ]*\) .*,\1,p') | tar xpC /out/

FROM mwaeckerlin/very-base AS build
RUN mkdir -p /root/run/signaling
RUN ${ALLOW_USER} /root/run/signaling
COPY --from=upstream /out/ /root/
COPY --from=init init /root/usr/bin/init

FROM mwaeckerlin/scratch
ENV CONTAINERNAME="signaling" \
    CONFIG="" \
    NEXTCLOUD_URL="http://nextcloud-nginx:8080" \
    NEXTCLOUD_PUBLIC_URL="" \
    JANUS_URL="ws://janus:8188" \
    NATS_URL="nats://nats:4222"
USER somebody
EXPOSE 8080
STOPSIGNAL SIGUSR1
ENTRYPOINT ["/usr/bin/init"]
CMD []
COPY --from=build /root/ /
