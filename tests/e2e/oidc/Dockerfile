# Chromium of the office test image of this checkout, with the OpenID Connect journeys
ARG BASE_IMAGE=mwaeckerlin/nextcloud:office-test
FROM ${BASE_IMAGE}
COPY --chown=pwuser:pwuser oidc_test.py /work/oidc_test.py
ENTRYPOINT ["python3", "/work/oidc_test.py"]
