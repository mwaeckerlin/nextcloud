#include <cerrno>
#include <cstdlib>
#include <fcntl.h>
#include <fstream>
#include <iostream>
#include <iterator>
#include <stdexcept>
#include <string>
#include <sys/random.h>
#include <sys/stat.h>
#include <unistd.h>

namespace {
std::string value(const char *name, const char *fallback) {
    const char *raw = std::getenv(name);
    return raw && *raw ? raw : fallback;
}

std::string url(const char *name, const char *fallback, const std::string &schemes) {
    const auto raw = value(name, fallback);
    if (raw.empty() || raw.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~:/%[]") != std::string::npos)
        throw std::runtime_error(std::string("invalid ") + name + ": use a URL without credentials, query, fragment or whitespace");
    const auto colon = raw.find("://");
    if (colon == std::string::npos || schemes.find("|" + raw.substr(0, colon) + "|") == std::string::npos || colon + 3 == raw.size())
        throw std::runtime_error(std::string("invalid ") + name + ": verify the URL scheme and hostname");
    return raw;
}

std::string read_secret() {
    std::ifstream file("/run/secrets/nextcloud_signaling_secret", std::ios::binary);
    if (!file) throw std::runtime_error("missing nextcloud_signaling_secret: supply the shared signaling secret");
    std::string secret((std::istreambuf_iterator<char>(file)), {});
    while (!secret.empty() && (secret.back() == '\n' || secret.back() == '\r')) secret.pop_back();
    if (secret.empty() || secret.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.~+/=") != std::string::npos)
        throw std::runtime_error("invalid nextcloud_signaling_secret: supply a nonempty single-line base64 or hexadecimal secret");
    return secret;
}

std::string random_hex(std::size_t bytes) {
    std::string output;
    const char digits[] = "0123456789abcdef";
    for (std::size_t index = 0; index < bytes; ++index) {
        unsigned char byte;
        ssize_t count;
        do { count = getrandom(&byte, 1, 0); } while (count < 0 && errno == EINTR);
        if (count != 1) throw std::runtime_error("cannot generate signaling session keys: verify the operating system random source");
        output.push_back(digits[byte >> 4]);
        output.push_back(digits[byte & 15]);
    }
    return output;
}

void write_config(const std::string &config) {
    const char *path = "/run/signaling/server.conf";
    const int output = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0600);
    if (output < 0) throw std::runtime_error("cannot write signaling configuration: verify /run/signaling permissions");
    std::size_t written = 0;
    while (written < config.size()) {
        const auto count = write(output, config.data() + written, config.size() - written);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) {
            close(output);
            throw std::runtime_error("cannot complete signaling configuration: verify available storage");
        }
        written += static_cast<std::size_t>(count);
    }
    if (close(output) != 0) throw std::runtime_error("cannot close signaling configuration: verify available storage");
}
}

int main() try {
    umask(0077);
    std::string config_path = value("CONFIG", "");
    if (config_path.empty()) {
        auto urls = url("NEXTCLOUD_URL", "http://nextcloud-nginx:8080", "|http|https|");
        if (!value("NEXTCLOUD_PUBLIC_URL", "").empty())
            urls += "," + url("NEXTCLOUD_PUBLIC_URL", "", "|http|https|");
        std::string config = "[http]\nlisten = 0.0.0.0:8080\n[sessions]\nhashkey = " + random_hex(32) + "\nblockkey = " + random_hex(16) + "\n";
        config += "[clients]\ninternalsecret = " + random_hex(32) + "\n";
        config += "[backend]\nbackends = nextcloud\ntimeout = 10\nconnectionsperhost = 8\n[nextcloud]\nurls = " + urls + "\nsecret = " + read_secret() + "\n";
        config += "[nats]\nurl = " + url("NATS_URL", "nats://nats:4222", "|nats|") + "\n";
        config += "[mcu]\ntype = janus\nurl = " + url("JANUS_URL", "ws://janus:8188", "|ws|wss|") + "\n";
        write_config(config);
        config_path = "/run/signaling/server.conf";
    } else if (access(config_path.c_str(), R_OK) != 0) {
        throw std::runtime_error("cannot read CONFIG: mount the signaling configuration at the configured path");
    }
    const char *arguments[] = {"/usr/bin/nextcloud-spreed-signaling", "-config", config_path.c_str(), nullptr};
    execv(arguments[0], const_cast<char *const *>(arguments));
    throw std::runtime_error("cannot start signaling: verify the signaling executable and its libraries");
} catch (const std::exception &error) {
    std::cerr << "signaling: " << error.what() << '\n';
    return 1;
}
