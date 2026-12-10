"""Run the private Docker test guest through software CPU emulation."""
import os
from pathlib import Path
import ipaddress
import json
import socket
import subprocess
import sys
from urllib.parse import urlsplit


def forward_port(port):
    if type(port) is not int or not 23000 <= port <= 23999:
        raise ValueError('The legacy forwarding port must be assigned by AppAPI in its ExApp range')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(15)
        connection.connect('/tmp/appapi-vm.qmp')
        with connection.makefile('rwb') as stream:
            greeting = json.loads(stream.readline())
            if 'QMP' not in greeting:
                raise RuntimeError('The private QEMU monitor did not provide a QMP greeting')

            def command(name, arguments=None):
                request = {'execute': name, 'id': name}
                if arguments is not None:
                    request['arguments'] = arguments
                stream.write(json.dumps(request).encode() + b'\n')
                stream.flush()
                while True:
                    response = json.loads(stream.readline())
                    if response.get('id') != name:
                        continue
                    if 'error' in response:
                        raise RuntimeError('The private QEMU command failed: ' + json.dumps(response['error']))
                    return response['return']

            command('qmp_capabilities')

            def monitor(text):
                return command('human-monitor-command', {'command-line': text})

            def present(table):
                for line in table.splitlines():
                    fields = line.split()
                    # QEMU prints the wildcard source address of a forward as `*`
                    if len(fields) >= 6 and fields[0] == 'TCP[HOST_FORWARD]' and fields[2] in ('*', '0.0.0.0') and fields[3:6] == [
                            str(port), '10.0.2.15', str(port)]:
                        return True
                return False

            # QEMU exposes live user-network forwarding through HMP via QMP.
            # Fail on unexpected output; the real ExApp request also verifies the forwarding.
            if not present(monitor('info usernet')):
                result = monitor('hostfwd_add net0 tcp:0.0.0.0:' + str(port) + '-10.0.2.15:' + str(port))
                if result.strip():
                    raise RuntimeError('The private QEMU port forwarding failed: ' + result)
            table = monitor('info usernet')
            if not present(table):
                raise RuntimeError('The actual QEMU forwarding table lacks the selected ExApp port: ' + table)
    print('APPAPI_LEGACY_FORWARD=' + str(port), flush=True)


def launch():
    metadata = os.environ['APPAPI_VM_METADATA']
    address = urlsplit(metadata)
    if address.scheme != 'http' or not address.hostname or not ipaddress.ip_address(address.hostname).is_private or not address.port:
        raise ValueError('APPAPI_VM_METADATA must be the private fixture metadata endpoint')
    disk = Path('/data/docker.ext4')
    if not disk.is_file():
        raise ValueError('The private guest disk was not initialized')
    # the disk of the guest root holds 2GiB; the engine of the guest stores every layer of an image in full (storage
    # driver vfs), and the image of the deployment test of AppAPI, which holds PyTorch, filled it ("no space left on
    # device"). The engine therefore gets a disk of its own: a sparse file, formatted here with mke2fs, because the
    # guest has no mkfs.ext4 (the pipeline of 1.1.44), which the guest mounts at /var/lib/docker at its start
    # (guest-init). The pipeline of 1.1.43 showed that growing the root disk in place left it at 2GiB.
    data = Path('/data/docker-data.img')
    if not data.exists():
        with data.open('wb') as image:
            image.truncate(int(os.environ.get('APPAPI_VM_DISK_GIB', '16')) * 2 ** 30)
        subprocess.run(['mke2fs', '-q', '-t', 'ext4', '-F', '-E', 'lazy_itable_init=1,lazy_journal_init=1,nodiscard', str(data)],
                       check=True)
    arguments = ['qemu-system-x86_64', '-machine', 'q35,accel=tcg', '-cpu', 'max',
             '-smp', '2', '-m', '1024', '-nographic', '-no-reboot',
             '-qmp', 'unix:/tmp/appapi-vm.qmp,server=on,wait=off',
             '-kernel', '/vm/vmlinuz', '-initrd', '/vm/initramfs',
             '-append', 'console=ttyS0 root=/dev/vda rw rootfstype=ext4 rootflags=rw modules=virtio_blk,ext4 init=/fixture-init fixture_metadata=' + metadata,
             '-drive', 'file=' + str(disk) + ',if=virtio,format=raw',
             '-drive', 'file=/data/docker-data.img,if=virtio,format=raw',
             # the engine of the guest for the legacy daemon (guest-init, observer.py)
             '-netdev', 'user,id=net0,hostfwd=tcp:0.0.0.0:2375-10.0.2.15:2375', '-device', 'virtio-net-pci,netdev=net0']
    os.execvp(arguments[0], arguments)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--forward':
        forward_port(int(sys.argv[2]))
    elif len(sys.argv) == 1:
        launch()
    else:
        raise ValueError('Use the private VM entrypoint without arguments or --forward with its ExApp port')
