# Chromium of the office test image, with the OpenID Connect journeys
FROM mwaeckerlin/nextcloud:office-test
COPY --chown=pwuser:pwuser oidc_test.py /work/oidc_test.py
ENTRYPOINT ["python3", "/work/oidc_test.py"]
