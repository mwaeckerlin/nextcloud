"""The test images of this checkout: their tags carry a hash of the checkout path, so another checkout of the
repository that builds its own browser images in between cannot change the image this checkout tests with."""
import hashlib
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# the private scratchpad directory of the user, where test products and workflow fixtures may live
SCRATCHPAD = Path('/tmp') / ('claude-' + str(os.getuid()))
OWNER = hashlib.sha256(str(ROOT).encode()).hexdigest()[:8]
BROWSER = 'mwaeckerlin/nextcloud:office-test-' + OWNER
MEDIA = 'mwaeckerlin/nextcloud:talk-media-test-' + OWNER
# the variables the compose files of the tests read their image tags from
ENVIRONMENT = {'NEXTCLOUD_TEST_BROWSER_IMAGE': BROWSER, 'NEXTCLOUD_TEST_MEDIA_IMAGE': MEDIA}


if __name__ == '__main__':
    import sys
    print({'owner': OWNER, 'browser': BROWSER, 'media': MEDIA}[sys.argv[1]])
