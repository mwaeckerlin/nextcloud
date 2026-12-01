FROM mwaeckerlin/nextcloud:office-test
COPY --chown=pwuser:pwuser worker.py janus_client.js /work/talk-media/
USER pwuser
ENTRYPOINT ["python3", "/work/talk-media/worker.py"]
CMD []
