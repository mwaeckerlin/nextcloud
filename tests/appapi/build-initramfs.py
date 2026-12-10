"""Build the private guest initramfs from its matching netboot modules."""
from pathlib import Path
import struct
import subprocess
import sys


def build(kernel, guest, destination):
    data = kernel.read_bytes()
    if len(data) < 0x210 or data[0x202:0x206] != b'HdrS':
        raise ValueError('The private guest kernel has no Linux boot header')
    offset = 0x200 + struct.unpack_from('<H', data, 0x20e)[0]
    if not 0x210 <= offset < len(data):
        raise ValueError('The private guest kernel has no valid boot version offset')
    version = data[offset:].split(b'\0', 1)[0].decode('ascii').split()[0]
    modules = guest / 'lib/modules'
    # the netboot module tree also holds a firmware directory, which is no kernel version
    versions = sorted(path.name for path in modules.iterdir() if path.is_dir() and (path / 'kernel').is_dir())
    if versions != [version]:
        raise ValueError('The private guest kernel and netboot modules differ: '
                         + version + ' versus ' + ', '.join(versions))
    if not any((modules / version / 'kernel/fs/ext4').glob('ext4.ko*')):
        raise ValueError('The matching private guest modules contain no Ext4 driver')
    # without overlayfs the guest engine falls back to the driver vfs, whose container creation exceeds the 60 seconds of HaRP
    if not any((modules / version / 'kernel/fs').rglob('overlay.ko*')):
        raise ValueError('The matching private guest modules contain no overlayfs driver')
    subprocess.run(['mkinitfs', '-b', str(guest), '-F', 'base virtio ext4',
                    '-o', str(destination), version], check=True)
    print('Private guest initramfs built for matching kernel ' + version, flush=True)


if __name__ == '__main__':
    if len(sys.argv) != 4:
        raise ValueError('Specify the private guest kernel, guest root and initramfs destination')
    build(*(Path(value) for value in sys.argv[1:]))
