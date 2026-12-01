ARG BASE_IMAGE=mwaeckerlin/nextcloud:office-test
FROM ${BASE_IMAGE}
COPY --chown=pwuser:pwuser worker.py janus_client.js /work/talk-media/
USER pwuser
ENTRYPOINT ["python3", "/work/talk-media/worker.py"]
CMD []
