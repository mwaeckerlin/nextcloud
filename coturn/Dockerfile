FROM mwaeckerlin/very-base AS init
RUN $PKG_INSTALL g++
COPY init.cpp .
RUN g++ -static -Os -flto=auto -fno-rtti -ffunction-sections -fdata-sections -Wl,--gc-sections -Wl,-s -std=c++20 -o init init.cpp

FROM mwaeckerlin/very-base AS build
RUN $PKG_INSTALL coturn
RUN mkdir -p /root/usr/bin /root/run/coturn
RUN cp /usr/bin/turnserver /root/usr/bin/turnserver
RUN cd / && tar cph lib/ld-musl-*.so.1 $(ldd /usr/bin/turnserver | sed -n 's,.* => /\([^ ]*\) .*,\1,p') | tar xpC /root/
RUN ${ALLOW_USER} /root/run/coturn
COPY --from=init init /root/usr/bin/init

FROM mwaeckerlin/scratch
ENV CONTAINERNAME="coturn" \
    TURN_LISTEN_PORT="3478" \
    TURN_REALM="nextcloud" \
    TURN_RELAY_THREADS="2" \
    TURN_EXTERNAL_IP="" \
    TURN_MIN_PORT="49160" \
    TURN_MAX_PORT="49200"
USER somebody
EXPOSE 3478/tcp 3478/udp 49160-49200/udp
ENTRYPOINT ["/usr/bin/init"]
CMD []
COPY --from=build /root/ /
