#include <arpa/inet.h>
#include <cstdlib>
#include <iostream>
#include <stdexcept>
#include <string>
#include <unistd.h>
#include <vector>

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

void validate_ips(const std::string &addresses) {
    std::size_t start = 0;
    while (start < addresses.size()) {
        const auto end = addresses.find(',', start);
        const auto ip = addresses.substr(start, end == std::string::npos ? end : end - start);
        unsigned char bytes[16];
        if (inet_pton(AF_INET, ip.c_str(), bytes) != 1 && inet_pton(AF_INET6, ip.c_str(), bytes) != 1)
            throw std::runtime_error("invalid JANUS_PUBLIC_IP: use numeric addresses separated by commas");
        if (end == std::string::npos) return;
        start = end + 1;
        if (start == addresses.size())
            throw std::runtime_error("invalid JANUS_PUBLIC_IP: remove the trailing comma");
    }
}
}

int main(int argc, char *argv[]) try {
    const int low = port("JANUS_RTP_MIN_PORT", "20000");
    const int high = port("JANUS_RTP_MAX_PORT", "20100");
    if (high < low) throw std::runtime_error("invalid media range: JANUS_RTP_MAX_PORT must be at least JANUS_RTP_MIN_PORT");
    const auto public_ip = value("JANUS_PUBLIC_IP", "");
    validate_ips(public_ip);
    std::vector<std::string> arguments = {
        "/usr/bin/janus", "--configs-folder=/etc/janus", "--config=/etc/janus/janus.jcfg",
        "--rtp-port-range=" + std::to_string(low) + "-" + std::to_string(high), "--disable-colors",
    };
    if (!public_ip.empty()) arguments.push_back("--nat-1-1=" + public_ip);
    for (int i = 1; i < argc; ++i) arguments.emplace_back(argv[i]);
    std::vector<char *> raw;
    for (auto &argument : arguments) raw.push_back(argument.data());
    raw.push_back(nullptr);
    execv(raw[0], raw.data());
    throw std::runtime_error("cannot start Janus: verify that /usr/bin/janus and its libraries are installed");
} catch (const std::exception &error) {
    std::cerr << "janus: " << error.what() << '\n';
    return 1;
}
