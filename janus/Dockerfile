FROM mwaeckerlin/very-base AS init
RUN $PKG_INSTALL g++
COPY init.cpp .
RUN g++ -static -Os -flto=auto -fno-rtti -ffunction-sections -fdata-sections -Wl,--gc-sections -Wl,-s -std=c++20 -o init init.cpp

FROM mwaeckerlin/very-base AS build
RUN $PKG_INSTALL janus-gateway
RUN mkdir -p /root/usr/bin /root/usr/lib/janus/plugins /root/usr/lib/janus/transports /root/etc/janus /root/usr/lib/janus/events /root/usr/lib/janus/loggers
RUN cp /usr/bin/janus /root/usr/bin/janus
RUN cp /usr/lib/janus/plugins/libjanus_videoroom.so /root/usr/lib/janus/plugins/
RUN cp /usr/lib/janus/transports/libjanus_websockets.so /root/usr/lib/janus/transports/
RUN cd / && tar cph lib/ld-musl-*.so.1 $(for binary in /usr/bin/janus /usr/lib/janus/plugins/libjanus_videoroom.so /usr/lib/janus/transports/libjanus_websockets.so; do ldd "$binary"; done | sed -n 's,.* => /\([^ ]*\) .*,\1,p') | tar xpC /root/
COPY --from=init init /root/usr/bin/init
COPY janus.jcfg janus.transport.websockets.jcfg janus.plugin.videoroom.jcfg /root/etc/janus/

FROM mwaeckerlin/scratch
ENV CONTAINERNAME="janus" \
    JANUS_PUBLIC_IP="" \
    JANUS_RTP_MIN_PORT="20000" \
    JANUS_RTP_MAX_PORT="20100"
USER somebody
EXPOSE 8188 20000-20100/udp
ENTRYPOINT ["/usr/bin/init"]
CMD []
COPY --from=build /root/ /
