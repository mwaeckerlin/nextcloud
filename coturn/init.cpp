#include <arpa/inet.h>
#include <cerrno>
#include <cstdlib>
#include <fcntl.h>
#include <fstream>
#include <iostream>
#include <iterator>
#include <stdexcept>
#include <string>
#include <sys/stat.h>
#include <unistd.h>

namespace {
std::string value(const char *name, const char *fallback) {
    const char *raw = std::getenv(name);
    return raw && *raw ? raw : fallback;
}

int port(const char *name, const char *fallback) {
    const auto raw = value(name, fallback);
    if (raw.empty() || raw.size() > 5 || raw.find_first_not_of("0123456789") != std::string::npos)
        throw std::runtime_error(std::string("invalid ") + name + ": use a port from 1024 to 65535");
    const int parsed = std::stoi(raw);
    if (parsed < 1024 || parsed > 65535)
        throw std::runtime_error(std::string("invalid ") + name + ": use a port from 1024 to 65535");
    return parsed;
}

void address(const std::string &raw) {
    unsigned char bytes[16];
    if (inet_pton(AF_INET, raw.c_str(), bytes) != 1 && inet_pton(AF_INET6, raw.c_str(), bytes) != 1)
        throw std::runtime_error("invalid TURN_EXTERNAL_IP: use a numeric public IP or public/private IP mapping");
}

std::string read_secret() {
    std::ifstream file("/run/secrets/nextcloud_turn_secret", std::ios::binary);
    if (!file) throw std::runtime_error("missing nextcloud_turn_secret: supply the shared TURN secret");
    std::string secret((std::istreambuf_iterator<char>(file)), {});
    while (!secret.empty() && (secret.back() == '\n' || secret.back() == '\r')) secret.pop_back();
    if (secret.empty() || secret.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.~+/=") != std::string::npos)
        throw std::runtime_error("invalid nextcloud_turn_secret: supply a nonempty single-line base64 or hexadecimal secret");
    return secret;
}

void write_config(const std::string &config) {
    const char *path = "/run/coturn/turnserver.conf";
    const int output = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0600);
    if (output < 0) throw std::runtime_error("cannot write TURN configuration: verify /run/coturn permissions");
    std::size_t written = 0;
    while (written < config.size()) {
        const auto count = write(output, config.data() + written, config.size() - written);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) {
            close(output);
            throw std::runtime_error("cannot complete TURN configuration: verify available storage");
        }
        written += static_cast<std::size_t>(count);
    }
    if (close(output) != 0) throw std::runtime_error("cannot close TURN configuration: verify available storage");
}
}

int main() try {
    umask(0077);
    const int listen = port("TURN_LISTEN_PORT", "3478");
    const int low = port("TURN_MIN_PORT", "49160");
    const int high = port("TURN_MAX_PORT", "49200");
    if (high < low) throw std::runtime_error("invalid relay range: TURN_MAX_PORT must be at least TURN_MIN_PORT");
    const auto realm = value("TURN_REALM", "nextcloud");
    if (realm.empty() || realm.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-_:[]") != std::string::npos)
        throw std::runtime_error("invalid TURN_REALM: use a hostname or an identifier containing letters, digits, dots and hyphens");
    const auto external = value("TURN_EXTERNAL_IP", "");
    if (!external.empty()) {
        const auto slash = external.find('/');
        address(external.substr(0, slash));
        if (slash != std::string::npos) address(external.substr(slash + 1));
    }
    const auto threads = value("TURN_RELAY_THREADS", "2");
    if (threads.size() > 9 || threads.find_first_not_of("0123456789") != std::string::npos)
        throw std::runtime_error("invalid TURN_RELAY_THREADS: use a nonnegative integer");
    std::string config = "fingerprint\nuse-auth-secret\nstatic-auth-secret=" + read_secret() + "\n";
    config += "realm=" + realm + "\nlistening-port=" + std::to_string(listen) + "\n";
    config += "min-port=" + std::to_string(low) + "\nmax-port=" + std::to_string(high) + "\n";
    if (!external.empty()) config += "external-ip=" + external + "\n";
    config += "relay-threads=" + threads + "\nuserdb=/run/coturn/turndb\n";
    config += "no-tls\nno-dtls\nno-cli\nno-multicast-peers\nno-tcp-relay\nno-software-attribute\n";
    config += "denied-peer-ip=127.0.0.0-127.255.255.255\ndenied-peer-ip=::1\n";
    config += "log-file=stdout\nsimple-log\npidfile=/run/coturn/turnserver.pid\n";
    write_config(config);
    const char *arguments[] = {"/usr/bin/turnserver", "-c", "/run/coturn/turnserver.conf", nullptr};
    execv(arguments[0], const_cast<char *const *>(arguments));
    throw std::runtime_error("cannot start coturn: verify that /usr/bin/turnserver and its libraries are installed");
} catch (const std::exception &error) {
    std::cerr << "coturn: " << error.what() << '\n';
    return 1;
}
